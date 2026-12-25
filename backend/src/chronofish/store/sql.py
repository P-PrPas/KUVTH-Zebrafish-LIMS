from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy import Connection, Engine, RowMapping, bindparam, text
from sqlalchemy.exc import IntegrityError

from ..config import Config
from ..domain.rules import first_abnormal_fields
from ..domain.signin import as_utc
from ..domain.state import State
from ..runtime.audit import insert_audit
from ..runtime.errors import APIError
from ..runtime.mutations import encode_result, request_fingerprint, validate_write_context, write_kind
from ..runtime.values import parse_datetime, uuid7
from .base import Mutation
from .database import create_database_engine
from .migrations import migrate
from .rows import Rows

FISH_SEQUENCE_ID = "00000000-0000-7000-8000-000000000006"
ID_CHUNK = 1000

RESOURCE_TABLE = {
    "sites": "site",
    "operators": "operator",
    "donor-strains": "donor_strain",
    "donor-cell-lines": "donor_cell_line",
    "recipient-egg-breeds": "recipient_egg_breed",
    "egg-holding-media": "egg_holding_medium",
    "recipient-egg-lots": "recipient_egg_lot",
    "csof-lots": "csof_lot",
    "experiment-groups": "experiment_group",
    "treatment-groups": "treatment_group",
    "fish-boxes": "fish_box",
    "protocols": "protocol",
    "timing-profiles": "stage_timing_profile",
    "batches": "experiment_batch",
    "injection-lots": "injection_lot",
    "embryos": "embryo",
    "control-arm-counts": "control_arm_count",
    "fish": "clone_fish",
    "specimens": "specimen",
}


def _columns(value: str) -> frozenset[str]:
    return frozenset(value.split())


TABLE_COLUMNS = {
    "site": "id code name time_zone active created_at updated_at deleted_at",
    "operator": "id site_id name active created_at updated_at deleted_at",
    "donor_strain": "id code active created_at updated_at deleted_at",
    "donor_cell_line": (
        "id strain_id strain preparation batch_code preservation sample_info active created_at updated_at deleted_at"
    ),
    "recipient_egg_breed": "id code active created_at updated_at deleted_at",
    "egg_holding_medium": "id code active created_at updated_at deleted_at",
    "recipient_egg_lot": "id breed_id breed lot_date donor_fish_code label active created_at updated_at deleted_at",
    "csof_lot": "id medium_id lot_code active created_at updated_at deleted_at",
    "experiment_group": "id code name description active created_at updated_at deleted_at",
    "treatment_group": "id code name arm_type active created_at updated_at deleted_at",
    "fish_box": "id box_code site_id active created_at updated_at deleted_at",
    "protocol": "id name stage1_max_age_days active created_at updated_at deleted_at",
    "stage_timing_profile": """
        id protocol_id version name reference_temp_c auto_temp_adjust source_note is_current
        created_by_operator_id created_at updated_at deleted_at
    """,
    "experiment_batch": """
        id batch_code experiment_date day_no well_plate_size site_id operator_id protocol_id timing_profile_id
        experiment_group_id treatment_group_id recipient_egg_lot_id csof_lot_id
        clutch_code replicate_no incubation_temp_c
        notes created_at updated_at deleted_at
    """,
    "injection_lot": """
        id batch_id lot_no donor_cell_line_id enu_power_pct enu_pulse_us enu_led enu_start_at
        enu_finish_at activated_at n_eggs n_manipulated n_activated notes created_at updated_at deleted_at
    """,
    "embryo": """
        id injection_lot_id seq_in_lot embryo_code well_position is_disabled exit_stage_id exit_at exit_reason
        first_abnormal_observation_id created_at updated_at deleted_at
    """,
    "embryo_observation": """
        id client_uuid embryo_id stage_definition_id observed_at hpa_actual hpa_expected_snapshot
        deviation_h outcome biological_condition is_disabled operator_id device_id is_backdated override_reason
        notes created_at updated_at deleted_at
    """,
    "control_arm_count": """
        id batch_id arm_type stage_definition_id n_normal n_abnormal created_at updated_at deleted_at
    """,
    "clone_fish": """
        id embryo_id fish_code running_no dob donor_cell_line_id site_id fish_box_id status
        import_job_id life_state disposition
        biological_condition first_abnormal_on first_abnormal_age_days first_abnormal_stage_id sex
        recipient_egg_lot_id health_status sick_note is_disabled disability_at_registration
        fin_clipped exit_date exit_reason remarks created_at updated_at deleted_at
    """,
    "fish_observation": """
        id client_uuid clone_fish_id observed_on age_days outcome biological_condition operator_id
        device_id is_backdated health_status sick_note is_disabled notes created_at updated_at deleted_at
    """,
    "specimen": """
        id clone_fish_id specimen_code specimen_kind specimen_type preservation_state
        collected_on frozen_on storage notes created_at updated_at deleted_at
    """,
}
TABLE_COLUMNS = {table: _columns(columns) for table, columns in TABLE_COLUMNS.items()}

