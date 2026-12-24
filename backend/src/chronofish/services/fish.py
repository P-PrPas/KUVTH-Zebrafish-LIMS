from __future__ import annotations

import copy
from datetime import date, datetime
from typing import Any

from ..domain.rules import BANGKOK, age_days_on, promotion_eligible_at, stage_number
from ..domain.state import State, select
from ..runtime.errors import APIError
from ..runtime.values import iso_now, parse_datetime

FISH_UPDATE_FIELDS = {"fishCode", "fishBoxId", "sex", "finClipped", "remarks"}
SEX_VALUES = {"UNKNOWN", "M", "F"}


def validate_fish_health(item: dict[str, Any]) -> str | None:
    if "isDisabled" in item and not isinstance(item["isDisabled"], bool):
        return "isDisabled must be a boolean"
    note = item.get("sickNote")
    if note is not None and (not isinstance(note, str) or len(note) > 2000):
        return "Sick note must be text of at most 2000 characters"
    if item.get("healthStatus") == "SICK" and not (isinstance(note, str) and note.strip()):
        return "A separate sick note is required when health status is Sick"
    return None


def is_disability_record(item: dict[str, Any]) -> bool:
    """Only recorded evidence counts; cached flags and first markers are derived."""
    return item.get("condition") == "ABNORMAL" or item.get("healthStatus") == "DISABLED"


def embryo_observations(state: State, *embryo_ids: str) -> list[dict[str, Any]]:
    return [item for item in select(state.observations, "embryoId", *embryo_ids) if item.get("deletedAt") is None]


def fish_observations(state: State, *fish_ids: str) -> list[dict[str, Any]]:
    return [item for item in select(state.fish_observations, "cloneFishId", *fish_ids) if item.get("deletedAt") is None]


def fish_is_disabled(state: State, fish: dict[str, Any]) -> bool:
    return bool(
        fish.get("disabilityAtRegistration")
        or any(is_disability_record(item) for item in embryo_observations(state, str(fish.get("embryoId"))))
        or any(is_disability_record(item) for item in fish_observations(state, str(fish["id"])))
    )


def record_disability(observation: dict[str, Any]) -> None:
    # Preserve the entered condition; carrying a derived value into another row
    # would turn it into independent evidence after a source correction.
    observation["isDisabled"] = is_disability_record(observation)


def find_fish_for_embryo(state: State, embryo_id: str) -> dict[str, Any] | None:
    return next(
        (
            fish
            for fish in select(state.entities["fish"], "embryoId", embryo_id)
            if fish.get("active") is not False and fish.get("deletedAt") is None
        ),
        None,
    )


def observation_order(item: dict[str, Any]) -> tuple[str, int]:
    # Stage order breaks ties so two observations recorded at the same instant do not resolve on dict order.
    return str(item.get("observedAt", "")), stage_number(str(item.get("stageCode", "")))


def latest_embryo_observation(state: State, embryo_id: str) -> dict[str, Any] | None:
    return max(embryo_observations(state, embryo_id), key=observation_order, default=None)


def promotion_threshold(state: State, batch: dict[str, Any]) -> int:
    protocol = state.entities["protocols"].get(str(batch.get("protocolId")), {})
    return max(int(protocol.get("stage1MaxAgeDays", 5)), 1)


def open_embryos(state: State) -> list[dict[str, Any]]:
    """Embryos still being followed: not dead, lost or promoted."""
    return [
        embryo
        for embryo in select(state.entities["embryos"], "exitReason", None)
        if embryo.get("active") is not False and embryo.get("deletedAt") is None
    ]


