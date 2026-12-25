from __future__ import annotations

import copy

from chronofish.domain.state import select
from chronofish.store.rows import LOOKUPS_BEFORE_FULL_READ, Rows


class Table:
    """Stands in for the database and records every read."""

    def __init__(self, count: int = 4) -> None:
        self.data = {str(n): {"id": str(n), "parity": n % 2, "tags": []} for n in range(count)}
        self.reads: list[tuple[str | None, list]] = []

    def load(self, field, values):
        self.reads.append((field, list(values)))
        return {
            row_id: copy.deepcopy(row) for row_id, row in self.data.items() if field is None or row.get(field) in values
        }


def test_rows_read_only_what_is_asked_and_never_twice():
    table = Table()
    rows = Rows(table.load)
    assert table.reads == []
    assert rows["1"]["parity"] == 1 and "1" in rows and rows.get("missing") is None and rows.get("missing") is None
    assert [row["id"] for row in select(rows, "parity", 0)] == ["0", "2"]
    select(rows, "parity", 0)
    assert table.reads == [("id", ["1"]), ("id", ["missing"]), ("parity", [0])]
    assert sorted(rows) == ["0", "1", "2", "3"] and len(rows) == 4
    assert table.reads[3:] == [(None, [])]


def test_later_reads_keep_changes_and_original_keeps_the_database_values():
    rows = Rows(Table().load)
    rows["1"]["tags"].append("edited")
    rows["new"] = {"id": "new", "parity": 1}
    assert {row["id"] for row in select(rows, "parity", 1)} == {"1", "3", "new"}
    assert rows["1"]["tags"] == ["edited"]
    assert rows.original["1"]["tags"] == [] and "new" not in rows.original


def test_sealed_rows_hold_only_what_the_request_touched():
    table = Table()
    rows = Rows(table.load)
    rows.get("1")
    rows.seal()
    assert list(rows) == ["1"] and rows.get("2") is None
    assert len(table.reads) == 1


def test_a_loop_of_lookups_becomes_one_full_read():
    table = Table(500)
    rows = Rows(table.load)
    assert all(rows.get(str(n)) for n in range(500))
    assert len(table.reads) == LOOKUPS_BEFORE_FULL_READ + 1


def test_a_copy_can_be_changed_and_read_without_touching_the_source():
    rows = Rows(Table().load)
    rows.get("1")
    trial = copy.deepcopy(rows)
    trial["1"]["parity"] = "changed"
    assert trial["2"]["parity"] == 0
    assert rows["1"]["parity"] == 1 and "2" not in rows.original
