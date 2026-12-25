from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Request

from ..domain.state import State


def _read_state(request: Request) -> Iterator[State]:
    with request.app.state.store.snapshot() as state:
        yield state


# One consistent snapshot per request; collections load rows as the handler asks for them.
ReadState = Annotated[State, Depends(_read_state)]
