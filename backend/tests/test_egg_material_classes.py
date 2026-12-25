from __future__ import annotations

import pytest


@pytest.mark.parametrize(
    "classes,lots,field,code,lot",
    [
        ("recipient-egg-breeds", "recipient-egg-lots", "breedId", "TAB Taiwan", {"label": "E1_2025-09-30"}),
        ("egg-holding-media", "csof-lots", "mediumId", "CSOF", {"lotCode": "CSOF 2024-19"}),
    ],
)
def test_classes_are_separate_from_lots(client, write_headers, unique_key, classes, lots, field, code, lot):
    def write(resource, body, expected, key=None):
        path = f"/api/v1/{resource}"
        headers = {**write_headers, "X-Idempotency-Key": unique_key()}
        if key:
            response = client.patch(f"{path}/{key}", headers=headers, json=body)
        else:
            response = client.post(path, headers=headers, json=body)
        assert response.status_code == expected, response.text
        return response.json()

    entry = write(classes, {"code": code}, 201)
    key = entry["id"]
    write(classes, {"code": code.lower()}, 409)
    assert not client.get(f"/api/v1/{lots}").json()["items"]
    write(lots, {field: "missing", **lot}, 422)
    if field == "breedId":
        write(lots, {field: key, **lot, "breed": "Long Fin"}, 422)
    linked = write(lots, {field: key, **lot}, 201)
    saved = client.get(f"/api/v1/{lots}").json()["items"][0]
    assert saved[field] == key
    if field == "breedId":
        assert saved["breed"] == code
    assert [row["code"] for row in client.get(f"/api/v1/{classes}").json()["items"]] == [code]
    write(classes, {"code": "Other"}, 409, key)
    write(classes, {"active": False}, 409, key)
    write(lots, {"active": False}, 200, linked["id"])
    write(classes, {"active": False}, 200, key)
    write(lots, {"active": True}, 422, linked["id"])
    write(classes, {"active": True}, 200, key)
    write(lots, {"active": True}, 200, linked["id"])
