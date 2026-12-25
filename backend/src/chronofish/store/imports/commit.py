"""Turning a reviewed draft into canonical records."""

from __future__ import annotations

import copy
import json
from typing import Any

from sqlalchemy import text

from ...runtime.audit import audit_entry, insert_audit
from ...runtime.errors import APIError
from ...runtime.mutations import WriteContext, require_active_operator
from ...runtime.values import uuid7
from ...services.import_interpret import interpret
from .base import _now
from .historical import ImportHistorical
from .revert import created_ids, manifest


class ImportCommits(ImportHistorical):
    def confirm_template(
        self,
        job_id: str,
        revision: int,
        ctx: WriteContext,
        fingerprint: tuple[str, str],
        *,
        validate_only: bool = False,
    ) -> dict:
        from ...services.import_template_apply import apply_template

        actor = ctx.actor
        scope, request_hash = fingerprint
        key = ctx.idempotency_key

        def replay(previous: Any) -> dict:
            if previous["request_hash"] != request_hash:
                raise APIError(409, "idempotency_conflict", "X-Idempotency-Key was used by another request")
            return json.loads(previous["response_body"])

        issues_message = "Resolve template header and formula issues first"

        def build(records: list[dict], working: Any) -> tuple[dict, dict]:
            if not records:
                raise APIError(409, "not_ready", "The template contains no data rows")
            for record in records:
                record["values"] = json.loads(record["working_json"])
            extra = {}
            if any(r["record_kind"].startswith("schema:v5_") for r in records):
                from ...services.import_v5 import apply_v5

                targets, extra = apply_v5(working, records, ctx, job_id)
                if extra["aggregates"] and self.engine is None:
                    raise APIError(
                        503, "database_required", "Historical aggregate counts require the configured database"
                    )
            else:
                targets = apply_template(working, records, ctx, job_id)
            return targets, extra

        def outcome(targets: dict) -> dict:
            return {
                "jobId": job_id,
                "status": "validated" if validate_only else "committed",
                "revision": revision if validate_only else revision + 1,
                "recordCount": len(targets),
            }

        now = _now()
        if self.engine is not None:
            locked: dict[str, Any] = {}

            def lock_and_replay(connection: Any) -> dict | None:
                # Lock and check before any plain read: on MySQL REPEATABLE READ the first plain read fixes the
                # snapshot, so reading earlier could still see an operator deactivated while we waited.
                # Same serialization lock used by normal application writes, including fish sequence allocation.
                connection.execute(text("UPDATE fish_running_sequence SET next_running_no = next_running_no"))
                locked["state"] = self.store.load_state(connection)
                require_active_operator(locked["state"], ctx.operator_id)
                if validate_only:
                    return None
                previous = (
                    connection.execute(
                        text(
                            "SELECT request_hash, response_body FROM request_idempotency "
                            "WHERE scope = :scope AND idempotency_key = :key"
                        ),
                        {"scope": scope, "key": key},
                    )
                    .mappings()
                    .first()
                )
                return replay(previous) if previous else None

            def collect(connection: Any) -> tuple[list[dict], Any]:
                records = [
                    dict(r)
                    for r in connection.execute(
                        text("SELECT * FROM import_record WHERE job_id = :id ORDER BY sheet_name, row_no, id"),
                        {"id": job_id},
                    ).mappings()
                ]
                return records, locked["state"]

            def apply(connection: Any, collected: tuple[list[dict], Any]) -> tuple[dict, dict, dict]:
                records, working = collected
                targets, extra = build(records, working)
                if validate_only:
                    return {}, {}, outcome(targets)
                before = self.store.finish_reads(working)
                self.store.persist_changes(connection, before, working)
                for specimen_id, fish_id in extra.get("specimen_links", []):
                    connection.execute(
                        text(
                            "INSERT INTO specimen_fish_link (specimen_id, clone_fish_id, linked_at, import_job_id) "
                            "VALUES (:specimen, :fish, :now, :job)"
                        ),
                        {"specimen": specimen_id, "fish": fish_id, "now": now, "job": job_id},
                    )
                for record in extra.get("aggregates", []):
                    lot = record["v5_lot"]
                    batch = record["v5_batch"]
                    experiment_id = self._historical_experiment(
                        connection,
                        job_id,
                        now,
                        "V5_AGGREGATE",
                        record["sheet_name"],
                        batch["experimentDate"],
                        batch["siteId"],
                        group=batch["batchCode"],
                    )
                    donor = working.entities["donor-cell-lines"][lot["donorCellLineId"]]
                    historical_lot = self._historical_lot(
                        connection,
                        job_id,
                        experiment_id,
                        now,
                        lot["lotNo"],
                        donor=donor.get("batchCode") or donor["strain"],
                        donor_cell_line_id=donor["id"],
                    )
                    targets[record["v5_lot_record_id"]] = ("historical_lot", historical_lot)
                    count_rows = []
                    for count in record["v5_counts"]:
                        count_id = uuid7()
                        count_rows.append(
                            {
                                "id": count_id,
                                "import_job_id": job_id,
                                "import_record_id": record["id"],
                                "historical_experiment_id": experiment_id,
                                "historical_lot_id": historical_lot,
                                "stage_label": count["stage"],
                                "observed_on": None,
                                "n_total": count["count"] if count["stage"] == "Activated" else None,
                                "n_alive": count["count"] if count["stage"] != "Activated" else None,
                                "n_normal": None,
                                "n_abnormal": None,
                                "numerator": None,
                                "denominator": None,
                                "raw_value": json.dumps(
                                    {"column": count["column"], "row": record["row_no"], "value": count["count"]}
                                ),
                                "created_at": now,
                            }
                        )
                    self._insert_many(connection, "historical_stage_count", count_rows)
                    targets[record["id"]] = ("historical_stage_count", count_rows[0]["id"])
                self.store.insert_row(
                    connection,
                    "request_idempotency",
                    {
                        "scope": scope,
                        "idempotency_key": key,
                        "request_hash": request_hash,
                        "status_code": 200,
                        "content_type": "application/json",
                        "response_body": json.dumps(outcome(targets)),
                        "operator_id": ctx.operator_id,
                        "device_id": ctx.device_id,
                        "created_at": now,
                        "completed_at": now,
                        "lease_until": now,
                        "lease_token": key,
                    },
                )

                audit = {
                    "templateVersion": 5 if extra else 1,
                    "recordCount": len(targets),
                    # Recorded even when revert is impossible (pre-existing rows changed) so the result stays complete.
                    "createdIds": created_ids(before, working),
                    "rollbackManifest": manifest(connection, before, working, job_id),
                }
                return targets, audit, outcome(targets)

            return self._commit_job(
                job_id,
                revision,
                actor,
                now,
                collect=collect,
                apply=apply,
                finalize=not validate_only,
                replay=lock_and_replay,
                issues_message=issues_message,
            )
        with self.lock:
            job = self.store.import_jobs.get(job_id)
            if job is None:
                raise APIError(404, "not_found", "Import job was not found")
            require_active_operator(self.store.state, ctx.operator_id)
            memory = self.store.idempotency
            if not validate_only and (previous := memory.get(f"{scope}:{key}")):
                return replay({"request_hash": previous.request_hash, "response_body": previous.body})
            records = [dict(r) for r in self.store.import_records.values() if r["job_id"] == job_id]
            self._check_draft(job, revision)
            if any(
                i["job_id"] == job_id and i["status"] == "open" and i["severity"] in {"blocking", "overridable"}
                for i in self.store.import_issues.values()
            ):
                raise APIError(409, "issues_open", issues_message)
            working = copy.deepcopy(self.store.state)
            targets, extra = build(records, working)
            if not validate_only:
                job["created"] = created_ids(self.store.state, working)
                self.store.state = working
                for record_id, (table, target) in targets.items():
                    self.store.import_records[record_id].update(target_table=table, target_id=target, status="imported")
                job.update(
                    status="committed",
                    confirmed_by_user_id=actor["id"],
                    confirmed_at=now,
                    updated_at=now,
                    revision=revision + 1,
                )
                from ..memory import StoredResponse

                body = json.dumps(outcome(targets)).encode()
                memory[f"{scope}:{key}"] = StoredResponse(request_hash, 200, "application/json", body)
        return outcome(targets)

    def confirm(self, job_id: str, revision: int, actor: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
        """Confirm a draft by the path its record kinds allow (the same flags `mapping_requirements` reports)."""
        flags = self.mapping_requirements(job_id)
        sites, donors = fields["siteMappings"], fields["donorMappings"]
        zero, aggregate, embryo = (
            fields["zeroBypassReason"],
            fields["aggregateWarningBypassReason"],
            fields["embryoWarningBypassReason"],
        )
        if flags["canConfirmMixed"] or flags["canConfirmFishSpecimens"]:
            needs_donors = True
        elif flags["canConfirmEmbryos"]:
            needs_donors = False
        elif flags["canConfirmAggregate"]:
            sites = donors = {}
            needs_donors = False
        else:
            raise APIError(409, "not_ready", "This job has unsupported or incomplete sheet types")
        if sites is None or (needs_donors and donors is None):
            raise APIError(400, "invalid_mapping", "Provide site and donor ID mappings")
        donors = donors or {}
        if flags["canConfirmMixed"]:
            return self.confirm_all(job_id, revision, actor, sites, donors, zero, aggregate, embryo)
        if flags["canConfirmFishSpecimens"]:
            return self.confirm_fish_specimens(job_id, revision, actor, sites, donors, zero)
        if flags["canConfirmEmbryos"]:
            return self.confirm_v2_embryos(job_id, revision, actor, sites, embryo)
        return self.confirm_aggregate(job_id, revision, actor, aggregate)

    def confirm_all(
        self,
        job_id: str,
        revision: int,
        actor: dict[str, Any],
        site_mappings: dict[str, str],
        donor_mappings: dict[str, str],
        zero_reason: str,
        aggregate_reason: str,
        embryo_reason: str,
    ) -> dict[str, Any]:
        """Commit all supported selected sheets in one database transaction."""
        if self.engine is None:
            raise APIError(503, "database_required", "Canonical import requires the configured database")
        now = _now()
        with self.engine.begin() as connection:
            self._check_draft(self._lock_job(connection, job_id), revision)
            kinds = {
                row[0]
                for row in connection.execute(
                    text("SELECT DISTINCT record_kind FROM import_record WHERE job_id = :job"), {"job": job_id}
                )
            }
            supported = {
                "fish",
                "specimen",
                "legacy_lot",
                "scnt_aggregate",
                "control_aggregate",
                "embryo_candidate",
                "sheet_metadata",
                "reconciliation",
            }
            if not kinds or not kinds <= supported or ("sheet_metadata" in kinds and "embryo_candidate" not in kinds):
                raise APIError(409, "not_ready", "This job has unsupported or incomplete sheet types")
            results: dict[str, Any] = {}
            if kinds & {"legacy_lot", "scnt_aggregate", "control_aggregate"}:
                results["aggregate"] = self.confirm_aggregate(
                    job_id, revision, actor, aggregate_reason, connection, False
                )
            if "embryo_candidate" in kinds:
                results["embryos"] = self.confirm_v2_embryos(
                    job_id, revision, actor, site_mappings, embryo_reason, connection, False
                )
            if kinds & {"fish", "specimen"}:
                results["fishSpecimens"] = self.confirm_fish_specimens(
                    job_id, revision, actor, site_mappings, donor_mappings, zero_reason, connection, False
                )
            reference_count = int(
                connection.execute(
                    text(
                        "SELECT COUNT(*) FROM import_record WHERE job_id = :job "
                        "AND record_kind = 'reconciliation' AND status = 'pending'"
                    ),
                    {"job": job_id},
                ).scalar_one()
            )
            connection.execute(
                text(
                    "UPDATE import_record SET status = 'skipped', updated_at = :now "
                    "WHERE job_id = :job AND record_kind = 'reconciliation' AND status = 'pending'"
                ),
                {"job": job_id, "now": now},
            )
            self._finalize_job(
                connection,
                actor,
                job_id,
                now,
                {
                    "components": results,
                    "reconciliationReferenceCount": reference_count,
                    "zeroBypassReason": zero_reason.strip() or None,
                    "aggregateWarningBypassReason": aggregate_reason.strip() or None,
                    "embryoWarningBypassReason": embryo_reason.strip() or None,
                },
            )
            return {
                "jobId": job_id,
                "status": "committed",
                "revision": revision + 1,
                "components": results,
                "reconciliationReferenceCount": reference_count,
            }

    def confirm_fish_specimens(
        self,
        job_id: str,
        revision: int,
        actor: dict[str, Any],
        site_mappings: dict[str, str],
        donor_mappings: dict[str, str],
        zero_bypass_reason: str,
        _connection: Any = None,
        _finalize: bool = True,
    ) -> dict[str, Any]:
        """Atomically import selected fish/specimen sheets after explicit master mapping."""
        if self.engine is None:
            raise APIError(503, "database_required", "Canonical import requires the configured database")
        now = _now()

        def collect(connection: Any) -> list[dict[str, Any]]:
            records = [
                dict(row)
                for row in connection.execute(
                    text(
                        "SELECT * FROM import_record WHERE job_id = :id AND record_kind IN "
                        "('fish', 'specimen') ORDER BY sheet_name, row_no, id"
                    ),
                    {"id": job_id},
                ).mappings()
            ]
            if not records:
                raise APIError(409, "not_ready", "Confirm a job containing only fish and specimen sheets")
            if _finalize:
                self._check_record_kinds(connection, job_id, {"fish", "specimen"})
            return records

        def apply(connection: Any, records: list[dict[str, Any]]) -> tuple[dict, dict, dict]:
            targets: dict[str, tuple[str, str]] = {}
            sites = {
                str(row["id"]): row
                for row in connection.execute(
                    text("SELECT id, time_zone FROM site WHERE active = TRUE AND deleted_at IS NULL")
                ).mappings()
            }
            donors = {
                str(row["id"])
                for row in connection.execute(
                    text("SELECT id FROM donor_cell_line WHERE active = TRUE AND deleted_at IS NULL")
                ).mappings()
            }
            fish_plan: list[tuple[dict[str, Any], dict[str, Any], str, str]] = []
            specimen_plan: list[tuple[dict[str, Any], dict[str, Any]]] = []
            fish_codes: set[str] = set()
            specimen_codes: set[str] = set()
            for record in records:
                meaning = interpret(record["record_kind"], json.loads(record["working_json"]))
                if meaning is None:
                    raise APIError(409, "not_ready", "A selected source record cannot be interpreted")
                if record["record_kind"] == "fish":
                    code = str(meaning.get("fishCode") or "").strip()
                    donor_source = str(meaning.get("donorSource") or "").strip()
                    donor_id = donor_mappings.get(donor_source)
                    site_id = site_mappings.get(record["sheet_name"])
                    if not code or len(code) > 150 or not meaning.get("dob"):
                        raise APIError(
                            409,
                            "fish_incomplete",
                            f"{record['sheet_name']} {record['source_locator']}: fish code or DOB is missing",
                        )
                    if donor_id not in donors or site_id not in sites or not sites[site_id]["time_zone"]:
                        raise APIError(
                            409,
                            "master_mapping_missing",
                            f"{record['sheet_name']} {record['source_locator']}: "
                            "choose an active donor and site with time zone",
                        )
                    norm = code.casefold()
                    if norm in fish_codes:
                        raise APIError(409, "duplicate_fish", f"Fish code {code} appears twice in this import")
                    fish_codes.add(norm)
                    if any(entry["outcome"] == "UNRESOLVED_ZERO" for entry in meaning["observations"]):
                        if not zero_bypass_reason.strip() or len(zero_bypass_reason) > 2000:
                            raise APIError(
                                409,
                                "ambiguous_survival",
                                f"{record['sheet_name']} {record['source_locator']}: "
                                "give a bypass reason for zeros after an undated disposition",
                            )
                    if meaning["warnings"] and any("expected 1 or 0" in warning for warning in meaning["warnings"]):
                        raise APIError(
                            409,
                            "invalid_survival",
                            f"{record['sheet_name']} {record['source_locator']}: fix invalid day flags",
                        )
                    fish_plan.append((record, meaning, site_id, donor_id))
                else:
                    code = str(meaning.get("specimenCode") or "").strip()
                    if not code or len(code) > 50 or not meaning.get("specimenKind"):
                        raise APIError(
                            409,
                            "specimen_incomplete",
                            f"{record['sheet_name']} {record['source_locator']}: specimen code is invalid",
                        )
                    norm = code.casefold()
                    if norm in specimen_codes:
                        raise APIError(409, "duplicate_specimen", f"Specimen code {code} appears twice in this import")
                    specimen_codes.add(norm)
                    specimen_plan.append((record, meaning))
            for code in fish_codes:
                found = connection.execute(
                    text("SELECT id FROM clone_fish WHERE fish_code_norm = :code AND deleted_at IS NULL"),
                    {"code": code},
                ).first()
                if found:
                    raise APIError(409, "duplicate_fish", f"Fish code {code} already exists")
            all_specimens = [
                dict(row)
                for row in connection.execute(text("SELECT id, specimen_code, deleted_at FROM specimen")).mappings()
            ]
            existing_specimens = {
                str(row["specimen_code"]).strip().casefold(): str(row["id"])
                for row in all_specimens
                if row["deleted_at"] is None
            }
            all_specimen_codes = set(existing_specimens)
            for code in specimen_codes:
                if code in all_specimen_codes:
                    raise APIError(409, "duplicate_specimen", f"Specimen code {code} already exists")
            available_specimens = set(existing_specimens) | specimen_codes
            for record, meaning, _, _ in fish_plan:
                missing_codes = [
                    str(code)
                    for code in meaning["sourceSpecimenCodes"]
                    if str(code).strip().casefold() not in available_specimens
                ]
                if missing_codes:
                    raise APIError(
                        409,
                        "specimen_missing",
                        f"{record['sheet_name']} {record['source_locator']}: "
                        f"import specimen {', '.join(missing_codes)} first",
                    )
            sequence_id = "00000000-0000-7000-8000-000000000006"
            next_no = connection.execute(
                text("SELECT next_running_no FROM fish_running_sequence WHERE id = :id FOR UPDATE"), {"id": sequence_id}
            ).scalar_one()
            inserted_specimens: dict[str, str] = dict(existing_specimens)
            for record, meaning in specimen_plan:
                specimen_id = uuid7()
                code = meaning["specimenCode"]
                connection.execute(
                    text(
                        "INSERT INTO specimen (id, clone_fish_id, specimen_code, specimen_kind, specimen_type, "
                        "preservation_state, created_at, updated_at) "
                        "VALUES (:id, NULL, :code, :kind, :type, :preservation, :now, :now)"
                    ),
                    {
                        "id": specimen_id,
                        "code": code,
                        "kind": meaning["specimenKind"],
                        "type": meaning["specimenType"],
                        "preservation": meaning["preservationState"],
                        "now": now,
                    },
                )
                inserted_specimens[code.casefold()] = specimen_id
                targets[record["id"]] = ("specimen", specimen_id)
                insert_audit(
                    connection, audit_entry(actor, "INSERT", "specimen", specimen_id, None, meaning, occurred_at=now)
                )
            fish_count = 0
            observation_count = 0
            historical_rows: list[dict[str, Any]] = []
            links: set[tuple[str, str]] = set()
            for record, meaning, site_id, donor_id in fish_plan:
                fish_id = uuid7()
                exit_date = meaning["exitDate"] if meaning["status"] in {"DEAD", "FROZEN", "DISCARDED"} else None
                exit_reason = meaning["status"] if exit_date else None
                connection.execute(
                    text(
                        "INSERT INTO clone_fish (id, fish_code, running_no, dob, donor_cell_line_id, "
                        "site_id, import_job_id, "
                        "status, life_state, disposition, biological_condition, "
                        "disability_at_registration, is_disabled, sex, fin_clipped, "
                        "exit_date, exit_reason, created_at, updated_at) VALUES "
                        "(:id, :code, :running, :dob, :donor, :site, :job, :status, :life, :disposition, "
                        ":condition, :disabled, :disabled, "
                        "'UNKNOWN', FALSE, :exit_date, :exit_reason, :now, :now)"
                    ),
                    {
                        "id": fish_id,
                        "code": meaning["fishCode"],
                        "running": next_no,
                        "dob": meaning["dob"],
                        "donor": donor_id,
                        "site": site_id,
                        "job": job_id,
                        "status": meaning["status"],
                        "life": meaning["lifeState"],
                        "disposition": meaning["disposition"],
                        "condition": meaning["biologicalCondition"],
                        "disabled": meaning["biologicalCondition"] == "ABNORMAL",
                        "exit_date": exit_date,
                        "exit_reason": exit_reason,
                        "now": now,
                    },
                )
                next_no += 1
                fish_count += 1
                targets[record["id"]] = ("clone_fish", fish_id)
                insert_audit(
                    connection,
                    audit_entry(
                        actor,
                        "INSERT",
                        "clone_fish",
                        fish_id,
                        None,
                        {
                            "fishCode": meaning["fishCode"],
                            "sourceRecordId": record["id"],
                            "disabilityAtRegistration": meaning["biologicalCondition"] == "ABNORMAL",
                            "isDisabled": meaning["biologicalCondition"] == "ABNORMAL",
                        },
                        occurred_at=now,
                    ),
                )
                for code in meaning["sourceSpecimenCodes"]:
                    specimen_id = inserted_specimens.get(str(code).strip().casefold())
                    if specimen_id:
                        links.add((specimen_id, fish_id))
                for entry in meaning["observations"]:
                    if not entry["observedOn"]:
                        continue
                    observation_id = uuid7()
                    historical_rows.append(
                        {
                            "id": observation_id,
                            "import_job_id": job_id,
                            "import_record_id": record["id"],
                            "clone_fish_id": fish_id,
                            "observed_on": entry["observedOn"],
                            "time_precision": "date",
                            "stage_label": f"d{entry['day']}",
                            "outcome": entry["outcome"],
                            "biological_condition": "UNDETERMINED",
                            "raw_value": json.dumps(
                                {"column": entry["sourceColumn"], "value": entry["sourceValue"]}, ensure_ascii=False
                            ),
                            "created_at": now,
                        }
                    )
                    observation_count += 1
            self._insert_many(connection, "historical_observation", historical_rows)
            for specimen_id, fish_id in sorted(links):
                connection.execute(
                    text(
                        "INSERT INTO specimen_fish_link (specimen_id, clone_fish_id, linked_at, import_job_id) "
                        "VALUES (:specimen, :fish, :now, :job)"
                    ),
                    {"specimen": specimen_id, "fish": fish_id, "now": now, "job": job_id},
                )
            connection.execute(
                text("UPDATE fish_running_sequence SET next_running_no = :next WHERE id = :id"),
                {"next": next_no, "id": sequence_id},
            )
            return (
                targets,
                {
                    "fishCount": fish_count,
                    "specimenCount": len(specimen_plan),
                    "historicalObservationCount": observation_count,
                    "zeroBypassReason": zero_bypass_reason.strip() or None,
                },
                {
                    "fishCount": fish_count,
                    "specimenCount": len(specimen_plan),
                    "historicalObservationCount": observation_count,
                },
            )

        return self._commit_job(
            job_id,
            revision,
            actor,
            now,
            connection=_connection,
            finalize=_finalize,
            collect=collect,
            apply=apply,
        )
