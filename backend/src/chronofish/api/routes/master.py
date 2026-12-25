from __future__ import annotations

import copy
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Query, Request

from ...domain.state import State
from ...runtime.errors import APIError
from ...runtime.mutations import audit
from ...runtime.values import iso_now, normalize, uuid7
from ...store import Store
from ..deps import ReadState

MASTER = {
    "experiment-groups": {"required": ("code", "name"), "unique": ("code",)},
    "sites": {"required": ("code", "name"), "unique": ("code",)},
    "operators": {"required": ("name",), "unique": ("name",), "references": {"siteId": "sites"}},
    "donor-strains": {"required": ("code",), "unique": ("code",)},
    "donor-cell-lines": {},  # Validated separately for named and legacy batches.
    "recipient-egg-breeds": {"required": ("code",), "unique": ("code",)},
    "egg-holding-media": {"required": ("code",), "unique": ("code",)},
    "recipient-egg-lots": {"required": ("breed", "label"), "unique": ("label",)},
    "csof-lots": {"required": ("lotCode",), "unique": ("lotCode",)},
    "treatment-groups": {"required": ("code", "armType"), "unique": ("code",)},
    "fish-boxes": {"required": ("boxCode",), "unique": ("boxCode",), "references": {"siteId": "sites"}},
}


EGG_CLASSES = {
    "recipient-egg-breeds": ("recipient-egg-lots", "breedId"),
    "egg-holding-media": ("csof-lots", "mediumId"),
}
EGG_LOTS = {lot: (parent, field) for parent, (lot, field) in EGG_CLASSES.items()}


def _validate_egg_class(state: State, resource: str, item: dict[str, Any], current_id: str) -> None:
    code = item.get("code")
    if not isinstance(code, str) or not code.strip() or len(code) > 100:
        raise APIError(422, "validation_error", "Enter a class name of up to 100 characters")
    if not current_id:
        return
    lots, field = EGG_CLASSES[resource]
    for lot in state.entities[lots].values():
        if lot.get(field) != current_id:
            continue
        if code != state.entities[resource][current_id]["code"]:
            raise APIError(409, "conflict", "Cannot rename a class linked to lots")
        if not item["active"] and lot.get("active", True):
            raise APIError(409, "conflict", "Deactivate the linked lots first")


def _link_egg_class(state: State, resource: str, item: dict[str, Any], changes: dict[str, Any]) -> None:
    parent, field = EGG_LOTS[resource]
    key = item.get(field)
    # Older clients and unclassified historical lots have no catalog reference.
    if key is None and field not in changes:
        return
    entry = state.entities[parent].get(str(key))
    if not entry or (item.get("active", True) and not entry["active"]):
        raise APIError(422, "validation_error", f"Choose an active {parent} entry")
    if field == "breedId":
        if "breed" in changes and str(changes["breed"]).casefold() != entry["code"].casefold():
            raise APIError(422, "validation_error", "breed and breedId disagree")
        item["breed"] = entry["code"]


def _strain_code(code: Any) -> str:
    if not isinstance(code, str) or not code.strip() or len(code) > 50:
        raise APIError(422, "validation_error", "Strain code must be between 1 and 50 characters")
    return code.strip()


def _link_strain(state: State, request: Request, batch: dict[str, Any], changes: dict[str, Any]) -> None:
    strains = state.entities["donor-strains"]
    # Look at the submitted fields first: a PATCH can change either side of the legacy code/ID pair.
    if "strainId" in changes or ("strain" not in changes and batch.get("strainId")):
        strain = strains.get(str(batch.get("strainId")))
        if not strain:
            raise APIError(422, "validation_error", "Choose an existing donor strain")
        if "strain" in changes and _strain_code(changes["strain"]).casefold() != strain["code"].casefold():
            raise APIError(422, "validation_error", "strain and strainId disagree")
    else:
        # Older clients create a batch and its strain together. Both writes share one transaction and audit.
        code = _strain_code(batch.get("strain"))
        strain = next((row for row in strains.values() if row["code"].casefold() == code.casefold()), None)
        if strain is None:
            now = iso_now()
            strain = {"id": uuid7(), "code": code, "active": True, "createdAt": now, "updatedAt": now}
            strains[strain["id"]] = strain
            audit(state, request.state.write_context, "INSERT", "donor-strains", strain["id"], None, strain)
    if not strain["active"] and batch.get("active", True):
        raise APIError(422, "validation_error", "The donor strain is inactive")
    batch.update(strainId=strain["id"], strain=strain["code"])


