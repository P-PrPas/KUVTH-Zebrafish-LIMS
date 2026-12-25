"""Read models of import jobs: records, issues, comparison, results."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import bindparam, text

from ...runtime.errors import APIError
from ...services.import_interpret import interpret
from .base import BACKFILL_FIELDS, ImportBase, _job_payload


def _source_changes(previous: Any, current: Any, prefix: str = "") -> list[dict[str, Any]]:
    if isinstance(previous, dict) and isinstance(current, dict):
        changes: list[dict[str, Any]] = []
        for key in sorted(previous.keys() | current.keys()):
            changes.extend(_source_changes(previous.get(key), current.get(key), f"{prefix}.{key}" if prefix else key))
        return changes
    if previous == current:
        return []
    return [
        {
            "field": prefix,
            "before": str(previous)[:300] if previous is not None else None,
            "after": str(current)[:300] if current is not None else None,
        }
    ]


class ImportReads(ImportBase):
    # Identifiers users recognise: (table, code column, memory resource, memory code key, item kind).
    RESULT_CODES = (
        ("experiment_batch", "batch_code", "batches", "batchCode", "batch"),
        ("clone_fish", "fish_code", "fish", "fishCode", "fish"),
        ("specimen", "specimen_code", "specimens", "specimenCode", "specimen"),
    )
    RESULT_HISTORICAL = (
        "historical_experiment",
        "historical_lot",
        "historical_stage_count",
        "historical_embryo",
        "historical_observation",
    )

    @staticmethod
    def _file_payload(row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "fileName": row["file_name"],
            "sheetName": row["sheet_name"],
            "encoding": row["encoding"],
            "mediaType": row["media_type"],
            "sha256": row["sha256"],
            "sizeBytes": int(row["size_bytes"]),
        }

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        if self.engine is None:
            with self.lock:
                rows = sorted(self.store.import_jobs.values(), key=lambda row: row["created_at"], reverse=True)[:limit]
                return [_job_payload(row) for row in rows]
        with self.engine.connect() as connection:
            rows = (
                connection.execute(
                    text("SELECT * FROM import_job ORDER BY created_at DESC, id DESC LIMIT :limit"), {"limit": limit}
                )
                .mappings()
                .all()
            )
        return [_job_payload(dict(row)) for row in rows]

    def get_job(self, job_id: str) -> dict[str, Any]:
        job = self._job(job_id)
        if self.engine is None:
            with self.lock:
                files = [row for row in self.store.import_files.values() if row["job_id"] == job_id]
                records = [row for row in self.store.import_records.values() if row["job_id"] == job_id]
                issues = [row for row in self.store.import_issues.values() if row["job_id"] == job_id]
                deferred_count = sum(1 for row in self.store.import_unmapped_fields.values() if row["job_id"] == job_id)
        else:
            with self.engine.connect() as connection:
                files = [
                    dict(row)
                    for row in connection.execute(
                        text(
                            "SELECT id, job_id, file_name, sheet_name, encoding, media_type, sha256, size_bytes "
                            "FROM import_source_file WHERE job_id = :id ORDER BY created_at, id"
                        ),
                        {"id": job_id},
                    ).mappings()
                ]
                records = connection.execute(
                    text("SELECT COUNT(*) FROM import_record WHERE job_id = :id"), {"id": job_id}
                ).scalar_one()
                issues = connection.execute(
                    text("SELECT COUNT(*) FROM import_issue WHERE job_id = :id"), {"id": job_id}
                ).scalar_one()
                deferred_count = int(
                    connection.execute(
                        text("SELECT COUNT(*) FROM import_unmapped_field WHERE job_id = :id"), {"id": job_id}
                    ).scalar_one()
                )
        return {
            "job": _job_payload(job),
            "files": [self._file_payload(row) for row in files],
            "recordCount": len(records) if isinstance(records, list) else int(records),
            "issueCount": len(issues) if isinstance(issues, list) else int(issues),
            "deferredFieldCount": deferred_count,
        }

    def list_records(self, job_id: str, offset: int, limit: int) -> list[dict[str, Any]]:
        self._job(job_id)
        if self.engine is None:
            with self.lock:
                rows = [row for row in self.store.import_records.values() if row["job_id"] == job_id]
                rows.sort(key=lambda row: (row["sheet_name"], row["row_no"], row["source_locator"]))
                rows = rows[offset : offset + limit]
        else:
            with self.engine.connect() as connection:
                rows = [
                    dict(row)
                    for row in connection.execute(
                        text(
                            "SELECT * FROM import_record WHERE job_id = :id "
                            "ORDER BY sheet_name, row_no, source_locator LIMIT :limit OFFSET :offset"
                        ),
                        {"id": job_id, "limit": limit, "offset": offset},
                    ).mappings()
                ]
        return [
            {
                "id": str(row["id"]),
                "sheetName": row["sheet_name"],
                "sourceLocator": row["source_locator"],
                "rowNo": int(row["row_no"]),
                "recordKind": row["record_kind"],
                "naturalKey": row["natural_key"],
                "source": json.loads(row["source_json"]),
                "working": json.loads(row["working_json"]),
                "status": row["status"],
                "targetTable": row["target_table"],
                "targetId": str(row["target_id"]) if row["target_id"] else None,
            }
            for row in rows
        ]

    def list_issues(self, job_id: str, offset: int, limit: int) -> list[dict[str, Any]]:
        self._job(job_id)
        if self.engine is None:
            with self.lock:
                rows = [row for row in self.store.import_issues.values() if row["job_id"] == job_id]
                rows.sort(key=lambda row: (row["created_at"], row["id"]))
                rows = rows[offset : offset + limit]
        else:
            with self.engine.connect() as connection:
                rows = [
                    dict(row)
                    for row in connection.execute(
                        text(
                            "SELECT * FROM import_issue WHERE job_id = :id "
                            "ORDER BY created_at, id LIMIT :limit OFFSET :offset"
                        ),
                        {"id": job_id, "limit": limit, "offset": offset},
                    ).mappings()
                ]
        return [
            {
                "id": str(row["id"]),
                "recordId": str(row["record_id"]) if row["record_id"] else None,
                "sourceFileId": str(row["source_file_id"]),
                "sheetName": row["sheet_name"],
                "sourceLocator": row["source_locator"],
                "rowNo": row["row_no"],
                "severity": row["severity"],
                "code": row["code"],
                "sourceColumn": row["source_column"],
                "message": row["message"],
                "sourceValue": row["source_value"],
                "status": row["status"],
                "resolutionValue": row["resolution_value"],
                "resolutionReason": row["resolution_reason"],
                "resolvedByUserId": str(row["resolved_by_user_id"]) if row["resolved_by_user_id"] else None,
            }
            for row in rows
        ]

    def list_deferred_fields(self, offset: int, limit: int) -> dict[str, Any]:
        if self.engine is None:
            with self.lock:
                items = list(self.store.import_unmapped_fields.values())
                items.sort(key=lambda row: (row["created_at"], row["id"]))
                total = len(items)
                rows = items[offset : offset + limit]
            return {
                "total": total,
                "items": [
                    {
                        "id": row["id"],
                        "jobId": row["job_id"],
                        "recordId": row["record_id"],
                        "sourceColumn": row["source_column"],
                        "sourceValue": json.loads(row["source_value"]),
                        "status": row["status"],
                        "targetTable": None,
                        "targetId": None,
                        "targetFields": [],
                        "rowVersion": None,
                    }
                    for row in rows
                ],
            }
        with self.engine.connect() as connection:
            total = int(connection.execute(text("SELECT COUNT(*) FROM import_unmapped_field")).scalar_one())
            rows = [
                dict(row)
                for row in connection.execute(
                    text(
                        "SELECT f.*, r.sheet_name, r.source_locator, r.target_table AS record_target_table, "
                        "r.target_id AS record_target_id, j.status AS job_status "
                        "FROM import_unmapped_field f JOIN import_record r ON r.id = f.record_id "
                        "JOIN import_job j ON j.id = f.job_id "
                        "ORDER BY f.created_at, f.id LIMIT :limit OFFSET :offset"
                    ),
                    {"limit": limit, "offset": offset},
                ).mappings()
            ]
            result = []
            for row in rows:
                table = row["record_target_table"]
                target_id = row["record_target_id"]
                version = None
                if table in BACKFILL_FIELDS and target_id and row["job_status"] == "committed":
                    version = connection.execute(
                        text(f"SELECT row_version FROM {table} WHERE id = :id AND deleted_at IS NULL"),
                        {"id": target_id},
                    ).scalar_one_or_none()
                result.append(
                    {
                        "id": str(row["id"]),
                        "jobId": str(row["job_id"]),
                        "recordId": str(row["record_id"]),
                        "sheetName": row["sheet_name"],
                        "sourceLocator": row["source_locator"],
                        "sourceColumn": row["source_column"],
                        "sourceValue": json.loads(row["source_value"]),
                        "status": row["status"],
                        "targetTable": table,
                        "targetId": str(target_id) if target_id else None,
                        "targetField": row["target_field"],
                        "targetFields": sorted(BACKFILL_FIELDS.get(table, set())) if version else [],
                        "rowVersion": int(version) if version else None,
                    }
                )
            return {"total": total, "items": result}

    def comparison(self, job_id: str, offset: int, limit: int) -> dict[str, Any]:
        self._job(job_id)
        if self.engine is None:
            return {"matchedFiles": [], "records": []}
        with self.engine.connect() as connection:
            files = [
                dict(row)
                for row in connection.execute(
                    text(
                        "SELECT DISTINCT current.file_name AS current_file, prior.file_name AS prior_file, "
                        "prior.job_id AS prior_job_id, prior.sha256, prior_job.status AS prior_job_status "
                        "FROM import_source_file current "
                        "JOIN import_source_file prior ON prior.sha256 = current.sha256 "
                        "JOIN import_job prior_job ON prior_job.id = prior.job_id "
                        "WHERE current.job_id = :job AND prior.job_id <> :job "
                        "ORDER BY current.file_name, prior.job_id LIMIT 100"
                    ),
                    {"job": job_id},
                ).mappings()
            ]
            current = [
                dict(row)
                for row in connection.execute(
                    text(
                        "SELECT r.*, f.file_name FROM import_record r "
                        "JOIN import_source_file f ON f.id = r.source_file_id "
                        "WHERE r.job_id = :job ORDER BY r.sheet_name, r.row_no, r.source_locator "
                        "LIMIT :limit OFFSET :offset"
                    ),
                    {"job": job_id, "limit": limit, "offset": offset},
                ).mappings()
            ]
            comparisons: list[dict[str, Any]] = []
            for record in current:
                working = json.loads(record["working_json"])
                previous = (
                    connection.execute(
                        text(
                            "SELECT prior.id, prior.job_id, prior.working_json, prior.source_json, "
                            "prior.target_table, prior.target_id "
                            "FROM import_record prior JOIN import_source_file prior_file "
                            "ON prior_file.id = prior.source_file_id "
                            "JOIN import_job prior_job ON prior_job.id = prior.job_id "
                            "WHERE prior.job_id <> :job AND prior_job.status = 'committed' "
                            "AND prior.sheet_name = :sheet AND prior.source_locator = :locator "
                            "AND prior.record_kind = :kind AND prior_file.file_name = :file "
                            "ORDER BY prior_job.confirmed_at DESC, prior.id DESC LIMIT 1"
                        ),
                        {
                            "job": job_id,
                            "sheet": record["sheet_name"],
                            "locator": record["source_locator"],
                            "kind": record["record_kind"],
                            "file": record["file_name"],
                        },
                    )
                    .mappings()
                    .first()
                )
                existing = None
                if record["record_kind"] in {"fish", "specimen"}:
                    meaning = interpret(record["record_kind"], working) or {}
                    code = meaning.get("fishCode" if record["record_kind"] == "fish" else "specimenCode")
                    if code:
                        table = "clone_fish" if record["record_kind"] == "fish" else "specimen"
                        code_column = "fish_code_norm" if table == "clone_fish" else "specimen_code_norm"
                        existing = connection.execute(
                            text(f"SELECT id FROM {table} WHERE {code_column} = :code AND deleted_at IS NULL"),
                            {"code": str(code).strip().casefold()},
                        ).scalar_one_or_none()
                if previous is None and existing is None:
                    continue
                previous_working = json.loads(previous["working_json"]) if previous else None
                changes = _source_changes(previous_working, working) if previous else []
                comparisons.append(
                    {
                        "recordId": str(record["id"]),
                        "sheetName": record["sheet_name"],
                        "sourceLocator": record["source_locator"],
                        "recordKind": record["record_kind"],
                        "activeTargetId": str(existing) if existing else None,
                        "previousJobId": str(previous["job_id"]) if previous else None,
                        "previousRecordId": str(previous["id"]) if previous else None,
                        "sameSourcePosition": previous is not None,
                        "sourceChanged": json.loads(previous["source_json"]) != json.loads(record["source_json"])
                        if previous
                        else None,
                        "workingChanged": bool(changes) if previous else None,
                        "changedFieldCount": len(changes),
                        "changedFields": changes[:40],
                    }
                )
        return {
            "matchedFiles": [
                {
                    "currentFile": row["current_file"],
                    "priorFile": row["prior_file"],
                    "priorJobId": str(row["prior_job_id"]),
                    "priorJobStatus": row["prior_job_status"],
                    "sha256": row["sha256"],
                }
                for row in files
            ],
            "records": comparisons,
        }

    def source_file(self, job_id: str, file_id: str) -> tuple[str, str, bytes]:
        self._job(job_id)
        if self.engine is None:
            with self.lock:
                row = self.store.import_files.get(file_id)
                if row is None or row["job_id"] != job_id:
                    raise APIError(404, "not_found", "Source file was not found")
        else:
            with self.engine.connect() as connection:
                row = (
                    connection.execute(
                        text(
                            "SELECT file_name, media_type, content FROM import_source_file "
                            "WHERE id = :file_id AND job_id = :job_id"
                        ),
                        {"file_id": file_id, "job_id": job_id},
                    )
                    .mappings()
                    .first()
                )
                if row is None:
                    raise APIError(404, "not_found", "Source file was not found")
        return str(row["file_name"]), str(row["media_type"]), bytes(row["content"])

    def interpretation(self, job_id: str, record_id: str) -> dict[str, Any]:
        self._job(job_id)
        if self.engine is None:
            with self.lock:
                row = self.store.import_records.get(record_id)
                if row is None or row["job_id"] != job_id:
                    raise APIError(404, "not_found", "Import record was not found")
        else:
            with self.engine.connect() as connection:
                row = (
                    connection.execute(
                        text("SELECT record_kind, working_json FROM import_record WHERE id = :id AND job_id = :job"),
                        {"id": record_id, "job": job_id},
                    )
                    .mappings()
                    .first()
                )
                if row is None:
                    raise APIError(404, "not_found", "Import record was not found")
        meaning = interpret(row["record_kind"], json.loads(row["working_json"]))
        if meaning is None:
            raise APIError(422, "not_interpreted", "This source layout has no interpretation yet")
        return {"recordId": record_id, "interpretation": meaning}

    def mapping_requirements(self, job_id: str) -> dict[str, Any]:
        self._job(job_id)
        if self.engine is None:
            with self.lock:
                rows = [row for row in self.store.import_records.values() if row["job_id"] == job_id]
                unresolved_count = sum(
                    1
                    for issue in self.store.import_issues.values()
                    if issue["job_id"] == job_id
                    and issue["status"] == "open"
                    and issue["severity"] in {"blocking", "overridable"}
                )
        else:
            with self.engine.connect() as connection:
                rows = [
                    dict(row)
                    for row in connection.execute(
                        text(
                            "SELECT record_kind, sheet_name, source_locator, working_json "
                            "FROM import_record WHERE job_id = :id"
                        ),
                        {"id": job_id},
                    ).mappings()
                ]
                unresolved_count = int(
                    connection.execute(
                        text(
                            "SELECT COUNT(*) FROM import_issue WHERE job_id = :id AND status = 'open' "
                            "AND severity IN ('blocking', 'overridable')"
                        ),
                        {"id": job_id},
                    ).scalar_one()
                )
        donor_sources: set[str] = set()
        sites: set[str] = set()
        kinds: set[str] = set()
        ambiguous_zero: list[str] = []
        aggregate_warnings: list[str] = []
        embryo_warnings: list[str] = []
        for row in rows:
            kinds.add(row["record_kind"])
            if row["record_kind"] == "embryo_candidate":
                sites.add(row["sheet_name"])
                meaning = interpret("embryo_candidate", json.loads(row["working_json"])) or {}
                embryo_warnings.extend(
                    f"{row['sheet_name']} {row.get('source_locator', '')}: {warning}"
                    for warning in meaning.get("warnings", [])
                )
            if row["record_kind"] in {"legacy_lot", "scnt_aggregate", "control_aggregate"}:
                meaning = interpret(row["record_kind"], json.loads(row["working_json"])) or {}
                aggregate_warnings.extend(
                    f"{row['sheet_name']} {row.get('source_locator', '')}: {warning}"
                    for warning in meaning.get("warnings", [])
                )
            if row["record_kind"] != "fish":
                continue
            meaning = interpret("fish", json.loads(row["working_json"])) or {}
            donor_sources.add(str(meaning.get("donorSource") or "").strip())
            sites.add(row["sheet_name"])
            if any(entry["outcome"] == "UNRESOLVED_ZERO" for entry in meaning["observations"]):
                ambiguous_zero.append(f"{row['sheet_name']} {row.get('source_locator', '')}".strip())
        groups = sum(
            (
                bool(kinds & {"fish", "specimen"}),
                bool(kinds & {"legacy_lot", "scnt_aggregate", "control_aggregate"}),
                "embryo_candidate" in kinds,
            )
        )
        supported_kinds = {
            "fish",
            "specimen",
            "legacy_lot",
            "scnt_aggregate",
            "control_aggregate",
            "embryo_candidate",
            "sheet_metadata",
            "reconciliation",
        }
        return {
            "donorSources": sorted(donor_sources),
            "canConfirmTemplate": bool(rows) and all(row["record_kind"].startswith("schema:") for row in rows),
            "sheetNames": sorted(sites),
            "recordKinds": sorted(kinds),
            "ambiguousZeroRecords": ambiguous_zero,
            "unresolvedIssueCount": unresolved_count,
            "aggregateWarningCount": len(aggregate_warnings),
            "aggregateWarningPreview": aggregate_warnings[:30],
            "embryoWarningCount": len(embryo_warnings),
            "embryoWarningPreview": embryo_warnings[:30],
            "canConfirmFishSpecimens": bool(rows) and kinds <= {"fish", "specimen"},
            "canConfirmAggregate": bool(rows) and kinds <= {"legacy_lot", "scnt_aggregate", "control_aggregate"},
            "canConfirmEmbryos": "embryo_candidate" in kinds and kinds <= {"embryo_candidate", "sheet_metadata"},
            "canConfirmMixed": ((groups >= 2 or "reconciliation" in kinds) and kinds <= supported_kinds),
        }

    def fish_statuses(self, job_id: str) -> list[dict[str, Any]]:
        self._job(job_id)
        if self.engine is None:
            return []
        with self.engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT id, fish_code, status, life_state, disposition, exit_date, row_version "
                    "FROM clone_fish WHERE import_job_id = :job AND deleted_at IS NULL ORDER BY running_no"
                ),
                {"job": job_id},
            ).mappings()
            return [
                {
                    "id": str(row["id"]),
                    "fishCode": row["fish_code"],
                    "status": row["status"],
                    "lifeState": row["life_state"],
                    "disposition": row["disposition"],
                    "exitDate": row["exit_date"].isoformat() if row["exit_date"] else None,
                    "rowVersion": int(row["row_version"]),
                }
                for row in rows
            ]

    def historical_summary(self, job_id: str) -> dict[str, Any]:
        self._job(job_id)
        if self.engine is None:
            return {"stageCounts": [], "observations": []}
        with self.engine.connect() as connection:
            stages = [
                dict(row)
                for row in connection.execute(
                    text(
                        "SELECT stage_label, arm_type, COUNT(*) AS source_count, "
                        "SUM(n_total) AS n_total, SUM(n_alive) AS n_alive, "
                        "SUM(n_normal) AS n_normal, SUM(n_abnormal) AS n_abnormal, "
                        "SUM(numerator) AS numerator, SUM(denominator) AS denominator "
                        "FROM historical_stage_count WHERE import_job_id = :job AND deleted_at IS NULL "
                        "GROUP BY stage_label, arm_type ORDER BY stage_label, arm_type"
                    ),
                    {"job": job_id},
                ).mappings()
            ]
            observations = [
                dict(row)
                for row in connection.execute(
                    text(
                        "SELECT CASE WHEN historical_embryo_id IS NOT NULL OR embryo_id IS NOT NULL "
                        "THEN 'embryo' WHEN clone_fish_id IS NOT NULL THEN 'fish' "
                        "ELSE 'unassigned' END AS subject_type, "
                        "stage_label, outcome, time_precision, COUNT(*) AS observation_count "
                        "FROM historical_observation WHERE import_job_id = :job AND deleted_at IS NULL "
                        "GROUP BY CASE WHEN historical_embryo_id IS NOT NULL OR embryo_id IS NOT NULL "
                        "THEN 'embryo' WHEN clone_fish_id IS NOT NULL THEN 'fish' ELSE 'unassigned' END, "
                        "stage_label, outcome, time_precision "
                        "ORDER BY subject_type, stage_label, outcome, time_precision"
                    ),
                    {"job": job_id},
                ).mappings()
            ]
        return {
            "stageCounts": [
                {
                    "stageLabel": row["stage_label"],
                    "armType": row["arm_type"],
                    "sourceCount": int(row["source_count"]),
                    **{
                        key: int(row[column]) if row[column] is not None else None
                        for key, column in (
                            ("nTotal", "n_total"),
                            ("nAlive", "n_alive"),
                            ("nNormal", "n_normal"),
                            ("nAbnormal", "n_abnormal"),
                            ("numerator", "numerator"),
                            ("denominator", "denominator"),
                        )
                    },
                }
                for row in stages
            ],
            "observations": [
                {
                    "subjectType": row["subject_type"],
                    "stageLabel": row["stage_label"],
                    "outcome": row["outcome"],
                    "timePrecision": row["time_precision"],
                    "count": int(row["observation_count"]),
                }
                for row in observations
            ],
        }

    def result(self, job_id: str, offset: int, limit: int) -> dict[str, Any]:
        """What a committed job created: the revert enumeration (manifest or targets) plus job-scoped history."""
        job = self._job(job_id)
        empty = {"counts": [], "total": 0, "items": []}
        if job["status"] != "committed":
            return empty
        if self.engine is None:
            created = dict(job.get("created") or {})
            counts = {table: len(ids) for table, ids in created.items()}
        else:
            with self.engine.connect() as connection:
                # Older jobs lack createdIds; fall back to the revert manifest, then to record targets.
                recorded = self._rollback_manifest(connection, job_id, "createdIds")
                rollback = recorded or self._rollback_manifest(connection, job_id)
                if rollback is not None:
                    created = {table: sorted(rows) for table, rows in rollback.items()}
                else:
                    created = {}
                    for row in connection.execute(
                        text(
                            "SELECT target_table, target_id FROM import_record "
                            "WHERE job_id = :job AND status = 'imported' ORDER BY target_id"
                        ),
                        {"job": job_id},
                    ).mappings():
                        created.setdefault(row["target_table"], []).append(str(row["target_id"]))
                counts = {table: len(ids) for table, ids in created.items()}
                for table in self.RESULT_HISTORICAL:
                    counts.pop(table, None)
                    total = connection.execute(
                        text(f"SELECT COUNT(*) FROM {table} WHERE import_job_id = :job AND deleted_at IS NULL"),
                        {"job": job_id},
                    ).scalar_one()
                    if total:
                        counts[table] = int(total)
        refs = [
            (kind, table, column, resource, key, id_)
            for table, column, resource, key, kind in self.RESULT_CODES
            for id_ in created.get(table, [])
        ]
        page = refs[offset : offset + limit]
        codes: dict[str, str] = {}
        if self.engine is None:
            with self.lock:
                entities = self.store.state.entities
                for _, _, _, resource, key, id_ in page:
                    if id_ in entities[resource]:
                        codes[id_] = entities[resource][id_][key]
        else:
            with self.engine.connect() as connection:
                for table, column in {(row[1], row[2]) for row in page}:
                    ids = [row[5] for row in page if row[1] == table]
                    codes.update(
                        {
                            str(row["id"]): row["code"]
                            for row in connection.execute(
                                text(f"SELECT id, {column} AS code FROM {table} WHERE id IN :ids").bindparams(
                                    bindparam("ids", expanding=True)
                                ),
                                {"ids": ids},
                            ).mappings()
                        }
                    )
        return {
            "counts": [{"entity": table, "count": count} for table, count in counts.items()],
            "total": len(refs),
            "items": [{"kind": kind, "id": id_, "code": codes.get(id_, id_)} for kind, _, _, _, _, id_ in page],
        }

    def historical_structure(self, job_id: str, offset: int, limit: int) -> dict[str, Any]:
        self._job(job_id)
        if self.engine is None:
            return {"total": 0, "items": []}
        filter_sql = (
            "e.deleted_at IS NULL AND (e.import_job_id = :job OR EXISTS ("
            "SELECT 1 FROM historical_stage_count c WHERE c.historical_experiment_id = e.id "
            "AND c.import_job_id = :job AND c.deleted_at IS NULL) OR EXISTS ("
            "SELECT 1 FROM historical_embryo h WHERE h.historical_experiment_id = e.id "
            "AND h.import_job_id = :job AND h.deleted_at IS NULL))"
        )
        with self.engine.connect() as connection:
            total = int(
                connection.execute(
                    text(f"SELECT COUNT(*) FROM historical_experiment e WHERE {filter_sql}"), {"job": job_id}
                ).scalar_one()
            )
            experiments = [
                dict(row)
                for row in connection.execute(
                    text(
                        f"SELECT e.* FROM historical_experiment e WHERE {filter_sql} "
                        "ORDER BY e.experiment_date, e.id LIMIT :limit OFFSET :offset"
                    ),
                    {"job": job_id, "limit": limit, "offset": offset},
                ).mappings()
            ]
            items = []
            for experiment in experiments:
                lots = [
                    dict(row)
                    for row in connection.execute(
                        text(
                            "SELECT id, import_job_id, lot_no_source, donor_source, injection_source, "
                            "activation_local_time FROM historical_lot "
                            "WHERE historical_experiment_id = :id AND deleted_at IS NULL "
                            "ORDER BY lot_no_source, id"
                        ),
                        {"id": experiment["id"]},
                    ).mappings()
                ]
                items.append(
                    {
                        "id": str(experiment["id"]),
                        "importJobId": str(experiment["import_job_id"]),
                        "sourceSheet": experiment["source_sheet"],
                        "sourceKind": experiment["source_kind"],
                        "experimentDate": experiment["experiment_date"].isoformat()
                        if experiment["experiment_date"]
                        else None,
                        "siteId": str(experiment["site_id"]) if experiment["site_id"] else None,
                        "recipientSource": experiment["recipient_source"],
                        "eggCodeSource": experiment["egg_code_source"],
                        "groupSource": experiment["group_source"],
                        "csofSource": experiment["csof_source"],
                        "lots": [
                            {
                                "id": str(lot["id"]),
                                "importJobId": str(lot["import_job_id"]),
                                "lotNoSource": lot["lot_no_source"],
                                "donorSource": lot["donor_source"],
                                "injectionSource": lot["injection_source"],
                                "activationLocalTime": lot["activation_local_time"],
                            }
                            for lot in lots
                        ],
                    }
                )
        return {"total": total, "items": items}
