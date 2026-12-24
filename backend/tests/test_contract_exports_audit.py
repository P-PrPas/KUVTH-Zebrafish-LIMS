from __future__ import annotations

import csv
import re
from datetime import datetime
from io import BytesIO, StringIO
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

import yaml
from conftest import memory_only
from test_experiments import headers
from test_fish import BANGKOK
from test_observations import setup_embryo

from chronofish.reporting.xlsx import build_xlsx
from chronofish.runtime.mutations import WRITE_KINDS


def worksheet_rows(xml: bytes) -> list[list[str]]:
    root = ElementTree.fromstring(xml)
    namespace = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    return [
        [
            (
                cell.findtext(".//x:t", default="", namespaces=namespace)
                if cell.get("t") == "inlineStr"
                else cell.findtext("x:v", default="", namespaces=namespace)
            )
            for cell in row.findall("x:c", namespace)
        ]
        for row in root.findall(".//x:row", namespace)
    ]


def test_fastapi_registers_every_openapi_operation(client):
    document = yaml.safe_load((Path(__file__).parents[2] / "api" / "openapi.yaml").read_text(encoding="utf-8"))
    expected = {
        (method.upper(), re.sub(r"\{[^/]+\}", "{}", f"/api/v1{path}"))
        for path, operations in document["paths"].items()
        for method in operations
        if method in {"get", "post", "put", "patch", "delete"}
    }
    actual = {
        (method, re.sub(r"\{[^/]+\}", "{}", route.path))
        for route in client.app.routes
        for method in getattr(route, "methods", set())
        if method in {"GET", "POST", "PUT", "PATCH", "DELETE"}
    }
    assert expected <= actual
    assert len(expected) == 131


def test_declared_write_kinds_match_the_openapi_contract():
    document = yaml.safe_load((Path(__file__).parents[2] / "api" / "openapi.yaml").read_text(encoding="utf-8"))
    shared = document["components"]["parameters"]

    def declared_headers(parameters):
        return {(shared[p["$ref"].rsplit("/", 1)[-1]] if "$ref" in p else p)["name"] for p in parameters or []}

    operations = {
        f"{method.upper()} {re.sub(r'{[^/]+}', '{}', path)}": declared_headers(item.get("parameters"))
        | declared_headers(op.get("parameters"))
        for path, item in document["paths"].items()
        for method, op in item.items()
        if method in {"post", "put", "patch", "delete"}
    }
    assert set(WRITE_KINDS) <= set(operations)
    for operation, declared in operations.items():
        kind = WRITE_KINDS.get(operation)
        assert (kind in {"operator", "operator_bootstrap"}) == ("X-Operator-Id" in declared), operation
        if kind == "account":
            assert "X-Idempotency-Key" in declared, operation


def test_r_export_has_stable_30_column_shape(client):
    response = client.get("/api/v1/exports/r-table")
    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="kuvth-zebrafish-lims-r-table.csv"'
    header = next(csv.reader(StringIO(response.content.decode("utf-8-sig"))))
    assert header[:4] == ["Sites", "Strain", "Replicate", "Strain_Rep"]
    assert len(header) == 30