def _validate_strain(state: State, item: dict[str, Any], current_id: str) -> None:
    code = _strain_code(item.get("code"))
    if not current_id:
        return
    current = state.entities["donor-strains"][current_id]
    for batch in state.entities["donor-cell-lines"].values():
        if batch.get("strainId") != current_id:
            continue
        if code != current["code"]:
            raise APIError(409, "conflict", "Cannot rename a strain linked to donor batches")
        if not item["active"] and batch.get("active", True):
            raise APIError(409, "conflict", "Deactivate active donor batches before deactivating their strain")


def _validate_batch(state: State, item: dict[str, Any], current_id: str) -> None:
    batches = state.entities["donor-cell-lines"]
    old = batches.get(current_id, {})
    if item.get("preparation") not in ("DISSOCIATED", "CHUNKS", "UNKNOWN"):
        raise APIError(422, "validation_error", "preparation must be DISSOCIATED, CHUNKS, or UNKNOWN")
    # Pre-000011 rows may have lost their preservation value. Allow unrelated edits.
    missing = old and old.get("preservation") is None and item.get("preservation") is None
    if not missing and item.get("preservation") not in ("FRESH", "CRYOPRESERVED", "UNKNOWN"):
        raise APIError(422, "validation_error", "preservation must be FRESH, CRYOPRESERVED, or UNKNOWN")
    for field, limit in (("sampleInfo", 1000), ("batchCode", 100)):
        value = item.get(field)
        if value is not None and (not isinstance(value, str) or len(value) > limit):
            raise APIError(422, "validation_error", f"{field} is invalid (maximum {limit} characters)")

    def code(batch: dict[str, Any]) -> str:
        return (batch.get("batchCode") or "").strip().casefold()

    # Older sites may have reused a code. Permit edits, but never introduce a new ambiguous mapping.
    named = code(item)
    changed = named != code(old) or (old.get("active") is False and item["active"])
    for batch_id, other in batches.items():
        if batch_id == current_id or code(other) != named:
            continue
        same_group = other.get("strainId") == item["strainId"] and other["preparation"] == item["preparation"]
        if same_group or (named and changed):
            raise APIError(409, "conflict", "This donor batch is already registered")


def _validate(state: State, resource: str, item: dict[str, Any], current_id: str = "") -> None:
    spec = MASTER[resource]
    if resource in {"donor-strains", "donor-cell-lines", *EGG_CLASSES, *EGG_LOTS} and not isinstance(
        item.get("active", True), bool
    ):
        raise APIError(422, "validation_error", "active must be a boolean")
    if resource in EGG_CLASSES:
        _validate_egg_class(state, resource, item, current_id)
    if resource == "donor-strains":
        _validate_strain(state, item, current_id)
    if resource == "sites" and item.get("timeZone") is not None:
        zone = item["timeZone"]
        if not isinstance(zone, str) or len(zone) > 64 or not zone.strip():
            raise APIError(422, "validation_error", "timeZone must be an IANA time zone")
        try:
            ZoneInfo(zone)
        except ZoneInfoNotFoundError as error:
            raise APIError(422, "validation_error", "timeZone is not a recognized IANA time zone") from error
    if resource == "experiment-groups":
        for field, limit in (("code", 50), ("name", 200), ("description", 2000)):
            value = item.get(field)
            if field == "description" and value is None:
                continue
            if not isinstance(value, str) or len(value) > limit or (field != "description" and not value.strip()):
                raise APIError(422, "validation_error", f"{field} is invalid (maximum {limit} characters)")
    if resource == "donor-cell-lines":
        _validate_batch(state, item, current_id)
        return
    missing = next((field for field in spec["required"] if not str(item.get(field, "")).strip()), None)
    if missing:
        raise APIError(422, "validation_error", f"ต้องระบุ {missing}")
    if resource == "recipient-egg-lots" and len(str(item.get("donorFishCode") or "")) > 150:
        raise APIError(422, "validation_error", "donorFishCode ยาวเกินกำหนด")
    if resource == "treatment-groups" and item.get("armType") not in {"SCNT", "NATURAL_BREEDING", "IVF"}:
        raise APIError(422, "validation_error", "armType ไม่ถูกต้อง")
    for field, referenced in spec.get("references", {}).items():
        if value := item.get(field):
            target = state.entities[referenced].get(str(value))
            if not target or target.get("active") is False:
                raise APIError(422, "validation_error", f"{field} references an inactive or missing {referenced}")
    unique = spec["unique"]
    for item_id, existing in state.entities[resource].items():
        if item_id == current_id:
            continue
        if existing.get("active") is False and resource not in {
            "experiment-groups",
            "donor-strains",
            *EGG_CLASSES,
            *EGG_LOTS,
        }:
            continue
        if all(
            str(existing.get(field, "")).strip().casefold() == str(item.get(field, "")).strip().casefold()
            for field in unique
        ):
            raise APIError(409, "conflict", "ข้อมูลซ้ำกับรายการที่มีอยู่แล้ว")


