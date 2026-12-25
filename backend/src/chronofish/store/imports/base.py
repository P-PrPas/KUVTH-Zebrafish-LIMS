"""State and helpers every part of the import repository shares."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from ...runtime.audit import audit_entry, insert_audit
from ...runtime.errors import APIError


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    return value.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z") if value else None


# Fields an admin may fill in later from source columns that had no home at import time.
BACKFILL_FIELDS = {"clone_fish": {"remarks"}, "specimen": {"notes"}}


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


class ImportBase:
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
    def _check_draft(job: Any, revision: int) -> None:
        if job["status"] != "draft":
            raise APIError(409, "import_not_draft", "This import can no longer be edited")
        if int(job["revision"]) != revision:
            raise APIError(409, "import_changed", "The import changed; reload before editing")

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