@memory_only
def test_excel_export_is_read_only_valid_13_sheet_xlsx(client, store, write_headers):
    batch, lot, _embryo, _activated = setup_embryo(client, write_headers)
    manual = client.post(
        "/api/v1/fish",
        headers=headers(write_headers, 450),
        json={
            "fishCode": "manual-export",
            "dob": datetime.now(BANGKOK).date().isoformat(),
            "donorCellLineId": lot["donorCellLineId"],
            "recipientEggLotId": batch["recipientEggLotId"],
            "healthStatus": "WEAK",
        },
    )
    assert manual.status_code == 201, manual.text
    fish_observation = client.post(
        "/api/v1/observations/fish",
        headers=headers(write_headers, 451),
        json={
            "observations": [
                {
                    "sickNote": "Not eating",
                    "clientUuid": "01900000-0000-7000-8000-000000000451",
                    "cloneFishId": manual.json()["id"],
                    "observedOn": datetime.now(BANGKOK).date().isoformat(),
                    "outcome": "ALIVE",
                    "condition": "NORMAL",
                    "healthStatus": "SICK",
                }
            ]
        },
    )
    assert fish_observation.status_code == 200, fish_observation.text
    with store.lock:
        group_id = "export-group"
        store.state.entities["experiment-groups"][group_id] = {"id": group_id, "name": "Export Group"}
        store.state.entities["batches"][batch["id"]]["experimentGroupId"] = group_id
        store.state.entities["injection-lots"][lot["id"]].update(
            {"nEggs": 4, "nManipulated": 3, "enuStartAt": "2026-09-01T10:00:00Z", "enuFinishAt": "2026-09-01T11:00:00Z"}
        )
        store.state.entities["donor-cell-lines"][lot["donorCellLineId"]].update(
            {"preservation": "CRYOPRESERVED", "sampleInfo": "Cryovial A"}
        )
        store.state.entities["recipient-egg-lots"][batch["recipientEggLotId"]]["donorFishCode"] = "EGG-DONOR-1"
    idempotency_before_export = set(store.idempotency)

    response = client.post("/api/v1/exports/excel", headers=write_headers, json={"filters": {}})
    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="kuvth-zebrafish-lims-export.xlsx"'
    assert set(store.idempotency) == idempotency_before_export
    with ZipFile(BytesIO(response.content)) as archive:
        worksheet_names = [name for name in archive.namelist() if name.startswith("xl/worksheets/sheet")]
        workbook = archive.read("xl/workbook.xml").decode()
        metadata = archive.read("xl/worksheets/sheet1.xml").decode()
        batch_sheet = archive.read("xl/worksheets/sheet2.xml").decode()
        batch_rows = worksheet_rows(archive.read("xl/worksheets/sheet2.xml"))
        embryo_observations = worksheet_rows(archive.read("xl/worksheets/sheet3.xml"))
        fish_register = worksheet_rows(archive.read("xl/worksheets/sheet7.xml"))
        fish_observations = worksheet_rows(archive.read("xl/worksheets/sheet8.xml"))
        embryo_matrix = archive.read("xl/worksheets/sheet4.xml").decode()
        stage_counts = archive.read("xl/worksheets/sheet5.xml").decode()
        summary = worksheet_rows(archive.read("xl/worksheets/sheet11.xml"))
        r_table = archive.read("xl/worksheets/sheet12.xml").decode()
        timing = worksheet_rows(archive.read("xl/worksheets/sheet13.xml"))
    assert embryo_observations[0] == [
        "embryo_code",
        "batch_code",
        "lot_no",
        "well_position",
        "stage_code",
        "stage_order",
        "stage_label",
        "observed_at",
        "hpa_actual",
        "hpa_expected",
        "deviation_h",
        "deviation_pct",
        "outcome",
        "condition",
        "operator",
        "is_backdated",
        "notes",
        "effective_condition",
    ]
    assert fish_register[0] == [
        "fish_code",
        "running_no",
        "dob",
        "strain",
        "donor_batch_code",
        "site",
        "fish_box",
        "status",
        "condition",
        "health_status",
        "first_abnormal_on",
        "first_abnormal_age_days",
        "sex",
        "fin_clipped",
        "exit_date",
        "exit_reason",
        "age_days_current",
        "embryo_code",
        "remarks",
        "sick_note",
        "is_disabled",
    ]
    assert fish_observations[0] == [
        "fish_code",
        "observed_on",
        "age_days",
        "outcome",
        "condition",
        "health_status",
        "operator",
        "is_backdated",
        "notes",
        "sick_note",
        "is_disabled",
        "effective_condition",
    ]
    assert len(worksheet_names) == 13
    assert re.findall(r'<sheet name="([^"]+)"', workbook) == [
        "00_Metadata",
        "01_Batches",
        "02_Embryo_Observations",
        "03_Embryo_Matrix",
        "04_Stage_Counts",
        "05_Timing_Deviation",
        "06_Fish_Register",
        "07_Fish_Observations",
        "08_Fish_Matrix",
        "10_Specimens",
        "11_Summary",
        "12_R_Analysis_Table",
        "13_Stage_Timing_Reference",
    ]
    assert "00_Metadata" in workbook
    assert "13_Stage_Timing_Reference" in workbook
    assert "effective_condition_basis" in metadata
    assert "not a historical as-of value" in metadata
    assert "system_version" in metadata
    assert "timing_profile_version" in metadata
    assert "row_count.12_R_Analysis_Table" in metadata
    assert "row_count.00_Metadata" in metadata
    assert "mergeCells" not in workbook + metadata + batch_sheet + embryo_matrix + stage_counts + r_table
    assert '<row r="2">' in batch_sheet
    assert '<row r="2">' in embryo_matrix
    assert '<row r="2">' in r_table
    assert re.search(r'<c r="E2"><v>\d+</v></c>', stage_counts)
    assert re.search(r'<c r="E2"><v>\d+</v></c>', r_table)
    assert "n_eggs" not in summary[0]
    assert summary[1][5] == "0"
    batch_columns = {name: index for index, name in enumerate(batch_rows[0])}
    for column in (
        "experiment_group_id",
        "experiment_group",
        "recipient_donor_fish_code",
        "donor_preservation",
        "donor_sample_info",
        "n_manipulated",
        "pick_up_at",
        "finished_inject_at",
    ):
        assert column in batch_columns
    assert batch_rows[1][batch_columns["experiment_group"]] == "Export Group"
    assert batch_rows[1][batch_columns["recipient_donor_fish_code"]] == "EGG-DONOR-1"
    assert batch_rows[1][batch_columns["donor_preservation"]] == "CRYOPRESERVED"
    assert batch_rows[1][batch_columns["donor_sample_info"]] == "Cryovial A"
    assert batch_rows[1][batch_columns["n_manipulated"]] == "3"
    assert batch_rows[1][batch_columns["pick_up_at"]] == "2026-09-01T10:00:00Z"
    assert batch_rows[1][batch_columns["finished_inject_at"]] == "2026-09-01T11:00:00Z"
    fish_columns = {name: index for index, name in enumerate(fish_register[0])}
    observation_columns = {name: index for index, name in enumerate(fish_observations[0])}
    assert fish_register[1][fish_columns["health_status"]] == "SICK"
    assert fish_observations[1][observation_columns["health_status"]] == "SICK"
    assert timing[0] == [
        "stage_order",
        "stage_code",
        "stage_label",
        "expected_hpa",
        "phase",
        "stage_scope",
        "profile_version",
        "reference_temp_c",
        "source_note",
    ]