DATE_COLUMNS = {
    "lot_date",
    "experiment_date",
    "dob",
    "observed_on",
    "first_abnormal_on",
    "exit_date",
    "collected_on",
    "frozen_on",
}


BOOLEAN_COLUMNS = {
    "active",
    "auto_temp_adjust",
    "is_current",
    "fin_clipped",
    "is_backdated",
    "is_disabled",
    "disability_at_registration",
}


def _field(column: str) -> str:
    if column == "biological_condition":
        return "condition"
    first, *rest = column.split("_")
    return first + "".join(part.capitalize() for part in rest)


def _column(field: str) -> str:
    return "biological_condition" if field == "condition" else re.sub(r"(?<!^)(?=[A-Z])", "_", field).lower()


# Resolved once: hydrating a table must not rebuild every field name for every row.
TABLE_FIELDS = {
    table: [(column, _field(column), column in BOOLEAN_COLUMNS) for column in sorted(columns)]
    for table, columns in TABLE_COLUMNS.items()
}


def _api_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bytes):
        return value.decode()
    return value


def _database_value(column: str, value: Any) -> Any:
    if value in ("", None):
        return None
    if column in DATE_COLUMNS and isinstance(value, str):
        return date.fromisoformat(value[:10])
    if column.endswith("_at") and isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=parsed.tzinfo or UTC).astimezone(UTC).replace(tzinfo=None)
    return value


def _decode_json(value: Any) -> Any:
    if value in (None, ""):
        return None
    if isinstance(value, (dict, list)):
        return value
    return json.loads(value)


def _correction_request(row: RowMapping) -> dict[str, Any]:
    def optional(column: str) -> str | None:
        return str(row[column]) if row[column] else None

    return {
        "id": str(row["id"]),
        "requesterId": str(row["requester_id"]),
        "requesterEmail": str(row["requester_email"]),
        "recordedOperatorId": optional("recorded_operator_id"),
        "recordedByUserId": optional("recorded_by_user_id"),
        "targetTable": str(row["target_table"]),
        "targetId": str(row["target_id"]),
        "fieldName": str(row["field_name"]),
        "oldValue": _decode_json(row["old_value"]),
        "proposedValue": _decode_json(row["proposed_value"]),
        "sourceUpdatedAt": str(row["source_updated_at"]),
        "reason": str(row["reason"]),
        "status": str(row["status"]),
        "decisionReason": row["decision_reason"],
        "decidedByUserId": optional("decided_by_user_id"),
        "appliedAuditId": optional("applied_audit_id"),
        "createdAt": _api_value(row["created_at"]),
        "updatedAt": _api_value(row["updated_at"]),
    }


