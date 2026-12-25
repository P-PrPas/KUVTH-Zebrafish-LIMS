from __future__ import annotations

import pytest


@pytest.fixture
def write(client, write_headers, unique_key):
    def submit(resource, data, status=201, item_id=None):
        path = "/api/v1/" + resource
        headers = {**write_headers, "X-Idempotency-Key": unique_key()}
        if item_id:
            result = client.patch(f"{path}/{item_id}", headers=headers, json=data)
        else:
            result = client.post(path, headers=headers, json=data)
        assert result.status_code == status, result.text
        return result.json()

    return submit


BATCH = {"preparation": "CHUNKS", "preservation": "FRESH"}


def test_strain_catalog_keeps_distinct_batches_and_legacy_codes(client, write):
    first = write("donor-cell-lines", {**BATCH, "strain": " AB ", "batchCode": "abc"})
    strain = client.get("/api/v1/donor-strains").json()["items"][0]
    second = write("donor-cell-lines", {**BATCH, "strainId": strain["id"], "batchCode": "def"})
    third = write("donor-cell-lines", {**BATCH, "strain": "ab"})
    assert first["strainId"] == second["strainId"] == third["strainId"] == strain["id"]
    assert first["strain"] == second["strain"] == third["strain"] == "AB"
    write("donor-strains", {"code": "ab"}, 409)
    write("donor-cell-lines", {**BATCH, "strain": "TU", "batchCode": " ABC "}, 409)
    write("donor-cell-lines", {**BATCH, "strain": "AB", "batchCode": None}, 409)
    write("donor-cell-lines", {**BATCH, "strainId": strain["id"], "strain": "TU"}, 422)
    write("donor-cell-lines", {**BATCH, "strainId": "missing"}, 422)
    write("donor-cell-lines", {**BATCH, "strain": "XX", "preparation": "bad"}, 422)
    assert client.get("/api/v1/donor-strains").json()["items"] == [strain]
    assert len(client.get("/api/v1/donor-cell-lines").json()["items"]) == 3


def test_strain_changes_respect_batch_links_and_inactive_codes(client, write):
    ab = write("donor-strains", {"code": "AB"})["id"]
    tu = write("donor-strains", {"code": "TU"})["id"]
    batch = write("donor-cell-lines", {**BATCH, "strainId": ab})["id"]
    write("donor-strains", {"code": "ABC"}, 409, ab)
    write("donor-strains", {"active": False}, 409, ab)
    assert write("donor-cell-lines", {"strainId": tu}, 200, batch)["strain"] == "TU"
    assert write("donor-cell-lines", {"strain": "ab"}, 200, batch)["strainId"] == ab
    write("donor-cell-lines", {"active": False}, 200, batch)
    write("donor-strains", {"active": False}, 200, ab)
    write("donor-strains", {"code": "AB"}, 409)
    write("donor-cell-lines", {**BATCH, "strain": "AB", "batchCode": "extra"}, 422)
    write("donor-cell-lines", {"active": True}, 422, batch)
    assert [s["code"] for s in client.get("/api/v1/donor-strains").json()["items"]] == ["TU"]
    assert not write("donor-strains", {"active": True}, 200, ab).get("deletedAt")
    assert not write("donor-cell-lines", {"active": True}, 200, batch).get("deletedAt")
    assert write("donor-strains", {"code": "TU2"}, 200, tu)["code"] == "TU2"


@pytest.mark.parametrize("code", [None, 1, " ", "x" * 51])
def test_invalid_strain_code(write, code):
    write("donor-strains", {"code": code}, 422)
