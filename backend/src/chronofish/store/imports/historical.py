"""Committing aggregate counts and per-embryo history that have no live experiment to attach to."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import text

from ...runtime.errors import APIError
from ...runtime.values import uuid7
from ...services.import_interpret import embryo_validation_errors, interpret
from .base import ImportBase, _now


def _historical_timestamp(day: str, clock: str | None, time_zone: str, activation_clock: str | None) -> datetime | None:
    if not clock or not activation_clock or clock < activation_clock:
        return None
    try:
        zone = ZoneInfo(time_zone)
        local = datetime.combine(date.fromisoformat(day), time.fromisoformat(clock))
        earlier = local.replace(tzinfo=zone, fold=0)
        later = local.replace(tzinfo=zone, fold=1)
        if earlier.utcoffset() != later.utcoffset():
            return None
        utc = earlier.astimezone(UTC)
        if utc.astimezone(zone).replace(tzinfo=None) != local:
            return None
        return utc.replace(tzinfo=None)
    except (ValueError, ZoneInfoNotFoundError):
        return None


class ImportHistorical(ImportBase):
    def confirm_aggregate(
        self,
        job_id: str,
        revision: int,
        actor: dict[str, Any],
        warning_reason: str,
        _connection: Any = None,
        _finalize: bool = True,
    ) -> dict[str, Any]:
        """Keep historical counts outside operational timing metrics, in one transaction."""
        if self.engine is None:
            raise APIError(503, "database_required", "Canonical import requires the configured database")
        now = _now()

        def collect(connection: Any) -> list[dict[str, Any]]:
            records = [
                dict(row)
                for row in connection.execute(
                    text(
                        "SELECT * FROM import_record WHERE job_id = :id AND record_kind IN "
                        "('legacy_lot', 'scnt_aggregate', 'control_aggregate') ORDER BY sheet_name, row_no, id"
                    ),
                    {"id": job_id},
                ).mappings()
            ]
            if not records:
                raise APIError(409, "not_ready", "Confirm a job containing only historical count sheets")
            if _finalize:
                self._check_record_kinds(connection, job_id, {"legacy_lot", "scnt_aggregate", "control_aggregate"})
            return records

        def apply(connection: Any, records: list[dict[str, Any]]) -> tuple[dict, dict, dict]:
            rows: list[dict[str, Any]] = []
            first_ids: dict[str, str] = {}
            warnings: list[str] = []
            msu_site_id = connection.execute(
                text("SELECT id FROM site WHERE code_norm = 'msu' AND active = TRUE AND deleted_at IS NULL LIMIT 1")
            ).scalar_one_or_none()
            for record in records:
                working = json.loads(record["working_json"])
                meaning = interpret(record["record_kind"], working)
                if meaning is None or not meaning["counts"]:
                    raise APIError(
                        409, "counts_missing", f"{record['sheet_name']} {record['source_locator']}: no usable counts"
                    )
                warnings.extend(
                    f"{record['sheet_name']} {record['source_locator']}: {warning}" for warning in meaning["warnings"]
                )
                cells = working.get("cells", working)
                context = working.get("context", {})
                if record["record_kind"] == "legacy_lot":
                    experiment_id = self._historical_experiment(
                        connection,
                        job_id,
                        now,
                        "V1_RAW",
                        record["sheet_name"],
                        meaning["observedOn"],
                        None,
                        context.get("recipientEgg"),
                        cells.get("G"),
                        cells.get("H"),
                        context.get("csofLot"),
                        record["source_locator"],
                    )
                    lot_id = self._historical_lot(
                        connection, job_id, experiment_id, now, cells.get("M"), cells.get("I")
                    )
                elif record["record_kind"] == "scnt_aggregate":
                    experiment_id = self._historical_experiment(
                        connection,
                        job_id,
                        now,
                        "MSU_AGGREGATE",
                        record["sheet_name"],
                        meaning["observedOn"],
                        str(msu_site_id) if msu_site_id else None,
                        group=record["sheet_name"],
                        fallback=record["source_locator"],
                    )
                    lot_id = None
                else:
                    experiment_id = self._historical_experiment(
                        connection,
                        job_id,
                        now,
                        "QC_CONTROL",
                        record["sheet_name"],
                        meaning["observedOn"],
                        None,
                        egg=cells.get("B"),
                        fallback=record["source_locator"],
                    )
                    lot_id = None
                if (
                    lot_id is None
                    and connection.execute(
                        text(
                            "SELECT id FROM historical_stage_count WHERE historical_experiment_id = :experiment "
                            "AND import_job_id <> :job AND deleted_at IS NULL LIMIT 1"
                        ),
                        {"experiment": experiment_id, "job": job_id},
                    ).first()
                ):
                    raise APIError(
                        409,
                        "duplicate_aggregate",
                        f"{record['sheet_name']} {record['source_locator']}: historical counts already imported",
                    )
                for count in meaning["counts"]:
                    count_id = uuid7()
                    first_ids.setdefault(record["id"], count_id)
                    rows.append(
                        {
                            "id": count_id,
                            "import_job_id": job_id,
                            "import_record_id": record["id"],
                            "historical_experiment_id": experiment_id,
                            "historical_lot_id": lot_id,
                            "stage_label": count["stageLabel"],
                            "observed_on": count["observedOn"],
                            "n_total": count.get("nTotal"),
                            "n_alive": count.get("nAlive"),
                            "n_normal": count.get("nNormal"),
                            "n_abnormal": count.get("nAbnormal"),
                            "numerator": count.get("numerator"),
                            "denominator": count.get("denominator"),
                            "raw_value": json.dumps(
                                {
                                    "column": count["sourceColumn"],
                                    "row": count.get("sourceRow", record["row_no"]),
                                    "value": count["sourceValue"],
                                },
                                ensure_ascii=False,
                            ),
                            "created_at": now,
                        }
                    )
            if warnings and (not warning_reason.strip() or len(warning_reason) > 2000):
                raise APIError(
                    409, "aggregate_warning", "Some counts or dates could not be interpreted; provide a bypass reason"
                )
            self._insert_many(connection, "historical_stage_count", rows)
            targets = {record["id"]: ("historical_stage_count", first_ids[record["id"]]) for record in records}
            return (
                targets,
                {
                    "historicalCountRows": len(rows),
                    "warningCount": len(warnings),
                    "warningBypassReason": warning_reason.strip() or None,
                },
                {"historicalCountRows": len(rows), "warningCount": len(warnings)},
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

    def confirm_v2_embryos(
        self,
        job_id: str,
        revision: int,
        actor: dict[str, Any],
        site_mappings: dict[str, str],
        warning_reason: str,
        _connection: Any = None,
        _finalize: bool = True,
    ) -> dict[str, Any]:
        """Commit V2 identities and observations without inventing operational lots."""
        if self.engine is None:
            raise APIError(503, "database_required", "Canonical import requires the configured database")
        now = _now()

        def collect(connection: Any) -> list[dict[str, Any]]:
            records = [
                dict(row)
                for row in connection.execute(
                    text(
                        "SELECT * FROM import_record WHERE job_id = :id AND record_kind IN "
                        "('embryo_candidate', 'sheet_metadata') ORDER BY sheet_name, row_no, id"
                    ),
                    {"id": job_id},
                ).mappings()
            ]
            if not any(row["record_kind"] == "embryo_candidate" for row in records):
                raise APIError(409, "not_ready", "Confirm a job containing only V2 embryo sheets")
            if _finalize:
                self._check_record_kinds(connection, job_id, {"embryo_candidate", "sheet_metadata"})
            return records

        def apply(connection: Any, records: list[dict[str, Any]]) -> tuple[dict, dict, dict]:
            sites = {
                str(row["id"]): row["time_zone"]
                for row in connection.execute(
                    text("SELECT id, time_zone FROM site WHERE active = TRUE AND deleted_at IS NULL")
                ).mappings()
            }
            embryo_rows: list[dict[str, Any]] = []
            observation_rows: list[dict[str, Any]] = []
            control_rows: list[dict[str, Any]] = []
            control_sources: dict[tuple[str, int, str], Any] = {}
            record_targets: dict[str, str] = {}
            source_keys: set[str] = set()
            warnings: list[str] = []
            for record in records:
                if record["record_kind"] == "sheet_metadata":
                    continue
                meaning = interpret("embryo_candidate", json.loads(record["working_json"]))
                if meaning is None:
                    raise APIError(409, "not_ready", "An embryo row cannot be interpreted")
                day = meaning["experimentDate"]
                running = str(meaning.get("sourceRunningNumber") or "").strip()
                errors = embryo_validation_errors(meaning)
                if errors:
                    raise APIError(
                        409,
                        "embryo_incomplete",
                        f"{record['sheet_name']} {errors[0][0]}{record['row_no']}: {errors[0][1]}",
                    )
                site_id = site_mappings.get(record["sheet_name"])
                time_zone = sites.get(site_id or "")
                if not time_zone:
                    raise APIError(
                        409, "master_mapping_missing", f"{record['sheet_name']}: choose an active site with time zone"
                    )
                egg_key = str(meaning.get("eggCodeSource") or "").strip().casefold()
                lot_key = str(meaning.get("lotNoSource") or "").strip().casefold()
                group_key = str(meaning.get("groupSource") or "").strip().casefold()
                source_key = self._historical_key(site_id, day, egg_key, group_key, lot_key, running.casefold())
                if len(source_key) > 300 or source_key in source_keys:
                    raise APIError(
                        409,
                        "duplicate_embryo",
                        f"{record['sheet_name']} {record['source_locator']}: duplicate embryo identity",
                    )
                source_keys.add(source_key)
                if connection.execute(
                    text("SELECT id FROM historical_embryo WHERE source_key = :key AND deleted_at IS NULL"),
                    {"key": source_key},
                ).first():
                    raise APIError(
                        409,
                        "duplicate_embryo",
                        f"{record['sheet_name']} {record['source_locator']}: embryo already imported",
                    )
                source_fields = {
                    "activation_source": meaning.get("activationSource"),
                    "recipient_source": meaning.get("recipientSource"),
                    "egg_code_source": meaning.get("eggCodeSource"),
                    "group_source": meaning.get("groupSource"),
                    "injection_source": meaning.get("injectionSource"),
                    "lot_no_source": meaning.get("lotNoSource"),
                }
                experiment_id = self._historical_experiment(
                    connection,
                    job_id,
                    now,
                    "V2_RAW",
                    record["sheet_name"],
                    day,
                    site_id,
                    meaning.get("recipientSource"),
                    meaning.get("eggCodeSource"),
                    meaning.get("groupSource"),
                    meaning.get("csofSource"),
                    record["source_locator"],
                )
                lot_id = self._historical_lot(
                    connection,
                    job_id,
                    experiment_id,
                    now,
                    meaning.get("lotNoSource"),
                    injection=meaning.get("injectionSource"),
                    activation_clock=meaning.get("activationLocalTime"),
                )
                embryo_id = uuid7()
                record_targets[record["id"]] = embryo_id
                embryo_rows.append(
                    {
                        "id": embryo_id,
                        "import_job_id": job_id,
                        "import_record_id": record["id"],
                        "historical_experiment_id": experiment_id,
                        "historical_lot_id": lot_id,
                        "source_key": source_key,
                        "source_running_no": running,
                        "experiment_date": day,
                        "site_id": site_id,
                        "activation_local_time": meaning["activationLocalTime"],
                        **{name: str(value) if value is not None else None for name, value in source_fields.items()},
                        "created_at": now,
                    }
                )
                warnings.extend(
                    f"{record['sheet_name']} {record['source_locator']}: {warning}" for warning in meaning["warnings"]
                )
                for entry in meaning["controlCounts"]:
                    source_row = int(entry.get("sourceRow") or record["row_no"])
                    key = (record["sheet_name"], source_row, entry["sourceColumn"])
                    if key in control_sources:
                        if control_sources[key] != entry["sourceValue"]:
                            raise APIError(
                                409,
                                "control_changed",
                                f"{record['sheet_name']} {entry['sourceColumn']}{source_row}: "
                                "control value differs across embryo rows",
                            )
                        continue
                    control_sources[key] = entry["sourceValue"]
                    control_rows.append(
                        {
                            "id": uuid7(),
                            "import_job_id": job_id,
                            "import_record_id": record["id"],
                            "historical_experiment_id": experiment_id,
                            "historical_lot_id": None,
                            "arm_type": entry["armType"],
                            "stage_label": entry["stageLabel"],
                            "observed_on": None,
                            "n_normal": entry.get("nNormal"),
                            "n_abnormal": entry.get("nAbnormal"),
                            "raw_value": json.dumps(
                                {"column": entry["sourceColumn"], "row": source_row, "value": entry["sourceValue"]},
                                ensure_ascii=False,
                            ),
                            "created_at": now,
                        }
                    )
                for entry in meaning["stageObservations"]:
                    exact = _historical_timestamp(
                        day, entry["observedLocalTime"], time_zone, meaning["activationLocalTime"]
                    )
                    if entry["timePrecision"] == "exact" and exact is None:
                        warnings.append(
                            f"{record['sheet_name']} {record['source_locator']} {entry['sourceColumn']}: "
                            "clock cannot identify an unambiguous same-day instant"
                        )
                    observation_rows.append(
                        {
                            "id": uuid7(),
                            "import_job_id": job_id,
                            "import_record_id": record["id"],
                            "historical_embryo_id": embryo_id,
                            "observed_on": day,
                            "observed_at": exact,
                            "time_precision": "exact" if exact else "date",
                            "stage_label": entry["stageLabel"],
                            "outcome": entry["outcome"],
                            "biological_condition": entry["condition"],
                            "raw_value": json.dumps(
                                {
                                    "column": entry["sourceColumn"],
                                    "row": record["row_no"],
                                    "value": entry["sourceValue"],
                                    "localTime": entry["observedLocalTime"],
                                },
                                ensure_ascii=False,
                            ),
                            "created_at": now,
                        }
                    )
                for entry in meaning["dailySurvival"]:
                    if not entry["observedOn"]:
                        continue
                    observation_rows.append(
                        {
                            "id": uuid7(),
                            "import_job_id": job_id,
                            "import_record_id": record["id"],
                            "historical_embryo_id": embryo_id,
                            "observed_on": entry["observedOn"],
                            "observed_at": None,
                            "time_precision": "date",
                            "stage_label": f"d{entry['day']}",
                            "outcome": entry["outcome"],
                            "biological_condition": "UNDETERMINED",
                            "raw_value": json.dumps(
                                {
                                    "column": entry["sourceColumn"],
                                    "row": record["row_no"],
                                    "value": entry["sourceValue"],
                                },
                                ensure_ascii=False,
                            ),
                            "created_at": now,
                        }
                    )
            if warnings and (not warning_reason.strip() or len(warning_reason) > 2000):
                raise APIError(
                    409, "embryo_warning", "Some embryo values or times are uncertain; provide a bypass reason"
                )
            self._insert_many(connection, "historical_embryo", embryo_rows)
            self._insert_many(connection, "historical_observation", observation_rows)
            self._insert_many(connection, "historical_stage_count", control_rows)
            targets = {record_id: ("historical_embryo", embryo) for record_id, embryo in record_targets.items()}
            for record in records:
                if record["record_kind"] == "sheet_metadata":
                    connection.execute(
                        text("UPDATE import_record SET status = 'skipped', updated_at = :now WHERE id = :id"),
                        {"now": now, "id": record["id"]},
                    )
            counts = {
                "historicalEmbryoCount": len(embryo_rows),
                "historicalObservationCount": len(observation_rows),
                "historicalControlCount": len(control_rows),
            }
            return (
                targets,
                {
                    **counts,
                    "sourceMetadataRetainedCount": len(records) - len(embryo_rows),
                    "warningCount": len(warnings),
                    "warningBypassReason": warning_reason.strip() or None,
                },
                {**counts, "warningCount": len(warnings)},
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

    @staticmethod
    def _historical_key(*parts: Any) -> str:
        return hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()

    def _historical_experiment(
        self,
        connection: Any,
        job_id: str,
        now: datetime,
        source_kind: str,
        sheet: str,
        day: str | None,
        site_id: str | None,
        recipient: Any = None,
        egg: Any = None,
        group: Any = None,
        csof: Any = None,
        fallback: str | None = None,
    ) -> str:
        fields = {"recipient_source": recipient, "egg_code_source": egg, "group_source": group, "csof_source": csof}
        limits = {"recipient_source": 300, "egg_code_source": 150, "group_source": 150, "csof_source": 150}
        if any(len(str(value)) > limits[name] for name, value in fields.items() if value is not None):
            raise APIError(409, "source_label_too_long", f"{sheet}: historical experiment label is too long")
        key = self._historical_key(
            source_kind,
            sheet.casefold(),
            day,
            site_id,
            *[str(value).strip().casefold() if value is not None else "" for value in fields.values()],
            fallback if not day else None,
        )
        existing = connection.execute(
            text("SELECT id FROM historical_experiment WHERE source_key = :key AND deleted_at IS NULL FOR UPDATE"),
            {"key": key},
        ).scalar_one_or_none()
        if existing:
            return str(existing)
        experiment_id = uuid7()
        connection.execute(
            text(
                "INSERT INTO historical_experiment "
                "(id, import_job_id, source_key, source_sheet, source_kind, experiment_date, site_id, "
                "recipient_source, egg_code_source, group_source, csof_source, created_at) "
                "VALUES (:id, :job, :key, :sheet, :kind, :day, :site, :recipient, :egg, :group, :csof, :now)"
            ),
            {
                "id": experiment_id,
                "job": job_id,
                "key": key,
                "sheet": sheet,
                "kind": source_kind,
                "day": day,
                "site": site_id,
                "recipient": str(recipient) if recipient is not None else None,
                "egg": str(egg) if egg is not None else None,
                "group": str(group) if group is not None else None,
                "csof": str(csof) if csof is not None else None,
                "now": now,
            },
        )
        return experiment_id

    def _historical_lot(
        self,
        connection: Any,
        job_id: str,
        experiment_id: str,
        now: datetime,
        lot_no: Any,
        donor: Any = None,
        injection: Any = None,
        activation_clock: str | None = None,
        *,
        donor_cell_line_id: str | None = None,
    ) -> str | None:
        lot = str(lot_no).strip() if lot_no is not None else ""
        if not lot:
            return None
        if len(lot) > 100 or any(len(str(value)) > 300 for value in (donor, injection) if value is not None):
            raise APIError(409, "source_label_too_long", "Historical lot label is too long")
        key = self._historical_key(experiment_id, lot.casefold())
        existing = (
            connection.execute(
                text(
                    "SELECT id, import_job_id FROM historical_lot WHERE source_key = :key "
                    "AND deleted_at IS NULL FOR UPDATE"
                ),
                {"key": key},
            )
            .mappings()
            .first()
        )
        if existing:
            if str(existing["import_job_id"]) != job_id:
                raise APIError(409, "duplicate_lot", f"Historical lot {lot} was already imported")
            return str(existing["id"])
        lot_id = uuid7()
        connection.execute(
            text(
                "INSERT INTO historical_lot (id, import_job_id, historical_experiment_id, source_key, "
                "lot_no_source, donor_source, donor_cell_line_id, injection_source, activation_local_time, created_at) "
                "VALUES (:id, :job, :experiment, :key, :lot, :donor, :donor_id, :injection, :clock, :now)"
            ),
            {
                "id": lot_id,
                "job": job_id,
                "experiment": experiment_id,
                "key": key,
                "lot": lot,
                "donor": str(donor) if donor is not None else None,
                "donor_id": donor_cell_line_id,
                "injection": str(injection) if injection is not None else None,
                "clock": activation_clock,
                "now": now,
            },
        )
        return lot_id