class SQLStore:
    """Database-backed v1 store.

    Reads and writes see a `State` whose collections load rows on demand (see `Rows`).

    shortcut: writes use one durable sequence-row lock; split locks by aggregate
    if measured write contention requires it.
    shortcut: dashboards and exports still read whole tables; replace them with SQL
    aggregates if they become slow at the real data size.
    """

    def __init__(self, config: Config) -> None:
        migrate(config)
        self.engine: Engine = create_database_engine(config)

    def close(self) -> None:
        self.engine.dispose()

    @contextmanager
    def snapshot(self) -> Iterator[State]:
        """A consistent read-only view; rows load on demand, so use the state only inside the `with` block."""
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection:
            with connection.begin():
                yield self.load_state(connection)

    def load_state(self, connection: Connection) -> State:
        stage_codes = {stage_id: code for code, stage_id in self._stage_ids(connection).items()}

        def rows(table: str) -> Rows:
            return Rows(partial(self._load_rows, connection, stage_codes, table))

        return State(
            entities={resource: rows(table) for resource, table in RESOURCE_TABLE.items()},
            observations=rows("embryo_observation"),
            fish_observations=rows("fish_observation"),
            correction_requests=rows("correction_request"),
            next_fish_no=int(
                connection.execute(
                    text("SELECT next_running_no FROM fish_running_sequence WHERE id = :id"),
                    {"id": FISH_SEQUENCE_ID},
                ).scalar_one()
            ),
            creator_lookup=lambda table, record_id: self._creator_of(connection, table, record_id),
        )

    def finish_reads(self, state: State) -> State:
        """Stop loading rows into a mutated state and return those rows as the database had them."""
        collections = (*state.entities.values(), state.observations, state.fish_observations, state.correction_requests)
        for rows in collections:
            rows.seal()
        return State(
            entities={resource: rows.original for resource, rows in state.entities.items()},
            observations=state.observations.original,
            fish_observations=state.fish_observations.original,
            correction_requests=state.correction_requests.original,
        )

    def _query(
        self, connection: Connection, sql: str, column: str, values: list[Any] | None, order: str = ""
    ) -> Iterator[RowMapping]:
        """Run `sql` for every row, or only where `column` is one of `values`. `sql` must end in a WHERE clause."""
        if values is None:
            yield from connection.execute(text(f"{sql} {order}")).mappings()
            return
        present = [value for value in values if value is not None]
        if len(present) < len(values):
            yield from connection.execute(text(f"{sql} AND {column} IS NULL {order}")).mappings()
        statement = text(f"{sql} AND {column} IN :ids {order}").bindparams(bindparam("ids", expanding=True))
        for start in range(0, len(present), ID_CHUNK):
            yield from connection.execute(statement, {"ids": present[start : start + ID_CHUNK]}).mappings()

    def _load_rows(
        self, connection: Connection, stage_codes: dict[str, str], table: str, field: str | None, values: list[Any]
    ) -> dict[str, dict[str, Any]]:
        column = _column(field) if field else ""
        wanted = [_database_value(column, value) for value in values] if field else None
        sql = f"SELECT t.* FROM {table} t WHERE 1 = 1"
        if table == "embryo_observation":
            sql = (
                "SELECT t.*, e.injection_lot_id FROM embryo_observation t "
                "JOIN embryo e ON e.id = t.embryo_id WHERE 1 = 1"
            )
        found = self._query(connection, sql, f"t.{column}", wanted)
        if table == "correction_request":
            return {str(row["id"]): _correction_request(row) for row in found}
        fields = TABLE_FIELDS[table]
        items = {}
        for row in found:
            item = {
                name: bool(row[column]) if is_boolean else _api_value(row[column])
                for column, name, is_boolean in fields
            }
            if table in {"embryo_observation", "control_arm_count"}:
                item["stageCode"] = stage_codes.get(str(item.get("stageDefinitionId")))
            if table == "embryo_observation":
                item["injectionLotId"] = str(row["injection_lot_id"])
            elif table == "embryo" and item.get("exitStageId"):
                item["exitStageCode"] = stage_codes.get(str(item["exitStageId"]))
            elif table == "clone_fish" and item.get("firstAbnormalStageId"):
                item["firstAbnormalStageCode"] = stage_codes.get(str(item["firstAbnormalStageId"]))
            items[str(item["id"])] = item
        owners = list(items) if field else None
        if not items:
            return items
        if table == "embryo":
            self._add_first_abnormal(connection, items, owners, stage_codes)
        elif table == "specimen":
            self._add_linked_fish(connection, items, owners)
        elif table == "stage_timing_profile":
            self._add_timing_entries(connection, items, owners)
        return items

    def _add_first_abnormal(
        self,
        connection: Connection,
        embryos: dict[str, dict[str, Any]],
        owners: list[str] | None,
        stage_codes: dict[str, str],
    ) -> None:
        rows = self._query(
            connection,
            "SELECT o.id, o.embryo_id, o.stage_definition_id, o.observed_at, l.activated_at "
            "FROM embryo_observation o JOIN stage_definition sd ON sd.id = o.stage_definition_id "
            "JOIN embryo e ON e.id = o.embryo_id JOIN injection_lot l ON l.id = e.injection_lot_id "
            "WHERE o.biological_condition = 'ABNORMAL' AND o.deleted_at IS NULL",
            "o.embryo_id",
            owners,
            "ORDER BY o.observed_at, sd.stage_order",
        )
        seen = set()
        for row in rows:
            embryo = embryos.get(str(row["embryo_id"]))
            if embryo is None or embryo["id"] in seen:
                continue
            seen.add(embryo["id"])
            embryo.update(
                first_abnormal_fields(
                    str(row["id"]),
                    stage_codes[str(row["stage_definition_id"])],
                    str(row["stage_definition_id"]),
                    as_utc(row["observed_at"]),
                    as_utc(row["activated_at"]) if row["activated_at"] else None,
                )
            )

    def _add_linked_fish(
        self, connection: Connection, specimens: dict[str, dict[str, Any]], owners: list[str] | None
    ) -> None:
        sql = "SELECT specimen_id, clone_fish_id FROM specimen_fish_link WHERE 1 = 1"
        for row in self._query(connection, sql, "specimen_id", owners):
            if specimen := specimens.get(str(row["specimen_id"])):
                linked = specimen.setdefault("linkedFishIds", [])
                if (fish_id := str(row["clone_fish_id"])) not in linked:
                    linked.append(fish_id)

    def _add_timing_entries(
        self, connection: Connection, profiles: dict[str, dict[str, Any]], owners: list[str] | None
    ) -> None:
        for profile in profiles.values():
            profile["entries"] = []
        rows = self._query(
            connection,
            "SELECT st.*, sd.stage_order, sd.code, sd.label, sd.short_label, sd.phase, sd.stage_scope "
            "FROM stage_timing st JOIN stage_definition sd ON sd.id = st.stage_definition_id WHERE 1 = 1",
            "st.profile_id",
            owners,
            "ORDER BY st.profile_id, sd.stage_order",
        )
        for row in rows:
            if profile := profiles.get(str(row["profile_id"])):
                profile["entries"].append(
                    {
                        "id": str(row["stage_definition_id"]),
                        "stageDefinitionId": str(row["stage_definition_id"]),
                        "stageOrder": int(row["stage_order"]),
                        "stageCode": str(row["code"]),
                        "code": str(row["code"]),
                        "stageLabel": str(row["label"]),
                        "label": str(row["label"]),
                        "shortLabel": str(row["short_label"]),
                        "phase": str(row["phase"]),
                        "stageScope": str(row["stage_scope"]),
                        "expectedHpa": _api_value(row["expected_hpa"]),
                    }
                )

    def _stage_ids(self, connection: Connection) -> dict[str, str]:
        return {
            str(row["code"]): str(row["id"])
            for row in connection.execute(text("SELECT id, code FROM stage_definition")).mappings()
        }

    def _db_row(self, table: str, item: dict[str, Any], stage_ids: dict[str, str]) -> dict[str, Any]:
        values = {}
        for field, value in item.items():
            column = _column(field)
            if column in TABLE_COLUMNS[table]:
                values[column] = _database_value(column, value)
        if table in {"embryo_observation", "control_arm_count"}:
            values["stage_definition_id"] = item.get("stageDefinitionId") or stage_ids.get(str(item.get("stageCode")))
        if table == "embryo":
            values["exit_stage_id"] = item.get("exitStageId") or stage_ids.get(str(item.get("exitStageCode")))
            values["first_abnormal_observation_id"] = item.get("firstAbnormalObservationId")
        if table == "clone_fish":
            values["first_abnormal_stage_id"] = item.get("firstAbnormalStageId") or stage_ids.get(
                str(item.get("firstAbnormalStageCode"))
            )
        if "created_at" in TABLE_COLUMNS[table] and not values.get("created_at"):
            values["created_at"] = datetime.now(UTC).replace(tzinfo=None)
        if "updated_at" in TABLE_COLUMNS[table] and not values.get("updated_at"):
            values["updated_at"] = values.get("created_at") or datetime.now(UTC).replace(tzinfo=None)
        return values

    def insert_row(self, connection: Connection, table: str, values: dict[str, Any]) -> None:
        columns = list(values)
        marks = ", ".join(f":{column}" for column in columns)
        connection.execute(text(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})"), values)

    def _update(self, connection: Connection, table: str, item_id: str, values: dict[str, Any]) -> None:
        values = {key: value for key, value in values.items() if key != "id"}
        assignments = ", ".join(f"{column} = :{column}" for column in values)
        if assignments:
            connection.execute(
                text(f"UPDATE {table} SET {assignments}, row_version = row_version + 1 WHERE id = :_id"),
                {**values, "_id": item_id},
            )

    def _sync_collection(
        self,
        connection: Connection,
        table: str,
        before: dict[str, dict[str, Any]],
        after: dict[str, dict[str, Any]],
        stage_ids: dict[str, str],
        inserts: bool,
    ) -> None:
        for item_id, item in after.items():
            previous = before.get(item_id)
            if inserts and previous is None:
                values = self._db_row(table, item, stage_ids)
                if table == "embryo":
                    # New observations reference this embryo; write the reverse FK after both exist.
                    values["first_abnormal_observation_id"] = None
                self.insert_row(connection, table, values)
            elif not inserts and previous is not None and previous != item:
                values = self._db_row(table, item, stage_ids)
                # A field removed from the row, such as an exit that was corrected, must be cleared in its column too.
                for column in map(_column, previous.keys() - item.keys()):
                    if column in TABLE_COLUMNS[table]:
                        values.setdefault(column, None)
                self._update(connection, table, item_id, values)

    def _sync_timing_entries(
        self, connection: Connection, before: State, after: State, stage_ids: dict[str, str]
    ) -> None:
        for profile_id, profile in after.entities["timing-profiles"].items():
            if profile_id in before.entities["timing-profiles"]:
                continue
            for entry in profile.get("entries", []):
                now = datetime.now(UTC).replace(tzinfo=None)
                self.insert_row(
                    connection,
                    "stage_timing",
                    {
                        "id": uuid7(),
                        "protocol_id": profile["protocolId"],
                        "profile_id": profile_id,
                        "stage_definition_id": stage_ids[str(entry["stageCode"])],
                        "expected_hpa": entry["expectedHpa"],
                        "created_at": now,
                        "updated_at": now,
                    },
                )

    def persist_changes(self, connection: Connection, before: State, after: State) -> None:
        for user_id, change in after.operator_changes.items():
            operator = connection.execute(
                text("SELECT id FROM operator WHERE id = :id AND active = :active AND deleted_at IS NULL FOR UPDATE"),
                {"id": change["operatorId"], "active": True},
            ).first()
            if not operator:
                raise APIError(422, "invalid_operator", "Choose an active existing operator")
            linked = connection.execute(
                text("SELECT id FROM auth_user WHERE operator_id = :operator AND id <> :id"),
                {"operator": change["operatorId"], "id": user_id},
            ).first()
            if linked:
                raise APIError(409, "operator_already_linked", "This operator is already linked to another account")
            updated = connection.execute(
                text(
                    "UPDATE auth_user SET operator_id = :operator, updated_at = :updated "
                    "WHERE id = :id AND role = :role AND active = :active AND updated_at = :expected_at "
                    "AND (operator_id = :expected_operator OR (operator_id IS NULL AND :expected_operator IS NULL))"
                ),
                {
                    "operator": change["operatorId"],
                    "updated": parse_datetime(change["updatedAt"]).replace(tzinfo=None),
                    "id": user_id,
                    "role": "member",
                    "active": True,
                    "expected_at": parse_datetime(change["expectedUpdatedAt"]).replace(tzinfo=None),
                    "expected_operator": change["expectedOperatorId"],
                },
            )
            if updated.rowcount != 1:
                raise APIError(409, "source_changed", "The account changed. Review a new request")
        stage_ids = self._stage_ids(connection)
        self._sync_collection(
            connection,
            "stage_timing_profile",
            before.entities["timing-profiles"],
            after.entities["timing-profiles"],
            stage_ids,
            False,
        )
        for resource, table in RESOURCE_TABLE.items():
            self._sync_collection(
                connection, table, before.entities[resource], after.entities[resource], stage_ids, True
            )
            if resource == "timing-profiles":
                self._sync_timing_entries(connection, before, after, stage_ids)
        self._sync_collection(
            connection, "embryo_observation", before.observations, after.observations, stage_ids, True
        )
        self._sync_collection(
            connection, "fish_observation", before.fish_observations, after.fish_observations, stage_ids, True
        )
        for embryo_id, embryo in after.entities["embryos"].items():
            if embryo_id not in before.entities["embryos"] and embryo.get("firstAbnormalObservationId"):
                self._update(
                    connection,
                    "embryo",
                    embryo_id,
                    {
                        "first_abnormal_observation_id": embryo["firstAbnormalObservationId"],
                    },
                )
        for resource, table in RESOURCE_TABLE.items():
            if resource != "timing-profiles":
                self._sync_collection(
                    connection, table, before.entities[resource], after.entities[resource], stage_ids, False
                )
        self._sync_collection(
            connection, "embryo_observation", before.observations, after.observations, stage_ids, False
        )
        self._sync_collection(
            connection, "fish_observation", before.fish_observations, after.fish_observations, stage_ids, False
        )
        for item_id, item in after.correction_requests.items():
            previous = before.correction_requests.get(item_id)
            if previous == item:
                continue
            values = {
                "id": item_id,
                "requester_id": item["requesterId"],
                "requester_email": item["requesterEmail"],
                "recorded_operator_id": item.get("recordedOperatorId"),
                "recorded_by_user_id": item.get("recordedByUserId"),
                "target_table": item["targetTable"],
                "target_id": item["targetId"],
                "field_name": item["fieldName"],
                "old_value": json.dumps(item["oldValue"], ensure_ascii=False),
                "proposed_value": json.dumps(item["proposedValue"], ensure_ascii=False),
                "source_updated_at": item["sourceUpdatedAt"],
                "reason": item["reason"],
                "status": item["status"],
                "decision_reason": item.get("decisionReason"),
                "decided_by_user_id": item.get("decidedByUserId"),
                "applied_audit_id": item.get("appliedAuditId"),
                "created_at": _database_value("created_at", item["createdAt"]),
                "updated_at": _database_value("updated_at", item["updatedAt"]),
            }
            if previous is None:
                self.insert_row(connection, "correction_request", values)
            else:
                self._update(connection, "correction_request", item_id, values)
        for item in after.audits[len(before.audits) :]:
            insert_audit(connection, item)
        connection.execute(
            text("UPDATE fish_running_sequence SET next_running_no = :value WHERE id = :id"),
            {"value": after.next_fish_no, "id": FISH_SEQUENCE_ID},
        )

    def execute_mutation(self, request: Request, body: Any, operation: Mutation) -> Response:
        scope, request_hash = request_fingerprint(request, body)
        try:
            with self.engine.begin() as connection:
                connection.execute(
                    text("SELECT next_running_no FROM fish_running_sequence WHERE id = :id FOR UPDATE"),
                    {"id": FISH_SEQUENCE_ID},
                ).scalar_one()
                state = self.load_state(connection)
                context = validate_write_context(request, state, body, write_kind(request))
                request.state.write_context = context
                key = context.idempotency_key
                previous = (
                    connection.execute(
                        text(
                            "SELECT request_hash, status_code, content_type, response_body, completed_at "
                            "FROM request_idempotency WHERE scope = :scope AND idempotency_key = :key"
                        ),
                        {"scope": scope, "key": key},
                    )
                    .mappings()
                    .first()
                )
                if previous:
                    if previous["request_hash"] != request_hash:
                        raise APIError(409, "idempotency_conflict", "X-Idempotency-Key was used by another request")
                    if previous["completed_at"] is None:
                        raise APIError(409, "request_in_progress", "the original request is still in progress")
                    stored = str(previous["response_body"])
                    content = (
                        base64.b64decode(stored.removeprefix("base64:"))
                        if stored.startswith("base64:")
                        else stored.encode()
                    )
                    return Response(content, int(previous["status_code"]), media_type=str(previous["content_type"]))
                status, media_type, encoded = encode_result(operation(state))
                self.persist_changes(connection, self.finish_reads(state), state)
                now = datetime.now(UTC).replace(tzinfo=None)
                self.insert_row(
                    connection,
                    "request_idempotency",
                    {
                        "scope": scope,
                        "idempotency_key": key,
                        "request_hash": request_hash,
                        "status_code": status,
                        "content_type": media_type,
                        "response_body": "base64:" + base64.b64encode(encoded).decode(),
                        "operator_id": context.operator_id or None,
                        "device_id": context.device_id,
                        "created_at": now,
                        "completed_at": now,
                        "lease_until": now + timedelta(seconds=30),
                        "lease_token": key,
                    },
                )
                return Response(encoded, status, media_type=media_type)
        except IntegrityError as error:
            raise APIError(409, "conflict", "the write conflicts with an existing record") from error

    def _creator_of(self, connection: Connection, table: str, record_id: str) -> str | None:
        creator = connection.execute(
            text(
                "SELECT actor_user_id FROM audit_log "
                "WHERE table_name = :table AND record_id = :record_id AND action = 'INSERT' "
                "ORDER BY occurred_at ASC, id ASC LIMIT 1"
            ),
            {"table": table, "record_id": record_id},
        ).scalar()
        return str(creator) if creator else None

    def query_audits(
        self,
        *,
        table: str | None,
        record_id: str | None,
        audit_id: str | None = None,
        operator_id: str | None = None,
        from_time: datetime | None = None,
        to_time: datetime | None = None,
        cursor: tuple[datetime, str] | None = None,
        limit: int,
    ) -> tuple[list[dict[str, Any]], bool]:
        where, values = ["1 = 1"], {"limit": limit + 1}
        for column, value in (("table_name", table), ("record_id", record_id), ("operator_id", operator_id)):
            if value:
                where.append(f"{column} = :{column}")
                values[column] = value
        if audit_id:
            where.append("id = :audit_id")
            values["audit_id"] = audit_id
        if from_time:
            where.append("occurred_at >= :from_time")
            values["from_time"] = from_time.replace(tzinfo=None)
        if to_time:
            where.append("occurred_at <= :to_time")
            values["to_time"] = to_time.replace(tzinfo=None)
        if cursor:
            where.append("(occurred_at < :cursor_at OR (occurred_at = :cursor_at AND id < :cursor_id))")
            values.update(cursor_at=cursor[0].replace(tzinfo=None), cursor_id=cursor[1])
        query = (
            "SELECT id, table_name, record_id, action, old_values, new_values, operator_id, device_id, "
            "actor_user_id, actor_email, occurred_at "
            f"FROM audit_log WHERE {' AND '.join(where)} ORDER BY occurred_at DESC, id DESC LIMIT :limit"
        )
        with self.engine.connect() as connection:
            rows = list(connection.execute(text(query), values).mappings())
        items = [
            {
                "id": str(row["id"]),
                "tableName": row["table_name"],
                "recordId": str(row["record_id"]),
                "action": row["action"],
                "oldValues": _decode_json(row["old_values"]),
                "newValues": _decode_json(row["new_values"]),
                "operatorId": row["operator_id"],
                "deviceId": row["device_id"],
                "actorUserId": str(row["actor_user_id"]) if row["actor_user_id"] else None,
                "actorEmail": row["actor_email"],
                "occurredAt": _api_value(row["occurred_at"]),
            }
            for row in rows[:limit]
        ]
        return items, len(rows) > limit
