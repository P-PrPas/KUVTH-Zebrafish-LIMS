"""Durable import drafts, isolated from the live entity snapshot."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import bindparam, text

from ..runtime.audit import audit_entry, insert_audit
from ..runtime.errors import APIError
from ..runtime.mutations import WriteContext, require_active_operator
from ..runtime.values import uuid7
from ..services.import_deferred import deferred_cells
from ..services.import_interpret import embryo_validation_errors, interpret
from ..services.import_sources import ParsedSheet, SourceIssue, record_json


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    return value.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z") if value else None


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


def _job_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "inputKind": row["input_kind"],
        "status": row["status"],
        "createdByUserId": str(row["created_by_user_id"]),
        "createdAt": _iso(row["created_at"]),
        "updatedAt": _iso(row["updated_at"]),
        "confirmedAt": _iso(row.get("confirmed_at")),
        "revertedAt": _iso(row.get("reverted_at")),
        "revision": int(row["revision"]),
        "parserVersion": row["parser_version"],
        "selection": json.loads(row["selection_json"]),
    }


class ImportRepository:
    BACKFILL_FIELDS = {"clone_fish": {"remarks"}, "specimen": {"notes"}}

    def __init__(self, store: Any) -> None:
        self.store = store
        self.engine = getattr(store, "engine", None)
        self.lock = getattr(store, "lock", None)
        if self.engine is None:
            store.import_jobs = getattr(store, "import_jobs", {})
            store.import_files = getattr(store, "import_files", {})
            store.import_records = getattr(store, "import_records", {})
            store.import_issues = getattr(store, "import_issues", {})
            store.import_unmapped_fields = getattr(store, "import_unmapped_fields", {})

    def create(
        self,
        actor_id: str,
        input_kind: str,
        selection: dict[str, Any],
        files: list[dict[str, Any]],
        parsed: list[tuple[int, ParsedSheet]],
    ) -> dict[str, Any]:
        now = _now()
        job_id = uuid7()
        job = {
            "id": job_id,
            "input_kind": input_kind,
            "status": "draft",
            "created_by_user_id": actor_id,
            "confirmed_by_user_id": None,
            "reverted_by_user_id": None,
            "created_at": now,
            "updated_at": now,
            "confirmed_at": None,
            "reverted_at": None,
            "revision": 1,
            "parser_version": "1",
            "selection_json": json.dumps(selection, ensure_ascii=False, separators=(",", ":")),
            "note": None,
        }
        file_rows: list[dict[str, Any]] = []
        for item in files:
            content = item["content"]
            file_rows.append(
                {
                    "id": uuid7(),
                    "job_id": job_id,
                    "file_name": item["name"],
                    "sheet_name": item.get("sheet_name"),
                    "encoding": item.get("encoding"),
                    "media_type": item["media_type"],
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "size_bytes": len(content),
                    "content": content,
                    "created_at": now,
                }
            )
        record_rows: list[dict[str, Any]] = []
        issue_rows: list[dict[str, Any]] = []
        deferred_rows: list[dict[str, Any]] = []
        for file_index, sheet in parsed:
            file_id = file_rows[file_index]["id"]
            records_for_sheet: dict[str, str] = {}
            records_by_row: dict[int, str] = {}
            for record in sheet.records:
                source_json, working_json = record_json(record)
                record_id = uuid7()
                record_rows.append(
                    {
                        "id": record_id,
                        "job_id": job_id,
                        "source_file_id": file_id,
                        "sheet_name": sheet.name,
                        "source_locator": record.source_locator,
                        "row_no": record.row_no,
                        "record_kind": record.record_kind,
                        "natural_key": record.natural_key,
                        "source_json": source_json,
                        "working_json": working_json,
                        "target_table": None,
                        "target_id": None,
                        "status": "pending",
                        "created_at": now,
                        "updated_at": now,
                    }
                )
                records_for_sheet[record.source_locator] = record_id
                records_by_row[record.row_no] = record_id
                for source_column, source_value in deferred_cells(record.record_kind, record.source):
                    deferred_rows.append(
                        {
                            "id": uuid7(),
                            "job_id": job_id,
                            "record_id": record_id,
                            "source_column": source_column,
                            "source_value": json.dumps(source_value, ensure_ascii=False),
                            "status": "pending",
                            "created_at": now,
                        }
                    )
            for issue in sheet.issues:
                issue_rows.append(
                    self._issue_row(
                        job_id,
                        file_id,
                        records_for_sheet.get(issue.source_locator or "") or records_by_row.get(issue.row_no or -1),
                        issue,
                        now,
                    )
                )
        if self.engine is None:
            with self.lock:
                self.store.import_jobs[job_id] = job
                for row in file_rows:
                    self.store.import_files[row["id"]] = row
                for row in record_rows:
                    self.store.import_records[row["id"]] = row
                for row in issue_rows:
                    self.store.import_issues[row["id"]] = row
                for row in deferred_rows:
                    self.store.import_unmapped_fields[row["id"]] = row
        else:
            with self.engine.begin() as connection:
                self._insert_many(connection, "import_job", [job])
                self._insert_many(connection, "import_source_file", file_rows)
                self._insert_many(connection, "import_record", record_rows)
                self._insert_many(connection, "import_issue", issue_rows)
                self._insert_many(connection, "import_unmapped_field", deferred_rows)
        return {
            "job": _job_payload(job),
            "files": [self._file_payload(row) for row in file_rows],
            "recordCount": len(record_rows),
            "issueCount": len(issue_rows),
            "deferredFieldCount": len(deferred_rows),
            "sheets": [
                {
                    "name": sheet.name,
                    "kind": sheet.kind,
                    "recordCount": sheet.row_count,
                    "issueCount": len(sheet.issues),
                }
                for _, sheet in parsed
            ],
        }

    @staticmethod
    def _insert_many(connection: Any, table: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        columns = tuple(rows[0])
        statement = text(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(':' + column for column in columns)})"
        )
        connection.execute(statement, rows)

    @staticmethod
    def _issue_row(
        job_id: str, file_id: str, record_id: str | None, issue: SourceIssue, now: datetime
    ) -> dict[str, Any]:
        return {
            "id": uuid7(),
            "job_id": job_id,
            "record_id": record_id,
            "source_file_id": file_id,
            "sheet_name": issue.sheet_name,
            "source_locator": issue.source_locator,
            "row_no": issue.row_no,
            "severity": issue.severity,
            "code": issue.code,
            "source_column": issue.source_column,
            "message": issue.message,
            "source_value": issue.source_value,
            "status": "open",
            "resolution_value": None,
            "resolution_reason": None,
            "resolved_by_user_id": None,
            "created_at": now,
            "updated_at": now,
        }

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

    def _job(self, job_id: str) -> dict[str, Any]:
        if self.engine is None:
            with self.lock:
                row = self.store.import_jobs.get(job_id)
                if row is None:
                    raise APIError(404, "not_found", "Import job was not found")
                return dict(row)
        with self.engine.connect() as connection:
            row = connection.execute(text("SELECT * FROM import_job WHERE id = :id"), {"id": job_id}).mappings().first()
        if row is None:
            raise APIError(404, "not_found", "Import job was not found")
        return dict(row)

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
                if table in self.BACKFILL_FIELDS and target_id and row["job_status"] == "committed":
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
                        "targetFields": sorted(self.BACKFILL_FIELDS.get(table, set())) if version else [],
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

    def apply_deferred_field(self, field_id: str, actor: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        if self.engine is None:
            raise APIError(503, "database_required", "Backfill requires the configured database")
        field = body.get("targetField")
        value = body.get("value")
        reason = body.get("reason")
        version = body.get("rowVersion")
        if not isinstance(value, str) or not value.strip() or len(value) > 2000:
            raise APIError(400, "invalid_value", "Enter a value of at most 2000 characters")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise APIError(400, "invalid_reason", "Explain this field mapping")
        if not isinstance(version, int) or isinstance(version, bool):
            raise APIError(400, "invalid_version", "Provide the current target row version")
        now = _now()
        with self.engine.begin() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT f.*, r.target_table AS record_target_table, r.target_id AS record_target_id, "
                        "j.status AS job_status FROM import_unmapped_field f "
                        "JOIN import_record r ON r.id = f.record_id "
                        "JOIN import_job j ON j.id = f.job_id WHERE f.id = :id FOR UPDATE"
                    ),
                    {"id": field_id},
                )
                .mappings()
                .first()
            )
            if row is None:
                raise APIError(404, "not_found", "Deferred field was not found")
            table = row["record_target_table"]
            target_id = row["record_target_id"]
            if row["status"] != "pending" or row["job_status"] != "committed" or not target_id:
                raise APIError(409, "not_ready", "Only an unapplied field from a committed import can be backfilled")
            if field not in self.BACKFILL_FIELDS.get(table, set()):
                raise APIError(400, "unsupported_field", "This target field is not supported for backfill")
            target = (
                connection.execute(
                    text(f"SELECT {field}, row_version FROM {table} WHERE id = :id AND deleted_at IS NULL FOR UPDATE"),
                    {"id": target_id},
                )
                .mappings()
                .first()
            )
            if target is None or int(target["row_version"]) != version:
                raise APIError(409, "target_changed", "Target changed; reload the deferred-field list")
            if target[field] not in {None, ""}:
                raise APIError(409, "target_has_value", "Target field already has a value")
            connection.execute(
                text(
                    f"UPDATE {table} SET {field} = :value, updated_at = :now, "
                    "row_version = row_version + 1 WHERE id = :id"
                ),
                {"value": value.strip(), "now": now, "id": target_id},
            )
            connection.execute(
                text(
                    "UPDATE import_unmapped_field SET status = 'applied', target_table = :table, "
                    "target_id = :target, target_field = :field, applied_by_user_id = :actor, "
                    "applied_at = :now WHERE id = :id"
                ),
                {"table": table, "target": target_id, "field": field, "actor": actor["id"], "now": now, "id": field_id},
            )
            insert_audit(
                connection,
                audit_entry(
                    actor,
                    "UPDATE",
                    table,
                    str(target_id),
                    {field: target[field]},
                    {field: value.strip(), "reason": reason.strip(), "sourceFieldId": field_id},
                    occurred_at=now,
                ),
            )
            return {
                "id": field_id,
                "status": "applied",
                "targetTable": table,
                "targetId": str(target_id),
                "targetField": field,
                "rowVersion": version + 1,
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

    def confirm_template(
        self,
        job_id: str,
        revision: int,
        ctx: WriteContext,
        fingerprint: tuple[str, str],
        *,
        validate_only: bool = False,
    ) -> dict:
        from ..services.import_template_apply import apply_template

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
                from ..services.import_v5 import apply_v5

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
                    historical_lot = self._historical_lot(connection, job_id, experiment_id, now, lot["lotNo"])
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
                from .import_revert import created_ids

                audit = {
                    "templateVersion": 5 if extra else 1,
                    "recordCount": len(targets),
                    # Recorded even when revert is impossible (pre-existing rows changed) so the result stays complete.
                    "createdIds": created_ids(before, working),
                    "rollbackManifest": self._template_manifest(connection, before, working, job_id),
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
                from .import_revert import created_ids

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
                from .memory import StoredResponse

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

    @staticmethod
    def _lock_job(connection: Any, job_id: str) -> Any:
        job = (
            connection.execute(text("SELECT * FROM import_job WHERE id = :id FOR UPDATE"), {"id": job_id})
            .mappings()
            .first()
        )
        if job is None:
            raise APIError(404, "not_found", "Import job was not found")
        return job

    @staticmethod
    def _finalize_job(
        connection: Any, actor: dict[str, Any], job_id: str, now: datetime, audit: dict[str, Any]
    ) -> None:
        connection.execute(
            text(
                "UPDATE import_job SET status = 'committed', confirmed_by_user_id = :actor, "
                "confirmed_at = :now, updated_at = :now, revision = revision + 1 WHERE id = :id"
            ),
            {"actor": actor["id"], "now": now, "id": job_id},
        )
        insert_audit(
            connection,
            audit_entry(
                actor,
                "UPDATE",
                "import_job",
                job_id,
                {"status": "draft"},
                {"status": "committed", **audit},
                occurred_at=now,
            ),
        )

    def _commit_job(
        self,
        job_id: str,
        revision: int,
        actor: dict[str, Any],
        now: datetime,
        *,
        collect: Callable[[Any], Any],
        apply: Callable[[Any, Any], tuple[dict[str, tuple[str, str]], dict[str, Any], dict[str, Any]]],
        connection: Any = None,
        finalize: bool = True,
        replay: Callable[[Any], dict | None] | None = None,
        issues_message: str = "Resolve blocking and overridable issues first",
    ) -> dict[str, Any]:
        """Shared transaction skeleton of every canonical import commit.

        Order: lock job, optional idempotent replay, draft/revision check, `collect` (variant lock, record
        selection and checks), open-issue check, `apply` (variant writes; returns record targets, audit
        fields and response fields), mark records imported, and, when `finalize`, commit the job and audit it.
        """
        with self.engine.begin() if connection is None else nullcontext(connection) as connection:
            job = self._lock_job(connection, job_id)
            if replay is not None and (previous := replay(connection)) is not None:
                return previous
            self._check_draft(job, revision)
            collected = collect(connection)
            unresolved = connection.execute(
                text(
                    "SELECT COUNT(*) FROM import_issue WHERE job_id = :id AND status = 'open' "
                    "AND severity IN ('blocking', 'overridable')"
                ),
                {"id": job_id},
            ).scalar_one()
            if unresolved:
                raise APIError(409, "issues_open", issues_message)
            targets, audit, result = apply(connection, collected)
            for record_id, (table, target) in targets.items():
                self._mark_imported(connection, record_id, table, target, now)
            if finalize:
                self._finalize_job(connection, actor, job_id, now, audit)
            return {"jobId": job_id, "status": "committed", "revision": revision + 1, **result}

    @staticmethod
    def _mark_imported(connection: Any, record_id: str, table: str, target_id: str, now: datetime) -> None:
        connection.execute(
            text(
                "UPDATE import_record SET target_table = :table, target_id = :target, status = 'imported', "
                "updated_at = :now WHERE id = :id"
            ),
            {"table": table, "target": target_id, "now": now, "id": record_id},
        )

    @staticmethod
    def _check_record_kinds(connection: Any, job_id: str, allowed: set[str]) -> None:
        kinds = {
            row[0]
            for row in connection.execute(
                text("SELECT DISTINCT record_kind FROM import_record WHERE job_id = :job"), {"job": job_id}
            )
        }
        if not kinds <= allowed:
            raise APIError(409, "mixed_job", "This job contains other sheets; use whole-job confirmation")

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
                "lot_no_source, donor_source, injection_source, activation_local_time, created_at) "
                "VALUES (:id, :job, :experiment, :key, :lot, :donor, :injection, :clock, :now)"
            ),
            {
                "id": lot_id,
                "job": job_id,
                "experiment": experiment_id,
                "key": key,
                "lot": lot,
                "donor": str(donor) if donor is not None else None,
                "injection": str(injection) if injection is not None else None,
                "clock": activation_clock,
                "now": now,
            },
        )
        return lot_id

    @staticmethod
    def _revert_historical_structure(connection: Any, job_id: str, now: datetime) -> None:
        lots = [
            str(row[0])
            for row in connection.execute(
                text("SELECT id FROM historical_lot WHERE import_job_id = :job AND deleted_at IS NULL FOR UPDATE"),
                {"job": job_id},
            )
        ]
        for lot_id in lots:
            if (
                connection.execute(
                    text(
                        "SELECT id FROM historical_embryo WHERE historical_lot_id = :id "
                        "AND import_job_id <> :job AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": lot_id, "job": job_id},
                ).first()
                or connection.execute(
                    text(
                        "SELECT id FROM historical_stage_count WHERE historical_lot_id = :id "
                        "AND import_job_id <> :job AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": lot_id, "job": job_id},
                ).first()
            ):
                raise APIError(409, "revert_dependency", f"Historical lot {lot_id} is used by another import")
        experiments = [
            str(row[0])
            for row in connection.execute(
                text(
                    "SELECT id FROM historical_experiment WHERE import_job_id = :job AND deleted_at IS NULL FOR UPDATE"
                ),
                {"job": job_id},
            )
        ]
        for experiment_id in experiments:
            if (
                connection.execute(
                    text(
                        "SELECT id FROM historical_lot WHERE historical_experiment_id = :id "
                        "AND import_job_id <> :job AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": experiment_id, "job": job_id},
                ).first()
                or connection.execute(
                    text(
                        "SELECT id FROM historical_embryo WHERE historical_experiment_id = :id "
                        "AND import_job_id <> :job AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": experiment_id, "job": job_id},
                ).first()
                or connection.execute(
                    text(
                        "SELECT id FROM historical_stage_count WHERE historical_experiment_id = :id "
                        "AND import_job_id <> :job AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": experiment_id, "job": job_id},
                ).first()
            ):
                raise APIError(
                    409, "revert_dependency", f"Historical experiment {experiment_id} is used by another import"
                )
        connection.execute(
            text("UPDATE historical_lot SET deleted_at = :now WHERE import_job_id = :job AND deleted_at IS NULL"),
            {"now": now, "job": job_id},
        )
        connection.execute(
            text(
                "UPDATE historical_experiment SET deleted_at = :now WHERE import_job_id = :job AND deleted_at IS NULL"
            ),
            {"now": now, "job": job_id},
        )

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

    def review_fish_status(
        self, job_id: str, fish_id: str, actor: dict[str, Any], body: dict[str, Any]
    ) -> dict[str, Any]:
        if self.engine is None:
            raise APIError(503, "database_required", "Fish status review requires the configured database")
        status = body.get("status")
        life_state = body.get("lifeState")
        disposition = body.get("disposition")
        exit_date = body.get("exitDate")
        reason = body.get("reason")
        version = body.get("rowVersion")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise APIError(400, "invalid_reason", "Explain the fish status decision")
        if not isinstance(version, int) or isinstance(version, bool):
            raise APIError(400, "invalid_version", "Provide the fish row version")
        if status not in {"ALIVE", "DEAD", "FROZEN", "DISCARDED", "UNKNOWN"}:
            raise APIError(400, "invalid_status", "Choose a supported fish status")
        if life_state not in {"ALIVE", "DEAD", "UNKNOWN"} or disposition not in {
            "NONE",
            "FROZEN",
            "DISCARDED",
            "LOST",
            "UNKNOWN",
        }:
            raise APIError(400, "invalid_status", "Choose a life state and disposition")
        if exit_date is not None:
            try:
                from datetime import date

                exit_date = date.fromisoformat(exit_date).isoformat()
            except (TypeError, ValueError) as error:
                raise APIError(400, "invalid_date", "Exit date must be YYYY-MM-DD") from error
        if status == "ALIVE" and (life_state != "ALIVE" or disposition != "NONE" or exit_date):
            raise APIError(400, "invalid_status", "An alive fish cannot have an exit date or disposition")
        if status == "DEAD" and (life_state != "DEAD" or disposition != "NONE" or not exit_date):
            raise APIError(400, "invalid_status", "A dead fish needs a known death date")
        if status in {"FROZEN", "DISCARDED"} and (disposition != status or not exit_date):
            raise APIError(400, "invalid_status", "A frozen or discarded fish needs a matching disposition and date")
        if status == "UNKNOWN" and exit_date:
            raise APIError(400, "invalid_status", "Unknown current status cannot have a confirmed exit date")
        now = _now()
        with self.engine.begin() as connection:
            row = (
                connection.execute(
                    text(
                        "SELECT id, status, life_state, disposition, exit_date, row_version "
                        "FROM clone_fish WHERE id = :fish AND import_job_id = :job AND deleted_at IS NULL FOR UPDATE"
                    ),
                    {"fish": fish_id, "job": job_id},
                )
                .mappings()
                .first()
            )
            if row is None:
                raise APIError(404, "not_found", "Imported fish was not found")
            if int(row["row_version"]) != version:
                raise APIError(409, "fish_changed", "Fish changed; reload before reviewing status")
            before = {
                "status": row["status"],
                "lifeState": row["life_state"],
                "disposition": row["disposition"],
                "exitDate": row["exit_date"].isoformat() if row["exit_date"] else None,
            }
            after = {
                "status": status,
                "lifeState": life_state,
                "disposition": disposition,
                "exitDate": exit_date,
                "reason": reason.strip(),
            }
            connection.execute(
                text(
                    "UPDATE clone_fish SET status = :status, life_state = :life, disposition = :disposition, "
                    "exit_date = :exit_date, exit_reason = :exit_reason, updated_at = :now, "
                    "row_version = row_version + 1 WHERE id = :fish"
                ),
                {
                    "status": status,
                    "life": life_state,
                    "disposition": disposition,
                    "exit_date": exit_date,
                    "exit_reason": status if status in {"DEAD", "FROZEN", "DISCARDED"} else None,
                    "now": now,
                    "fish": fish_id,
                },
            )
            insert_audit(
                connection, audit_entry(actor, "UPDATE", "clone_fish", fish_id, before, after, occurred_at=now)
            )
            return {"id": fish_id, **after, "rowVersion": version + 1}

    @staticmethod
    def _template_manifest(connection, before, working, job_id):
        from .import_revert import manifest

        return manifest(connection, before, working, job_id)

    @staticmethod
    def _rollback_manifest(connection, job_id: str, key: str = "rollbackManifest") -> dict[str, Any] | None:
        audits = connection.execute(
            text("SELECT new_values FROM audit_log WHERE table_name = 'import_job' AND record_id = :id"),
            {"id": job_id},
        ).scalars()
        for raw in audits:
            values = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(values, dict) and values.get(key):
                return values[key]
        return None

    def revert_fish_specimens(self, job_id: str, revision: int, actor: dict[str, Any], reason: str) -> dict[str, Any]:
        if self.engine is None:
            raise APIError(503, "database_required", "Import revert requires the configured database")
        if not reason.strip() or len(reason) > 2000:
            raise APIError(400, "invalid_reason", "Explain why the import is being reverted")
        now = _now()
        with self.engine.begin() as connection:
            job = (
                connection.execute(text("SELECT * FROM import_job WHERE id = :id FOR UPDATE"), {"id": job_id})
                .mappings()
                .first()
            )
            if job is None:
                raise APIError(404, "not_found", "Import job was not found")
            if job["status"] != "committed" or int(job["revision"]) != revision:
                raise APIError(409, "import_changed", "Only an unchanged committed job can be reverted")
            rollback = self._rollback_manifest(connection, job_id)
            if rollback:
                from .import_revert import revert

                revert(connection, rollback, job_id, now)
                connection.execute(
                    text(
                        "UPDATE import_job SET status = 'reverted', reverted_by_user_id = :actor, "
                        "reverted_at = :now, updated_at = :now, revision = revision + 1 WHERE id = :job"
                    ),
                    {"actor": actor["id"], "now": now, "job": job_id},
                )
                insert_audit(
                    connection,
                    audit_entry(
                        actor,
                        "UPDATE",
                        "import_job",
                        job_id,
                        {"status": "committed"},
                        {"status": "reverted", "reason": reason.strip()},
                        occurred_at=now,
                    ),
                )
                return {"jobId": job_id, "status": "reverted", "revision": revision + 1}
            if self._rollback_manifest(connection, job_id, "createdIds"):
                # A template commit without a manifest changed existing rows, which the target-based revert cannot undo.
                raise APIError(409, "revert_unsupported", "This import changed existing records and cannot be reverted")
            targets = [
                dict(row)
                for row in connection.execute(
                    text(
                        "SELECT target_table, target_id FROM import_record WHERE job_id = :job AND status = 'imported'"
                    ),
                    {"job": job_id},
                ).mappings()
            ]
            if targets and all(row["target_table"] == "historical_stage_count" for row in targets):
                count = connection.execute(
                    text(
                        "SELECT COUNT(*) FROM historical_stage_count WHERE import_job_id = :job AND deleted_at IS NULL"
                    ),
                    {"job": job_id},
                ).scalar_one()
                connection.execute(
                    text(
                        "UPDATE historical_stage_count SET deleted_at = :now "
                        "WHERE import_job_id = :job AND deleted_at IS NULL"
                    ),
                    {"job": job_id, "now": now},
                )
                self._revert_historical_structure(connection, job_id, now)
                connection.execute(
                    text(
                        "UPDATE import_job SET status = 'reverted', reverted_by_user_id = :actor, "
                        "reverted_at = :now, updated_at = :now, revision = revision + 1 WHERE id = :job"
                    ),
                    {"actor": actor["id"], "now": now, "job": job_id},
                )
                insert_audit(
                    connection,
                    audit_entry(
                        actor,
                        "UPDATE",
                        "import_job",
                        job_id,
                        {"status": "committed"},
                        {"status": "reverted", "reason": reason.strip(), "historicalCountRows": count},
                        occurred_at=now,
                    ),
                )
                return {"jobId": job_id, "status": "reverted", "revision": revision + 1, "historicalCountRows": count}
            if targets and all(row["target_table"] == "historical_embryo" for row in targets):
                embryo_ids = [str(row["target_id"]) for row in targets]
                for embryo_id in embryo_ids:
                    if (
                        connection.execute(
                            text("SELECT id FROM historical_embryo WHERE id = :id AND deleted_at IS NULL FOR UPDATE"),
                            {"id": embryo_id},
                        ).first()
                        is None
                    ):
                        raise APIError(409, "revert_dependency", f"Embryo {embryo_id} changed after import")
                    if connection.execute(
                        text(
                            "SELECT id FROM historical_observation WHERE historical_embryo_id = :id "
                            "AND import_job_id <> :job AND deleted_at IS NULL LIMIT 1"
                        ),
                        {"id": embryo_id, "job": job_id},
                    ).first():
                        raise APIError(409, "revert_dependency", f"Embryo {embryo_id} is used by another import")
                connection.execute(
                    text(
                        "UPDATE historical_observation SET deleted_at = :now "
                        "WHERE import_job_id = :job AND deleted_at IS NULL"
                    ),
                    {"job": job_id, "now": now},
                )
                connection.execute(
                    text(
                        "UPDATE historical_stage_count SET deleted_at = :now "
                        "WHERE import_job_id = :job AND deleted_at IS NULL"
                    ),
                    {"job": job_id, "now": now},
                )
                connection.execute(
                    text(
                        "UPDATE historical_embryo SET deleted_at = :now "
                        "WHERE import_job_id = :job AND deleted_at IS NULL"
                    ),
                    {"job": job_id, "now": now},
                )
                self._revert_historical_structure(connection, job_id, now)
                connection.execute(
                    text(
                        "UPDATE import_job SET status = 'reverted', reverted_by_user_id = :actor, "
                        "reverted_at = :now, updated_at = :now, revision = revision + 1 WHERE id = :job"
                    ),
                    {"actor": actor["id"], "now": now, "job": job_id},
                )
                insert_audit(
                    connection,
                    audit_entry(
                        actor,
                        "UPDATE",
                        "import_job",
                        job_id,
                        {"status": "committed"},
                        {"status": "reverted", "reason": reason.strip(), "historicalEmbryoCount": len(embryo_ids)},
                        occurred_at=now,
                    ),
                )
                return {
                    "jobId": job_id,
                    "status": "reverted",
                    "revision": revision + 1,
                    "historicalEmbryoCount": len(embryo_ids),
                }
            fish_ids = [str(row["target_id"]) for row in targets if row["target_table"] == "clone_fish"]
            specimen_ids = [str(row["target_id"]) for row in targets if row["target_table"] == "specimen"]
            embryo_ids = [str(row["target_id"]) for row in targets if row["target_table"] == "historical_embryo"]
            count_record_ids = [
                str(row["target_id"]) for row in targets if row["target_table"] == "historical_stage_count"
            ]
            if len(fish_ids) + len(specimen_ids) + len(embryo_ids) + len(count_record_ids) != len(targets):
                raise APIError(409, "revert_unsupported", "This import contains other canonical record types")
            for embryo_id in embryo_ids:
                if (
                    connection.execute(
                        text("SELECT id FROM historical_embryo WHERE id = :id AND deleted_at IS NULL FOR UPDATE"),
                        {"id": embryo_id},
                    ).first()
                    is None
                ):
                    raise APIError(409, "revert_dependency", f"Embryo {embryo_id} changed after import")
                if connection.execute(
                    text(
                        "SELECT id FROM historical_observation WHERE historical_embryo_id = :id "
                        "AND import_job_id <> :job AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": embryo_id, "job": job_id},
                ).first():
                    raise APIError(409, "revert_dependency", f"Embryo {embryo_id} is used by another import")
            fish_id_set = set(fish_ids)
            for fish_id in fish_ids:
                version = connection.execute(
                    text("SELECT row_version FROM clone_fish WHERE id = :id AND deleted_at IS NULL FOR UPDATE"),
                    {"id": fish_id},
                ).scalar_one_or_none()
                if version is None or int(version) != 1:
                    raise APIError(409, "revert_dependency", f"Fish {fish_id} changed after import")
                if connection.execute(
                    text("SELECT id FROM fish_observation WHERE clone_fish_id = :id AND deleted_at IS NULL LIMIT 1"),
                    {"id": fish_id},
                ).first():
                    raise APIError(409, "revert_dependency", f"Fish {fish_id} has newer observations")
                if connection.execute(
                    text(
                        "SELECT id FROM historical_observation WHERE clone_fish_id = :id "
                        "AND import_job_id <> :job AND deleted_at IS NULL LIMIT 1"
                    ),
                    {"id": fish_id, "job": job_id},
                ).first():
                    raise APIError(409, "revert_dependency", f"Fish {fish_id} is used by another import")
                if connection.execute(
                    text(
                        "SELECT specimen_id FROM specimen_fish_link WHERE clone_fish_id = :id "
                        "AND (import_job_id IS NULL OR import_job_id <> :job) LIMIT 1"
                    ),
                    {"id": fish_id, "job": job_id},
                ).first():
                    raise APIError(409, "revert_dependency", f"Fish {fish_id} has a newer specimen link")
                if connection.execute(
                    text(
                        "SELECT id FROM audit_log WHERE table_name = 'clone_fish' AND record_id = :id "
                        "AND action IN ('UPDATE', 'DELETE') AND occurred_at > :confirmed LIMIT 1"
                    ),
                    {"id": fish_id, "confirmed": job["confirmed_at"]},
                ).first():
                    raise APIError(409, "revert_dependency", f"Fish {fish_id} changed after import")
            for specimen_id in specimen_ids:
                version = connection.execute(
                    text("SELECT row_version FROM specimen WHERE id = :id AND deleted_at IS NULL FOR UPDATE"),
                    {"id": specimen_id},
                ).scalar_one_or_none()
                if version is None or int(version) != 1:
                    raise APIError(409, "revert_dependency", f"Specimen {specimen_id} changed after import")
                external = (
                    connection.execute(
                        text("SELECT clone_fish_id FROM specimen_fish_link WHERE specimen_id = :id"),
                        {"id": specimen_id},
                    )
                    .mappings()
                    .all()
                )
                if any(str(row["clone_fish_id"]) not in fish_id_set for row in external):
                    raise APIError(409, "revert_dependency", f"Specimen {specimen_id} is linked to another fish")
                if connection.execute(
                    text(
                        "SELECT id FROM audit_log WHERE table_name = 'specimen' AND record_id = :id "
                        "AND action IN ('UPDATE', 'DELETE') AND occurred_at > :confirmed LIMIT 1"
                    ),
                    {"id": specimen_id, "confirmed": job["confirmed_at"]},
                ).first():
                    raise APIError(409, "revert_dependency", f"Specimen {specimen_id} changed after import")
            for fish_id in fish_ids:
                connection.execute(text("DELETE FROM specimen_fish_link WHERE clone_fish_id = :id"), {"id": fish_id})
            connection.execute(
                text(
                    "UPDATE historical_observation SET deleted_at = :now "
                    "WHERE import_job_id = :job AND deleted_at IS NULL"
                ),
                {"now": now, "job": job_id},
            )
            connection.execute(
                text(
                    "UPDATE historical_stage_count SET deleted_at = :now "
                    "WHERE import_job_id = :job AND deleted_at IS NULL"
                ),
                {"now": now, "job": job_id},
            )
            connection.execute(
                text(
                    "UPDATE historical_embryo SET deleted_at = :now WHERE import_job_id = :job AND deleted_at IS NULL"
                ),
                {"now": now, "job": job_id},
            )
            self._revert_historical_structure(connection, job_id, now)
            connection.execute(
                text(
                    "UPDATE clone_fish SET deleted_at = :now, updated_at = :now, row_version = row_version + 1 "
                    "WHERE import_job_id = :job AND deleted_at IS NULL"
                ),
                {"now": now, "job": job_id},
            )
            for specimen_id in specimen_ids:
                connection.execute(
                    text("UPDATE specimen SET deleted_at = :now, updated_at = :now WHERE id = :id"),
                    {"now": now, "id": specimen_id},
                )
            connection.execute(
                text(
                    "UPDATE import_job SET status = 'reverted', reverted_by_user_id = :actor, "
                    "reverted_at = :now, updated_at = :now, revision = revision + 1 WHERE id = :job"
                ),
                {"actor": actor["id"], "now": now, "job": job_id},
            )
            insert_audit(
                connection,
                audit_entry(
                    actor,
                    "UPDATE",
                    "import_job",
                    job_id,
                    {"status": "committed"},
                    {
                        "status": "reverted",
                        "reason": reason.strip(),
                        "fishCount": len(fish_ids),
                        "specimenCount": len(specimen_ids),
                        "historicalEmbryoCount": len(embryo_ids),
                        "historicalCountRecords": len(count_record_ids),
                    },
                    occurred_at=now,
                ),
            )
            return {
                "jobId": job_id,
                "status": "reverted",
                "revision": revision + 1,
                "fishCount": len(fish_ids),
                "specimenCount": len(specimen_ids),
                "historicalEmbryoCount": len(embryo_ids),
                "historicalCountRecords": len(count_record_ids),
            }

    def revise_record(
        self, job_id: str, record_id: str, working: dict[str, Any], reason: str, revision: int, actor: dict[str, Any]
    ) -> dict[str, Any]:
        if not reason.strip() or len(reason) > 2000:
            raise APIError(400, "invalid_reason", "Explain why the source value is being changed")
        try:
            encoded = json.dumps(working, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as error:
            raise APIError(400, "invalid_edit", "Working values must be valid JSON") from error
        if len(encoded) > 1_000_000:
            raise APIError(413, "record_too_large", "Edited record is too large")
        now = _now()
        if self.engine is None:
            with self.lock:
                job = self.store.import_jobs.get(job_id)
                row = self.store.import_records.get(record_id)
                if job is None or row is None or row["job_id"] != job_id:
                    raise APIError(404, "not_found", "Import record was not found")
                self._check_draft(job, revision)
                before = {"working": json.loads(row["working_json"])}
                after = {"working": working, "reason": reason.strip()}
                row["working_json"] = encoded
                row["updated_at"] = now
                job["revision"] += 1
                job["updated_at"] = now
                self.store.state.audits.append(
                    audit_entry(actor, "UPDATE", "import_record", record_id, before, after, occurred_at=now)
                )
                return {"revision": job["revision"], "working": working}
        with self.engine.begin() as connection:
            job = (
                connection.execute(text("SELECT * FROM import_job WHERE id = :id FOR UPDATE"), {"id": job_id})
                .mappings()
                .first()
            )
            row = (
                connection.execute(
                    text("SELECT * FROM import_record WHERE id = :id AND job_id = :job"),
                    {"id": record_id, "job": job_id},
                )
                .mappings()
                .first()
            )
            if job is None or row is None:
                raise APIError(404, "not_found", "Import record was not found")
            self._check_draft(job, revision)
            insert_audit(
                connection,
                audit_entry(
                    actor,
                    "UPDATE",
                    "import_record",
                    record_id,
                    {"working": json.loads(row["working_json"])},
                    {"working": working, "reason": reason.strip()},
                    occurred_at=now,
                ),
            )
            connection.execute(
                text("UPDATE import_record SET working_json = :working, updated_at = :now WHERE id = :id"),
                {"working": encoded, "now": now, "id": record_id},
            )
            connection.execute(
                text("UPDATE import_job SET revision = revision + 1, updated_at = :now WHERE id = :id"),
                {"now": now, "id": job_id},
            )
            return {"revision": int(job["revision"]) + 1, "working": working}

    @staticmethod
    def _check_draft(job: Any, revision: int) -> None:
        if job["status"] != "draft":
            raise APIError(409, "import_not_draft", "This import can no longer be edited")
        if int(job["revision"]) != revision:
            raise APIError(409, "import_changed", "The import changed; reload before editing")

    @staticmethod
    def _issue_cells(record_kind: str, value: dict[str, Any]) -> dict[str, Any]:
        if record_kind == "embryo_candidate":
            return value.setdefault("result", {})
        if record_kind in {"legacy_lot", "scnt_aggregate", "control_aggregate"}:
            return value.setdefault("cells", {})
        return value

    @classmethod
    def _validate_issue_correction(cls, issue: Any, record: Any, working: dict[str, Any]) -> None:
        if not issue["record_id"] or not issue["source_column"]:
            raise APIError(409, "not_correctable", "This issue needs a corrected source upload")
        column = issue["source_column"]
        source = json.loads(record["source_json"])
        old = cls._issue_cells(record["record_kind"], source).get(column)
        new = cls._issue_cells(record["record_kind"], working).get(column)
        if old == new or new is None or str(new).strip() == "":
            raise APIError(409, "not_corrected", "Change the flagged source cell to a nonempty value first")
        code = issue["code"]
        valid = True
        if code in {"invalid_survival_flag", "nonbinary_embryo_stage"}:
            valid = str(new).strip() in {"0", "1", "0.0", "1.0"} and not isinstance(new, bool)
        elif code == "fish_dob_missing":
            valid = bool((interpret("fish", working) or {}).get("dob"))
        elif code == "unknown_fish_status":
            valid = str(new).strip().casefold() in {"alive", "dead", "frozen", "discarded"}
        elif code == "unknown_specimen_material":
            valid = (interpret("specimen", working) or {}).get("specimenType") != "UNKNOWN"
        elif code == "invalid_specimen_code":
            valid = bool(re.fullmatch(r"(?:CLA|CL|RT|DC)\d+", str(new).strip(), re.IGNORECASE))
        elif code == "embryo_incomplete":
            meaning = interpret("embryo_candidate", working) or {}
            valid = not any(source_column == column for source_column, _ in embryo_validation_errors(meaning))
        if not valid:
            raise APIError(409, "not_corrected", "The new value still fails this issue's validation")

    def decide_issue(
        self,
        job_id: str,
        issue_id: str,
        decision: str,
        reason: str,
        resolution_value: str | None,
        revision: int,
        actor: dict[str, Any],
    ) -> dict[str, Any]:
        if decision not in {"corrected", "bypassed", "dismissed"}:
            raise APIError(400, "invalid_decision", "Choose corrected, bypassed, or dismissed")
        if not reason.strip() or len(reason) > 2000:
            raise APIError(400, "invalid_reason", "Explain the issue decision")
        now = _now()

        def validate(issue: Any) -> None:
            if issue["status"] != "open":
                raise APIError(409, "issue_decided", "This issue has already been decided")
            if decision == "bypassed" and issue["severity"] != "overridable":
                raise APIError(400, "cannot_bypass", "Only overridable issues may be bypassed")
            if issue["severity"] == "blocking" and decision == "dismissed":
                raise APIError(400, "cannot_dismiss", "Blocking issues require a correction")

        if self.engine is None:
            with self.lock:
                job = self.store.import_jobs.get(job_id)
                issue = self.store.import_issues.get(issue_id)
                if job is None or issue is None or issue["job_id"] != job_id:
                    raise APIError(404, "not_found", "Import issue was not found")
                self._check_draft(job, revision)
                validate(issue)
                if decision == "corrected":
                    record = self.store.import_records.get(issue["record_id"])
                    if record is None:
                        raise APIError(409, "not_correctable", "This issue needs a corrected source upload")
                    self._validate_issue_correction(issue, record, json.loads(record["working_json"]))
                before = {"status": issue["status"]}
                issue.update(
                    status=decision,
                    resolution_value=resolution_value,
                    resolution_reason=reason.strip(),
                    resolved_by_user_id=actor["id"],
                    updated_at=now,
                )
                job["revision"] += 1
                job["updated_at"] = now
                self.store.state.audits.append(
                    audit_entry(
                        actor,
                        "UPDATE",
                        "import_issue",
                        issue_id,
                        before,
                        {"status": decision, "reason": reason.strip(), "resolutionValue": resolution_value},
                        occurred_at=now,
                    )
                )
                return {"revision": job["revision"], "status": decision}
        with self.engine.begin() as connection:
            job = (
                connection.execute(text("SELECT * FROM import_job WHERE id = :id FOR UPDATE"), {"id": job_id})
                .mappings()
                .first()
            )
            issue = (
                connection.execute(
                    text("SELECT * FROM import_issue WHERE id = :id AND job_id = :job"), {"id": issue_id, "job": job_id}
                )
                .mappings()
                .first()
            )
            if job is None or issue is None:
                raise APIError(404, "not_found", "Import issue was not found")
            self._check_draft(job, revision)
            validate(issue)
            if decision == "corrected":
                record = (
                    connection.execute(
                        text(
                            "SELECT record_kind, source_json, working_json FROM import_record "
                            "WHERE id = :id AND job_id = :job"
                        ),
                        {"id": issue["record_id"], "job": job_id},
                    )
                    .mappings()
                    .first()
                    if issue["record_id"]
                    else None
                )
                if record is None:
                    raise APIError(409, "not_correctable", "This issue needs a corrected source upload")
                self._validate_issue_correction(issue, record, json.loads(record["working_json"]))
            insert_audit(
                connection,
                audit_entry(
                    actor,
                    "UPDATE",
                    "import_issue",
                    issue_id,
                    {"status": issue["status"]},
                    {"status": decision, "reason": reason.strip(), "resolutionValue": resolution_value},
                    occurred_at=now,
                ),
            )
            connection.execute(
                text(
                    "UPDATE import_issue SET status = :status, resolution_value = :value, resolution_reason = :reason, "
                    "resolved_by_user_id = :actor, updated_at = :now WHERE id = :id"
                ),
                {
                    "status": decision,
                    "value": resolution_value,
                    "reason": reason.strip(),
                    "actor": actor["id"],
                    "now": now,
                    "id": issue_id,
                },
            )
            connection.execute(
                text("UPDATE import_job SET revision = revision + 1, updated_at = :now WHERE id = :id"),
                {"now": now, "id": job_id},
            )
            return {"revision": int(job["revision"]) + 1, "status": decision}

    def correct_issue_cell(
        self, job_id: str, issue_id: str, value: str, reason: str, revision: int, actor: dict[str, Any]
    ) -> dict[str, Any]:
        if not value.strip() or len(value) > 20_000:
            raise APIError(400, "invalid_value", "Enter a nonempty corrected cell value")
        if not reason.strip() or len(reason) > 2000:
            raise APIError(400, "invalid_reason", "Explain the cell correction")
        now = _now()
        if self.engine is None:
            with self.lock:
                job = self.store.import_jobs.get(job_id)
                issue = self.store.import_issues.get(issue_id)
                if job is None or issue is None or issue["job_id"] != job_id:
                    raise APIError(404, "not_found", "Import issue was not found")
                self._check_draft(job, revision)
                if issue["status"] != "open" or not issue["record_id"] or not issue["source_column"]:
                    raise APIError(409, "not_correctable", "This issue is closed or has no editable record")
                record = self.store.import_records.get(issue["record_id"])
                if record is None or record["job_id"] != job_id:
                    raise APIError(409, "not_correctable", "This issue has no editable record")
                working = json.loads(record["working_json"])
                self._issue_cells(record["record_kind"], working)[issue["source_column"]] = value.strip()
                self._validate_issue_correction(issue, record, working)
                encoded = json.dumps(working, ensure_ascii=False, separators=(",", ":"))
                if len(encoded) > 1_000_000:
                    raise APIError(413, "record_too_large", "Corrected record is too large")
                before = json.loads(record["working_json"])
                record.update(working_json=encoded, updated_at=now)
                issue.update(
                    status="corrected",
                    resolution_value=value.strip(),
                    resolution_reason=reason.strip(),
                    resolved_by_user_id=actor["id"],
                    updated_at=now,
                )
                job["revision"] += 1
                job["updated_at"] = now
                self.store.state.audits.append(
                    audit_entry(
                        actor,
                        "UPDATE",
                        "import_record",
                        record["id"],
                        {"working": before},
                        {"working": working, "reason": reason.strip()},
                        occurred_at=now,
                    )
                )
                self.store.state.audits.append(
                    audit_entry(
                        actor,
                        "UPDATE",
                        "import_issue",
                        issue_id,
                        {"status": "open"},
                        {"status": "corrected", "value": value.strip(), "reason": reason.strip()},
                        occurred_at=now,
                    )
                )
                return {"revision": job["revision"], "status": "corrected", "working": working}
        with self.engine.begin() as connection:
            job = (
                connection.execute(text("SELECT * FROM import_job WHERE id = :id FOR UPDATE"), {"id": job_id})
                .mappings()
                .first()
            )
            issue = (
                connection.execute(
                    text("SELECT * FROM import_issue WHERE id = :id AND job_id = :job FOR UPDATE"),
                    {"id": issue_id, "job": job_id},
                )
                .mappings()
                .first()
            )
            if job is None or issue is None:
                raise APIError(404, "not_found", "Import issue was not found")
            self._check_draft(job, revision)
            if issue["status"] != "open" or not issue["record_id"] or not issue["source_column"]:
                raise APIError(409, "not_correctable", "This issue is closed or has no editable record")
            record = (
                connection.execute(
                    text("SELECT * FROM import_record WHERE id = :id AND job_id = :job FOR UPDATE"),
                    {"id": issue["record_id"], "job": job_id},
                )
                .mappings()
                .first()
            )
            if record is None:
                raise APIError(409, "not_correctable", "This issue has no editable record")
            working = json.loads(record["working_json"])
            self._issue_cells(record["record_kind"], working)[issue["source_column"]] = value.strip()
            self._validate_issue_correction(issue, record, working)
            encoded = json.dumps(working, ensure_ascii=False, separators=(",", ":"))
            if len(encoded) > 1_000_000:
                raise APIError(413, "record_too_large", "Corrected record is too large")
            insert_audit(
                connection,
                audit_entry(
                    actor,
                    "UPDATE",
                    "import_record",
                    str(record["id"]),
                    {"working": json.loads(record["working_json"])},
                    {"working": working, "reason": reason.strip()},
                    occurred_at=now,
                ),
            )
            insert_audit(
                connection,
                audit_entry(
                    actor,
                    "UPDATE",
                    "import_issue",
                    issue_id,
                    {"status": "open"},
                    {"status": "corrected", "value": value.strip(), "reason": reason.strip()},
                    occurred_at=now,
                ),
            )
            connection.execute(
                text("UPDATE import_record SET working_json = :working, updated_at = :now WHERE id = :id"),
                {"working": encoded, "now": now, "id": record["id"]},
            )
            connection.execute(
                text(
                    "UPDATE import_issue SET status = 'corrected', resolution_value = :value, "
                    "resolution_reason = :reason, resolved_by_user_id = :actor, updated_at = :now WHERE id = :id"
                ),
                {"value": value.strip(), "reason": reason.strip(), "actor": actor["id"], "now": now, "id": issue_id},
            )
            connection.execute(
                text("UPDATE import_job SET revision = revision + 1, updated_at = :now WHERE id = :id"),
                {"now": now, "id": job_id},
            )
            return {"revision": int(job["revision"]) + 1, "status": "corrected", "working": working}

    def bypass_issues(
        self, job_id: str, issue_ids: list[str], reason: str, revision: int, actor: dict[str, Any]
    ) -> dict[str, Any]:
        if not issue_ids or len(issue_ids) > 100 or len(issue_ids) != len(set(issue_ids)):
            raise APIError(400, "invalid_issues", "Choose 1 to 100 distinct issues")
        if not reason.strip() or len(reason) > 2000:
            raise APIError(400, "invalid_reason", "Explain the bulk bypass decision")
        now = _now()
        if self.engine is None:
            with self.lock:
                job = self.store.import_jobs.get(job_id)
                if job is None:
                    raise APIError(404, "not_found", "Import job was not found")
                self._check_draft(job, revision)
                issues = [self.store.import_issues.get(issue_id) for issue_id in issue_ids]
                if any(
                    issue is None
                    or issue["job_id"] != job_id
                    or issue["status"] != "open"
                    or issue["severity"] != "overridable"
                    for issue in issues
                ):
                    raise APIError(409, "issue_changed", "All selected issues must be open and overridable")
                for issue_id, issue in zip(issue_ids, issues, strict=True):
                    issue.update(
                        status="bypassed",
                        resolution_reason=reason.strip(),
                        resolved_by_user_id=actor["id"],
                        updated_at=now,
                    )
                    self.store.state.audits.append(
                        audit_entry(
                            actor,
                            "UPDATE",
                            "import_issue",
                            issue_id,
                            {"status": "open"},
                            {"status": "bypassed", "reason": reason.strip()},
                            occurred_at=now,
                        )
                    )
                job["revision"] += 1
                job["updated_at"] = now
                return {"revision": job["revision"], "bypassedCount": len(issue_ids)}
        with self.engine.begin() as connection:
            job = (
                connection.execute(text("SELECT * FROM import_job WHERE id = :id FOR UPDATE"), {"id": job_id})
                .mappings()
                .first()
            )
            if job is None:
                raise APIError(404, "not_found", "Import job was not found")
            self._check_draft(job, revision)
            for issue_id in issue_ids:
                issue = (
                    connection.execute(
                        text(
                            "SELECT id, status, severity FROM import_issue WHERE id = :id AND job_id = :job FOR UPDATE"
                        ),
                        {"id": issue_id, "job": job_id},
                    )
                    .mappings()
                    .first()
                )
                if issue is None or issue["status"] != "open" or issue["severity"] != "overridable":
                    raise APIError(409, "issue_changed", "All selected issues must be open and overridable")
                connection.execute(
                    text(
                        "UPDATE import_issue SET status = 'bypassed', resolution_reason = :reason, "
                        "resolved_by_user_id = :actor, updated_at = :now WHERE id = :id"
                    ),
                    {"reason": reason.strip(), "actor": actor["id"], "now": now, "id": issue_id},
                )
                insert_audit(
                    connection,
                    audit_entry(
                        actor,
                        "UPDATE",
                        "import_issue",
                        issue_id,
                        {"status": "open"},
                        {"status": "bypassed", "reason": reason.strip()},
                        occurred_at=now,
                    ),
                )
            connection.execute(
                text("UPDATE import_job SET revision = revision + 1, updated_at = :now WHERE id = :id"),
                {"now": now, "id": job_id},
            )
            return {"revision": int(job["revision"]) + 1, "bypassedCount": len(issue_ids)}