def promotable_embryos(
    state: State, now: datetime
) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]]:
    """Embryos old enough to become fish, each with its latest observation, injection lot and batch."""
    embryos = open_embryos(state)
    embryo_ids = [str(embryo["id"]) for embryo in embryos]
    latest: dict[str, dict[str, Any]] = {}
    for item in sorted(embryo_observations(state, *embryo_ids), key=observation_order):
        latest[str(item["embryoId"])] = item
    with_fish = {
        fish["embryoId"]
        for fish in select(state.entities["fish"], "embryoId", *embryo_ids)
        if fish.get("active") is not False and fish.get("deletedAt") is None
    }
    result = []
    for embryo in embryos:
        observation = latest.get(str(embryo["id"]))
        if embryo["id"] in with_fish or not observation or observation.get("outcome") != "ALIVE":
            continue
        lot = state.entities["injection-lots"].get(str(embryo.get("injectionLotId")))
        batch = state.entities["batches"].get(str((lot or {}).get("batchId")))
        if not lot or not batch or not lot.get("activatedAt"):
            continue
        activated = parse_datetime(str(lot["activatedAt"]))
        if promotion_eligible_at(False, True, activated, now, promotion_threshold(state, batch)):
            result.append((embryo, observation, lot, batch))
    return result


def suggest_fish_code(embryo: dict[str, Any], strain: str, activated: datetime, running_no: int) -> str:
    day = activated.astimezone(BANGKOK).strftime("%d")
    return f"No.{running_no}_Clone{int(embryo.get('seqInLot', 0))}-{strain or 'unknown'} cell-{day}"


