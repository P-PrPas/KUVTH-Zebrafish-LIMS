from __future__ import annotations

import copy
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import Request
from fastapi.responses import Response

from ..domain.state import State
from ..runtime.errors import APIError
from ..runtime.mutations import encode_result, request_fingerprint, validate_write_context, write_kind
from ..runtime.values import parse_datetime
from .base import Mutation


@dataclass(slots=True)
class StoredResponse:
    request_hash: str
    status: int
    content_type: str
    body: bytes


class MemoryStore:
    """Development/test adapter. Production uses SQLStore."""

    def __init__(self) -> None:
        self.state = State.seeded()
        self.idempotency: dict[str, StoredResponse] = {}
        self.lock = threading.RLock()

    @contextmanager
    def snapshot(self) -> Iterator[State]:
        with self.lock:
            state = copy.deepcopy(self.state)
        yield state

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
        wanted = {"tableName": table, "recordId": record_id, "id": audit_id, "operatorId": operator_id}
        found = []
        with self.lock:
            for item in self.state.audits:
                position = parse_datetime(str(item["occurredAt"])), str(item["id"])
                if (
                    all(value is None or item.get(field) == value for field, value in wanted.items())
                    and (not from_time or position[0] >= from_time)
                    and (not to_time or position[0] <= to_time)
                    and (not cursor or position < cursor)
                ):
                    found.append((position, copy.deepcopy(item)))
        found.sort(key=lambda entry: entry[0], reverse=True)
        return [item for _, item in found[:limit]], len(found) > limit

    def execute_mutation(self, request: Request, body: Any, operation: Mutation) -> Response:
        with self.lock:
            context = validate_write_context(request, self.state, body, write_kind(request))
            request.state.write_context = context
            key = context.idempotency_key
            scope, request_hash = request_fingerprint(request, body)
            scope = f"{scope}:{key}"
            previous = self.idempotency.get(scope)
            if previous:
                if previous.request_hash != request_hash:
                    raise APIError(409, "idempotency_conflict", "X-Idempotency-Key ถูกใช้กับ request อื่นแล้ว")
                return Response(previous.body, previous.status, media_type=previous.content_type)
            working = copy.deepcopy(self.state)
            status, media_type, encoded = encode_result(operation(working))
            # Commit account linkage with the request and audits, after every validation succeeds.
            accounts = copy.deepcopy(getattr(self, "auth_users", {})) if working.operator_changes else {}
            for user_id, change in working.operator_changes.items():
                user = accounts.get(user_id)
                if (
                    not user
                    or not user["active"]
                    or user["role"] != "member"
                    or user.get("operator_id") != change["expectedOperatorId"]
                    or user["updated_at"] != parse_datetime(change["expectedUpdatedAt"])
                ):
                    raise APIError(409, "source_changed", "The account changed. Review a new request")
                operator = working.entities["operators"].get(change["operatorId"])
                if not operator or operator.get("active") is False or operator.get("deletedAt"):
                    raise APIError(422, "invalid_operator", "Choose an active existing operator")
                if any(
                    other["id"] != user_id and other.get("operator_id") == change["operatorId"]
                    for other in accounts.values()
                ):
                    raise APIError(409, "operator_already_linked", "This operator is already linked to another account")
                user.update(operator_id=change["operatorId"], updated_at=parse_datetime(change["updatedAt"]))
            if working.operator_changes:
                self.auth_users = accounts
                working.operator_changes.clear()
            self.idempotency[scope] = StoredResponse(request_hash, status, media_type, encoded)
            self.state = working
            return Response(encoded, status, media_type=media_type)