def build_master_router(store: Store) -> APIRouter:
    router = APIRouter(prefix="/api/v1")
    for resource in MASTER:

        def handlers(current_resource: str):
            def list_endpoint(
                state: ReadState,
                includeInactive: bool = Query(False),
                cursor: str | None = None,
                limit: int = Query(100, ge=1, le=500),
            ) -> dict[str, Any]:
                items = [
                    copy.deepcopy(item)
                    for item in state.entities[current_resource].values()
                    if includeInactive or item.get("active") is not False
                ]
                items.sort(
                    key=lambda item: (
                        str(item.get("code", item.get("name", item.get("id", "")))).casefold(),
                        item["id"],
                    )
                )
                try:
                    offset = max(int(cursor or 0), 0)
                except ValueError as error:
                    raise APIError(400, "invalid_query", "cursor is invalid") from error
                end = min(offset + limit, len(items))
                return {"items": items[offset:end], "nextCursor": str(end) if end < len(items) else None}

            async def create_endpoint(request: Request, body: dict[str, Any]):
                body = normalize(body)

                def operation(state: State):
                    now, item_id = iso_now(), str(body.get("id") or uuid7())
                    item = {**body, "id": item_id, "active": True, "createdAt": now, "updatedAt": now}
                    if item_id in state.entities[current_resource]:
                        raise APIError(409, "conflict", "This ID is already registered")
                    if current_resource == "donor-cell-lines":
                        _link_strain(state, request, item, body)
                    elif current_resource in EGG_LOTS:
                        _link_egg_class(state, current_resource, item, body)
                    _validate(state, current_resource, item)
                    state.entities[current_resource][item_id] = item
                    audit(state, request.state.write_context, "INSERT", current_resource, item_id, None, item)
                    return 201, item

                return store.execute_mutation(request, body, operation)

            async def update_endpoint(id: str, request: Request, body: dict[str, Any]):
                item_id = id
                body = normalize(body)

                def operation(state: State):
                    current = state.entities[current_resource].get(item_id)
                    if not current:
                        raise APIError(404, "not_found", "ไม่พบรายการที่ร้องขอ")
                    old = copy.deepcopy(current)
                    updated = {
                        **current,
                        **{key: value for key, value in body.items() if key != "id"},
                        "updatedAt": iso_now(),
                    }
                    if current_resource == "donor-cell-lines":
                        _link_strain(state, request, updated, body)
                    elif current_resource in EGG_LOTS:
                        _link_egg_class(state, current_resource, updated, body)
                    if body.get("active") is False:
                        updated["deletedAt"] = iso_now()
                    elif body.get("active") is True and current_resource in {
                        *EGG_CLASSES,
                        *EGG_LOTS,
                        "experiment-groups",
                        "donor-strains",
                        "donor-cell-lines",
                    }:
                        updated["deletedAt"] = None
                    _validate(state, current_resource, updated, item_id)
                    state.entities[current_resource][item_id] = updated
                    audit(state, request.state.write_context, "UPDATE", current_resource, item_id, old, updated)
                    return 200, updated

                return store.execute_mutation(request, body, operation)

            return list_endpoint, create_endpoint, update_endpoint

        list_items, create_item, update_item = handlers(resource)

        router.add_api_route(f"/{resource}", list_items, methods=["GET"], name=f"list-{resource}")
        router.add_api_route(f"/{resource}", create_item, methods=["POST"], name=f"create-{resource}")
        router.add_api_route(f"/{resource}/{{id}}", update_item, methods=["PATCH"], name=f"update-{resource}")
    return router
