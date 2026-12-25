"""Edits an admin makes after a job is committed."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from ...runtime.audit import audit_entry, insert_audit
from ...runtime.errors import APIError
from .base import BACKFILL_FIELDS, ImportBase, _now


class ImportFollowUps(ImportBase):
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
            if field not in BACKFILL_FIELDS.get(table, set()):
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
