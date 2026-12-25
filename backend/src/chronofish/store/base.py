from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, Protocol

from fastapi import Request
from fastapi.responses import Response

from ..domain.state import State

Mutation = Callable[[State], tuple[int, Any] | tuple[int, Any, str]]


class Store(Protocol):
    def snapshot(self) -> AbstractContextManager[State]: ...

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
        """Matching audit rows, newest first, and whether more follow."""
        ...

    def execute_mutation(self, request: Request, body: Any, operation: Mutation) -> Response: ...
