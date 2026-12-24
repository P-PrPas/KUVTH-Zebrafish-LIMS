from __future__ import annotations

import copy
from collections.abc import Callable, Iterable
from typing import Any

from ..domain.state import JSON

LOOKUPS_BEFORE_FULL_READ = 50


def _copy(row: JSON) -> JSON:
    # Almost every value is a scalar, so this is far cheaper than deepcopy on a whole table.
    return {key: copy.deepcopy(value) if isinstance(value, (dict, list)) else value for key, value in row.items()}


class Rows(dict[str, JSON]):
    """One table's rows by id, read from the database only when asked for.

    `get`, `[]` and `in` read one row, `domain.state.select` reads the matching rows, and iterating reads the table.
    `original` keeps each row as the database had it, so a write can tell what changed.
    """

    def __init__(self, load: Callable[[str | None, list[Any]], dict[str, JSON]]) -> None:
        super().__init__()
        self._load = load
        self._asked: set[tuple[str, Any]] = set()
        self._lookups = 0
        self._complete = False
        self.original: dict[str, JSON] = {}

    def _add(self, rows: dict[str, JSON]) -> None:
        for row_id, row in rows.items():
            if row_id not in self.original:
                self.original[row_id] = _copy(row)
            if not super().__contains__(row_id):
                self[row_id] = row

    def fetch(self, field: str, values: Iterable[Any]) -> None:
        wanted = [value for value in dict.fromkeys(values) if (field, value) not in self._asked]
        if wanted and not self._complete:
            self._asked.update((field, value) for value in wanted)
            self._add(self._load(field, wanted))

    def fetch_all(self) -> None:
        if not self._complete:
            self._complete = True
            self._add(self._load(None, []))

    def seal(self) -> None:
        """Stop reading: from here on these are only the rows this request touched."""
        self._complete = True

    def _find(self, row_id: Any) -> None:
        if self._complete or super().__contains__(row_id):
            return
        # A loop of single lookups costs one round trip each; past this point one full read is cheaper.
        self._lookups += 1
        if self._lookups > LOOKUPS_BEFORE_FULL_READ:
            self.fetch_all()
        else:
            self.fetch("id", [row_id])

    def __getitem__(self, row_id: str) -> JSON:
        self._find(row_id)
        return super().__getitem__(row_id)

    def get(self, row_id: str, default: Any = None) -> Any:
        self._find(row_id)
        return super().get(row_id, default)

    def __contains__(self, row_id: object) -> bool:
        self._find(row_id)
        return super().__contains__(row_id)

    def __iter__(self):
        self.fetch_all()
        return super().__iter__()

    def __len__(self) -> int:
        self.fetch_all()
        return super().__len__()

    def keys(self):
        self.fetch_all()
        return super().keys()

    def values(self):
        self.fetch_all()
        return super().values()

    def items(self):
        self.fetch_all()
        return super().items()

    def __deepcopy__(self, memo: dict[int, Any]) -> Rows:
        clone = Rows(self._load)
        clone._asked, clone._lookups, clone._complete = set(self._asked), self._lookups, self._complete
        clone.original = dict(self.original)
        dict.update(clone, {row_id: copy.deepcopy(row, memo) for row_id, row in super().items()})
        return clone
