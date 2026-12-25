from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .rules import default_expected_hpa, stage_code, stage_label, stage_phase, stage_short_label

JSON = dict[str, Any]
DEMO_OPERATOR_ID = "00000000-0000-7000-8000-000000000001"
DEMO_EXPERIMENT_GROUP_ID = "00000000-0000-7000-8000-000000000007"
PROTOCOL_ID = "01900000-0000-7000-8000-000000000001"
TIMING_PROFILE_ID = "01900000-0000-7000-8000-000000000002"
RESOURCES = (
    "sites",
    "operators",
    "recipient-egg-breeds",
    "egg-holding-media",
    "donor-strains",
    "donor-cell-lines",
    "recipient-egg-lots",
    "csof-lots",
    "experiment-groups",
    "treatment-groups",
    "fish-boxes",
    "protocols",
    "timing-profiles",
    "batches",
    "injection-lots",
    "embryos",
    "fish",
    "specimens",
    "control-arm-counts",
)


def select(rows: dict[str, JSON], field: str, *values: Any) -> list[JSON]:
    """The rows whose `field` is one of `values`. Database-backed rows read only the matches."""
    if fetch := getattr(rows, "fetch", None):
        fetch(field, values)
    wanted = set(values)
    return [row for row in dict.values(rows) if row.get(field) in wanted]


@dataclass(slots=True)
class State:
    entities: dict[str, dict[str, JSON]] = field(default_factory=lambda: {resource: {} for resource in RESOURCES})
    observations: dict[str, JSON] = field(default_factory=dict)
    fish_observations: dict[str, JSON] = field(default_factory=dict)
    correction_requests: dict[str, JSON] = field(default_factory=dict)
    operator_changes: dict[str, JSON] = field(default_factory=dict)
    audits: list[JSON] = field(default_factory=list)
    next_fish_no: int = 1
    creator_lookup: Callable[[str, str], str | None] | None = None

    def creator_of(self, table: str, record_id: str) -> str | None:
        """The account that inserted a record, from the audit log."""
        if self.creator_lookup:
            return self.creator_lookup(table, record_id)
        return next(
            (
                entry.get("actorUserId")
                for entry in self.audits
                if entry.get("tableName") == table
                and entry.get("recordId") == record_id
                and entry.get("action") == "INSERT"
            ),
            None,
        )

    @classmethod
    def seeded(cls) -> State:
        state = cls()
        now = "2026-01-01T00:00:00Z"
        state.entities["operators"][DEMO_OPERATOR_ID] = {
            "id": DEMO_OPERATOR_ID,
            "name": "Demo operator",
            "active": True,
            "createdAt": now,
            "updatedAt": now,
        }
        state.entities["experiment-groups"][DEMO_EXPERIMENT_GROUP_ID] = {
            "id": DEMO_EXPERIMENT_GROUP_ID,
            "code": "SCNT_CLONING",
            "name": "SCNT cloning programme",
            "description": "Parent group for related SCNT cloning experiment batches.",
            "active": True,
            "createdAt": now,
            "updatedAt": now,
        }
        state.entities["protocols"][PROTOCOL_ID] = {
            "id": PROTOCOL_ID,
            "name": "SCNT standard",
            "stage1MaxAgeDays": 5,
            "active": True,
            "createdAt": now,
            "updatedAt": now,
        }
        entries = []
        for order in range(1, 37):
            code = stage_code(order)
            label = stage_label(order)
            entries.append(
                {
                    "id": f"01900001-0000-7000-8000-{order:012d}",
                    "protocolId": PROTOCOL_ID,
                    "stageOrder": order,
                    "code": code,
                    "label": label,
                    "stageCode": code,
                    "stageLabel": label,
                    "shortLabel": stage_short_label(order),
                    "phase": stage_phase(order),
                    "stageScope": "STAGE_1" if order <= 26 else "STAGE_2",
                    "expectedHpa": default_expected_hpa(code),
                }
            )
        state.entities["timing-profiles"][TIMING_PROFILE_ID] = {
            "id": TIMING_PROFILE_ID,
            "protocolId": PROTOCOL_ID,
            "version": 1,
            "name": "ZFIN 28.5C (default)",
            "isCurrent": True,
            "entries": entries,
            "createdAt": now,
            "updatedAt": now,
        }
        return state
