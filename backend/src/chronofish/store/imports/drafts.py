"""Creating an import draft and resolving its issues."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

from sqlalchemy import text

from ...runtime.audit import audit_entry, insert_audit
from ...runtime.errors import APIError
from ...runtime.values import uuid7
from ...services.import_deferred import deferred_cells
from ...services.import_interpret import embryo_validation_errors, interpret
from ...services.import_sources import ParsedSheet, SourceIssue, record_json
from .base import ImportBase, _job_payload, _now


class ImportDrafts(ImportBase):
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
