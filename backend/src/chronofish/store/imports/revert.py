"""Undoing a committed import when nothing newer depends on it.

A template import records a manifest of the rows it created; older imports are undone from their record targets.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from sqlalchemy import inspect, text

from ...runtime.audit import audit_entry, insert_audit
from ...runtime.errors import APIError
from ..sql import RESOURCE_TABLE
from .base import ImportBase, _now

HISTORICAL_TABLES = {"historical_experiment", "historical_lot", "historical_stage_count"}
TABLES = set(RESOURCE_TABLE.values()) | {"embryo_observation", "fish_observation"} | HISTORICAL_TABLES


def fingerprint(table, row):
    values = dict(row)
    # Preserve manifests recorded before historical lots gained a donor batch link.
    if table == "historical_lot" and values.get("donor_cell_line_id") is None:
        values.pop("donor_cell_line_id", None)
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def collections(before, after):
    result = [(table, before.entities[key], after.entities[key]) for key, table in RESOURCE_TABLE.items()]
    return result + [
        ("embryo_observation", before.observations, after.observations),
        ("fish_observation", before.fish_observations, after.fish_observations),
    ]


def created_ids(before, after):
    """Ids of the canonical rows a template import added, per table (what revert would remove)."""
    found = {table: sorted(new.keys() - old.keys()) for table, old, new in collections(before, after)}
    return {table: ids for table, ids in found.items() if ids}


def manifest(connection, before, after, job_id):
    result = {}
    for table, old, new in collections(before, after):
        # Never promise rollback for imports which modify pre-existing records.
        if any(new.get(key) != value for key, value in old.items()):
            return None
        for key in new.keys() - old.keys():
            row = connection.execute(text(f"SELECT * FROM {table} WHERE id = :id"), {"id": key}).mappings().one()
            result.setdefault(table, {})[key] = fingerprint(table, row)
    for table in HISTORICAL_TABLES:
        for row in connection.execute(
            text(f"SELECT * FROM {table} WHERE import_job_id = :job AND deleted_at IS NULL"), {"job": job_id}
        ).mappings():
            result.setdefault(table, {})[str(row["id"])] = fingerprint(table, row)
    return result


def revert_manifest(connection, records, job_id, now):
    if not records or not set(records) <= TABLES:
        raise APIError(409, "revert_unsupported", "This import has no verified rollback manifest")
    # Use the same serialization lock as ordinary mutations and import commit.
    connection.execute(text("UPDATE fish_running_sequence SET next_running_no = next_running_no"))
    for table, rows in records.items():
        for key, expected in rows.items():
            row = (
                connection.execute(text(f"SELECT * FROM {table} WHERE id = :id FOR UPDATE"), {"id": key})
                .mappings()
                .first()
            )
            if row is None or fingerprint(table, row) != expected:
                raise APIError(409, "revert_dependency", f"{table} {key} changed after import")
            if connection.execute(
                text("SELECT id FROM correction_request WHERE target_id = :id AND status = 'pending' LIMIT 1"),
                {"id": key},
            ).first():
                raise APIError(409, "revert_dependency", f"{table} {key} has a pending correction")

    # Check all database foreign keys, including links and new observations. A
    # new consumer outside this graph must never become an orphaned live record.
    schema = inspect(connection)
    quote = connection.dialect.identifier_preparer.quote
    for table in schema.get_table_names():
        columns = {column["name"] for column in schema.get_columns(table)}
        for fk in schema.get_foreign_keys(table):
            parent = fk["referred_table"]
            if parent not in records or fk["referred_columns"] != ["id"]:
                continue
            column = quote(fk["constrained_columns"][0])
            active = " AND deleted_at IS NULL" if "deleted_at" in columns else ""
            for key in records[parent]:
                dependents = connection.execute(
                    text(f"SELECT * FROM {quote(table)} WHERE {column} = :id{active}"), {"id": key}
                ).mappings()
                for row in dependents:
                    if str(row.get("id")) in records.get(table, {}):
                        continue
                    if table == "specimen_fish_link" and str(row.get("import_job_id")) == job_id:
                        continue
                    raise APIError(409, "revert_dependency", f"{parent} {key} is used by {table}")
    connection.execute(text("DELETE FROM specimen_fish_link WHERE import_job_id = :job"), {"job": job_id})
    for table, rows in records.items():
        assignments = "deleted_at = :now, active = FALSE" if table == "donor_cell_line" else "deleted_at = :now"
        for key in rows:
            connection.execute(text(f"UPDATE {table} SET {assignments} WHERE id = :id"), {"now": now, "id": key})


def _refuse(record: str, why: str) -> APIError:
    return APIError(409, "revert_dependency", f"{record} {why}")


class ImportReverts(ImportBase):
    def revert(self, job_id: str, revision: int, actor: dict[str, Any], reason: str) -> dict[str, Any]:
        if self.engine is None:
            raise APIError(503, "database_required", "Import revert requires the configured database")
        if not reason.strip() or len(reason) > 2000:
            raise APIError(400, "invalid_reason", "Explain why the import is being reverted")
        now = _now()
        with self.engine.begin() as connection:
            job = self._lock_job(connection, job_id)
            if job["status"] != "committed" or int(job["revision"]) != revision:
                raise APIError(409, "import_changed", "Only an unchanged committed job can be reverted")
            counts: dict[str, int] = {}
            if rollback := self._rollback_manifest(connection, job_id):
                revert_manifest(connection, rollback, job_id, now)
            elif self._rollback_manifest(connection, job_id, "createdIds"):
                # A template commit without a manifest changed existing rows, which the target-based revert cannot undo.
                raise APIError(409, "revert_unsupported", "This import changed existing records and cannot be reverted")
            else:
                counts = self._revert_targets(connection, job, now)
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
                    {"status": "reverted", "reason": reason.strip(), **counts},
                    occurred_at=now,
                ),
            )
            return {"jobId": job_id, "status": "reverted", "revision": revision + 1, **counts}

    def _revert_targets(self, connection: Any, job: Any, now: datetime) -> dict[str, int]:
        """Undo an import without a manifest from the records it is known to have created."""
        job_id = str(job["id"])
        targets: dict[str, list[str]] = {
            "clone_fish": [],
            "specimen": [],
            "historical_embryo": [],
            "historical_stage_count": [],
        }
        for row in connection.execute(
            text("SELECT target_table, target_id FROM import_record WHERE job_id = :job AND status = 'imported'"),
            {"job": job_id},
        ).mappings():
            if row["target_table"] not in targets:
                raise APIError(409, "revert_unsupported", "This import contains other canonical record types")
            targets[row["target_table"]].append(str(row["target_id"]))
        fish_ids, specimen_ids = targets["clone_fish"], targets["specimen"]
        for embryo_id in targets["historical_embryo"]:
            self._check_embryo_unused(connection, job_id, embryo_id)
        for fish_id in fish_ids:
            self._check_fish_unused(connection, job, fish_id)
        for specimen_id in specimen_ids:
            self._check_specimen_unused(connection, job, specimen_id, set(fish_ids))
        for fish_id in fish_ids:
            connection.execute(text("DELETE FROM specimen_fish_link WHERE clone_fish_id = :id"), {"id": fish_id})
        for table in ("historical_observation", "historical_stage_count", "historical_embryo"):
            connection.execute(
                text(f"UPDATE {table} SET deleted_at = :now WHERE import_job_id = :job AND deleted_at IS NULL"),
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
        return {
            "fishCount": len(fish_ids),
            "specimenCount": len(specimen_ids),
            "historicalEmbryoCount": len(targets["historical_embryo"]),
            "historicalCountRecords": len(targets["historical_stage_count"]),
        }

    @staticmethod
    def _check_embryo_unused(connection: Any, job_id: str, embryo_id: str) -> None:
        record = f"Embryo {embryo_id}"
        if not connection.execute(
            text("SELECT id FROM historical_embryo WHERE id = :id AND deleted_at IS NULL FOR UPDATE"),
            {"id": embryo_id},
        ).first():
            raise _refuse(record, "changed after import")
        if connection.execute(
            text(
                "SELECT id FROM historical_observation WHERE historical_embryo_id = :id "
                "AND import_job_id <> :job AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": embryo_id, "job": job_id},
        ).first():
            raise _refuse(record, "is used by another import")

    @staticmethod
    def _check_unchanged(connection: Any, job: Any, table: str, record_id: str, record: str) -> None:
        version = connection.execute(
            text(f"SELECT row_version FROM {table} WHERE id = :id AND deleted_at IS NULL FOR UPDATE"),
            {"id": record_id},
        ).scalar_one_or_none()
        edited = connection.execute(
            text(
                "SELECT id FROM audit_log WHERE table_name = :table AND record_id = :id "
                "AND action IN ('UPDATE', 'DELETE') AND occurred_at > :confirmed LIMIT 1"
            ),
            {"table": table, "id": record_id, "confirmed": job["confirmed_at"]},
        ).first()
        if version is None or int(version) != 1 or edited:
            raise _refuse(record, "changed after import")

    def _check_fish_unused(self, connection: Any, job: Any, fish_id: str) -> None:
        record = f"Fish {fish_id}"
        self._check_unchanged(connection, job, "clone_fish", fish_id, record)
        for query, why in (
            (
                "SELECT id FROM fish_observation WHERE clone_fish_id = :id AND deleted_at IS NULL LIMIT 1",
                "has newer observations",
            ),
            (
                "SELECT id FROM historical_observation WHERE clone_fish_id = :id "
                "AND import_job_id <> :job AND deleted_at IS NULL LIMIT 1",
                "is used by another import",
            ),
            (
                "SELECT specimen_id FROM specimen_fish_link WHERE clone_fish_id = :id "
                "AND (import_job_id IS NULL OR import_job_id <> :job) LIMIT 1",
                "has a newer specimen link",
            ),
        ):
            parameters = {"id": fish_id, **({"job": job["id"]} if ":job" in query else {})}
            if connection.execute(text(query), parameters).first():
                raise _refuse(record, why)

    def _check_specimen_unused(self, connection: Any, job: Any, specimen_id: str, fish_ids: set[str]) -> None:
        record = f"Specimen {specimen_id}"
        self._check_unchanged(connection, job, "specimen", specimen_id, record)
        linked = connection.execute(
            text("SELECT clone_fish_id FROM specimen_fish_link WHERE specimen_id = :id"), {"id": specimen_id}
        ).scalars()
        if any(str(fish_id) not in fish_ids for fish_id in linked):
            raise _refuse(record, "is linked to another fish")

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