def enrich_fish(state: State, fish: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(fish)
    try:
        result["ageDays"] = age_days_on(date.fromisoformat(str(fish["dob"])), datetime.now(BANGKOK).date())
    except (KeyError, ValueError):
        result["ageDays"] = 0
    donor = state.entities["donor-cell-lines"].get(str(fish.get("donorCellLineId")), {})
    result["strain"] = donor.get("strain", "")
    box = state.entities["fish-boxes"].get(str(fish.get("fishBoxId")), {})
    result["fishBoxCode"] = box.get("boxCode")
    embryo = state.entities["embryos"].get(str(fish.get("embryoId")), {})
    # Mutations maintain this cache; list/report reads must not rescan history per fish.
    result["isDisabled"] = bool(fish.get("isDisabled"))
    if result["isDisabled"]:
        result["condition"] = "ABNORMAL"
    lot = state.entities["injection-lots"].get(str(embryo.get("injectionLotId")), {})
    batch = state.entities["batches"].get(str(lot.get("batchId")), {})
    result["treatmentGroupId"] = batch.get("treatmentGroupId")
    treatment = state.entities["treatment-groups"].get(str(batch.get("treatmentGroupId")), {})
    result["treatmentGroup"] = treatment.get("code")
    result["batchId"] = batch.get("id")
    result["batchCode"] = batch.get("batchCode")
    result["operatorId"] = batch.get("operatorId")
    return result


def fish_was_alive_on(fish: dict[str, Any], observed_on: date) -> bool:
    if fish.get("status") == "ALIVE":
        return True
    try:
        return observed_on < date.fromisoformat(str(fish["exitDate"]))
    except (KeyError, ValueError):
        return False


def fish_box_is_assignable(state: State, fish_box_id: str, site_id: str | None) -> bool:
    box = state.entities["fish-boxes"].get(fish_box_id)
    return bool(
        box
        and box.get("active") is not False
        and box.get("deletedAt") is None
        and (not site_id or not box.get("siteId") or box.get("siteId") == site_id)
    )


def recompute_fish(state: State, fish_id: str) -> None:
    fish = state.entities["fish"].get(fish_id)
    if not fish:
        return
    values = fish_observations(state, fish_id)
    latest = max(values, key=lambda item: str(item.get("observedOn", "")), default=None)
    abnormal = min(
        (item for item in values if is_disability_record(item)),
        key=lambda item: str(item.get("observedOn", "")),
        default=None,
    )
    embryo = state.entities["embryos"].get(str(fish.get("embryoId")), {})
    fish["isDisabled"] = fish_is_disabled(state, fish)
    inherited = {
        field: embryo[field]
        for field in ("firstAbnormalOn", "firstAbnormalAgeDays", "firstAbnormalStageCode", "firstAbnormalStageId")
        if embryo.get(field) is not None
    }
    for field in (
        "firstAbnormalOn",
        "firstAbnormalAgeDays",
        "firstAbnormalSource",
        "firstAbnormalStageCode",
        "firstAbnormalStageId",
    ):
        fish.pop(field, None)
    embryo_latest = latest_embryo_observation(state, str(fish.get("embryoId")))
    fish["condition"] = (embryo_latest or {}).get("condition", "NORMAL")
    if latest:
        fish["condition"] = latest["condition"]
        fish["healthStatus"] = latest.get("healthStatus", "UNDETERMINED")
        fish["sickNote"] = latest.get("sickNote")
        if latest["outcome"] in {"ALIVE", "NOT_OBSERVED"}:
            fish["status"] = "ALIVE"
            fish.pop("exitDate", None)
            fish.pop("exitReason", None)
        else:
            fish.update(
                {"status": latest["outcome"], "exitDate": latest["observedOn"], "exitReason": latest["outcome"]}
            )
    elif not fish.get("importJobId"):
        fish["status"] = "ALIVE"
        fish.pop("exitDate", None)
        fish.pop("exitReason", None)
    if fish["isDisabled"]:
        fish["condition"] = "ABNORMAL"
    if abnormal and (not inherited.get("firstAbnormalOn") or abnormal["observedOn"] < inherited["firstAbnormalOn"]):
        fish.update(
            {
                "firstAbnormalOn": abnormal["observedOn"],
                "firstAbnormalAgeDays": age_days_on(
                    date.fromisoformat(fish["dob"]), date.fromisoformat(abnormal["observedOn"])
                ),
                "firstAbnormalSource": "fish",
            }
        )
    elif inherited:
        fish.update(inherited)
        fish["firstAbnormalSource"] = "embryo"
    fish["updatedAt"] = iso_now()


def apply_fish_update(state: State, fish_id: str, body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    fish = state.entities["fish"].get(fish_id)
    if not fish or fish.get("active") is False or fish.get("deletedAt") is not None:
        raise APIError(404, "not_found", "ไม่พบปลา")
    unknown = set(body) - FISH_UPDATE_FIELDS
    if unknown:
        raise APIError(422, "validation_error", f"แก้ไข field นี้ไม่ได้: {sorted(unknown)[0]}")
    if not body:
        raise APIError(422, "validation_error", "ต้องระบุข้อมูลที่ต้องการแก้ไข")
    if "fishCode" in body and not str(body["fishCode"]).strip():
        raise APIError(422, "validation_error", "fishCode ห้ามว่าง")
    if "sex" in body and body["sex"] not in SEX_VALUES:
        raise APIError(422, "validation_error", "sex ไม่ถูกต้อง")
    if "finClipped" in body and not isinstance(body["finClipped"], bool):
        raise APIError(422, "validation_error", "finClipped ต้องเป็น boolean")
    if "fishBoxId" in body and body["fishBoxId"]:
        if not fish_box_is_assignable(state, str(body["fishBoxId"]), str(fish.get("siteId") or "")):
            raise APIError(422, "validation_error", "ไม่พบ fishBoxId ที่ active ใน site นี้")
    if body.get("fishCode") and any(
        item["id"] != fish_id and str(item.get("fishCode", "")).casefold() == str(body["fishCode"]).casefold()
        for item in state.entities["fish"].values()
    ):
        raise APIError(409, "conflict", "fishCode ซ้ำ")
    old = copy.deepcopy(fish)
    updates = {key: value for key, value in body.items() if key in FISH_UPDATE_FIELDS}
    if "fishBoxId" in updates and updates["fishBoxId"] in (None, ""):
        updates["fishBoxId"] = None
    fish.update(updates)
    fish["updatedAt"] = iso_now()
    return old, fish