def test_excel_export_can_select_flat_sheets(client, write_headers, monkeypatch):
    def fail_if_called(*_args):
        raise AssertionError("unselected fish sheets were built")

    monkeypatch.setattr("chronofish.api.routes.exports._fish_rows", fail_if_called)
    headers = {**write_headers, "X-Idempotency-Key": "01900000-0000-7000-8000-000000000299"}
    response = client.post(
        "/api/v1/exports/excel",
        headers=headers,
        json={"filters": {}, "sheets": ["00_Metadata", "12_R_Analysis_Table"]},
    )
    assert response.status_code == 200
    with ZipFile(BytesIO(response.content)) as archive:
        workbook = archive.read("xl/workbook.xml").decode()
        metadata = archive.read("xl/worksheets/sheet1.xml").decode()
    assert re.findall(r'<sheet name="([^"]+)"', workbook) == ["00_Metadata", "12_R_Analysis_Table"]
    assert "row_count.12_R_Analysis_Table" in metadata


def test_excel_export_rejects_unknown_analytics_filters(client, write_headers):
    response = client.post("/api/v1/exports/excel", headers=write_headers, json={"filters": {"status": "DEAD"}})
    assert response.status_code == 422


def test_xlsx_removes_invalid_xml_characters():
    workbook = build_xlsx([("Safe", ["notes"], [["copied\x0btext"]])])
    with ZipFile(BytesIO(workbook)) as archive:
        rows = worksheet_rows(archive.read("xl/worksheets/sheet1.xml"))
    assert rows == [["notes"], ["copiedtext"]]


def test_audit_filters_and_uses_opaque_cursor(client, write_headers):
    for index in range(3):
        headers = {**write_headers, "X-Idempotency-Key": f"01900000-0000-7000-8000-{index + 200:012d}"}
        assert (
            client.post(
                "/api/v1/sites", headers=headers, json={"code": f"S{index}", "name": f"Site {index}"}
            ).status_code
            == 201
        )
    first = client.get("/api/v1/audit-log?table=sites&limit=2").json()
    assert len(first["items"]) == 2
    assert first["nextCursor"]
    second = client.get(f"/api/v1/audit-log?table=sites&limit=2&cursor={first['nextCursor']}").json()
    assert len(second["items"]) == 1
    assert {item["id"] for item in first["items"]}.isdisjoint(item["id"] for item in second["items"])


def test_audit_entries_expose_complete_change_context(client, write_headers):
    created = client.post("/api/v1/sites", headers=write_headers, json={"code": "AUDIT", "name": "Audit lab"}).json()
    update_headers = {**write_headers, "X-Idempotency-Key": "01900000-0000-7000-8000-000000000201"}
    updated = client.patch(f"/api/v1/sites/{created['id']}", headers=update_headers, json={"name": "Updated lab"})
    assert updated.status_code == 200

    items = client.get(f"/api/v1/audit-log?recordId={created['id']}").json()["items"]
    assert [item["action"] for item in items] == ["UPDATE", "INSERT"]
    for item in items:
        assert item["operatorId"] == write_headers["X-Operator-Id"]
        assert item["deviceId"] == write_headers["X-Device-Id"]
        assert item["occurredAt"].endswith("Z")
        assert "oldValues" in item and "newValues" in item
    assert items[0]["oldValues"]["name"] == "Audit lab"
    assert items[0]["newValues"]["name"] == "Updated lab"


def test_audit_rejects_malformed_cursor_without_server_error(client):
    response = client.get("/api/v1/audit-log?cursor=not-a-valid-cursor")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_query"


def test_audit_rejects_malformed_uuid_filters(client):
    response = client.get("/api/v1/audit-log?recordId=not-a-uuid&operatorId=also-not-a-uuid")

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_query"
