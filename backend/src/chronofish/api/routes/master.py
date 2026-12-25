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
    "donor-cell-lines": {
        "required": ("strain", "preparation", "preservation"),
        "unique": ("strain", "preparation", "batchCode"),
    },
    "recipient-egg-lots": {"required": ("breed", "label"), "unique": ("label",)},
    "csof-lots": {"required": ("lotCode",), "unique": ("lotCode",)},
    "treatment-groups": {"required": ("code", "armType"), "unique": ("code",)},
    "fish-boxes": {"required": ("boxCode",), "unique": ("boxCode",), "references": {"siteId": "sites"}},
}


def _validate(state: State, resource: str, item: dict[str, Any], current_id: str = "") -> None:
    spec = MASTER[resource]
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
    # Keep unrelated patches possible for pre-000011 rows; their lost value cannot be inferred safely.
    legacy_missing_preservation = (
        resource == "donor-cell-lines"
        and bool(current_id)
        and state.entities[resource].get(current_id, {}).get("preservation") is None
        and item.get("preservation") is None
    )
    missing = next((field for field in spec["required"] if not str(item.get(field, "")).strip()), None)
    if missing and not (legacy_missing_preservation and missing == "preservation"):
        raise APIError(422, "validation_error", f"ต้องระบุ {missing}")
    if resource == "donor-cell-lines" and item.get("preparation") not in {"DISSOCIATED", "CHUNKS", "UNKNOWN"}:
        raise APIError(422, "validation_error", "preparation must be DISSOCIATED, CHUNKS, or UNKNOWN")
    if resource == "donor-cell-lines" and item.get("preservation") not in {"FRESH", "CRYOPRESERVED", "UNKNOWN"}:
        if not legacy_missing_preservation:
            raise APIError(422, "validation_error", "preservation must be FRESH, CRYOPRESERVED, or UNKNOWN")
    if resource == "donor-cell-lines" and any(
        len(str(item.get(field) or "")) > limit for field, limit in (("sampleInfo", 1000), ("batchCode", 100))
    ):
        raise APIError(422, "validation_error", "sampleInfo หรือ batchCode ยาวเกินกำหนด")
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
        if item_id == current_id or (existing.get("active") is False and resource != "experiment-groups"):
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
                    _validate(state, current_resource, body)
                    now, item_id = iso_now(), str(body.get("id") or uuid7())
                    item = {**body, "id": item_id, "active": True, "createdAt": now, "updatedAt": now}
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
                    if body.get("active") is False:
                        updated["deletedAt"] = iso_now()
                    elif current_resource == "experiment-groups" and body.get("active") is True:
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
