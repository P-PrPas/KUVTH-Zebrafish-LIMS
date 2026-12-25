from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, text

from chronofish.app import create_app
from chronofish.config import Config
from chronofish.domain.state import State
from chronofish.services.mail import RecordingMailer
from chronofish.store import MemoryStore, Store


def read_all(store: Store) -> State:
    """Everything the store holds, still usable after its snapshot has closed."""
    with store.snapshot() as state:
        for rows in (*state.entities.values(), state.observations, state.fish_observations):
            len(rows)
        return state


# Set to a PostgreSQL server URL to run the API tests against real SQL, each test on its own database.
API_TEST_SERVER = os.getenv("CHRONOFISH_API_TEST_SERVER", "")
memory_only = pytest.mark.skipif(bool(API_TEST_SERVER), reason="reaches into the memory store")


def _config(driver: str, url: str) -> Config:
    migrations = Path(__file__).resolve().parents[1] / "db" / "migrations" / "postgres"
    return Config(8080, "test", driver, url, (), (), migrations, 10, 5, session_cookie_secure=False)


@pytest.fixture(scope="session")
def migrated_database() -> Iterator[tuple[Engine, str]]:
    from chronofish.store.sql import SQLStore

    server = create_engine(f"{API_TEST_SERVER}/postgres", isolation_level="AUTOCOMMIT")
    template = f"api_template_{uuid4().hex}"
    with server.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {template}"))
    SQLStore(_config("postgres", f"{API_TEST_SERVER}/{template}")).close()
    yield server, template
    with server.connect() as connection:
        connection.execute(text(f"DROP DATABASE {template}"))
    server.dispose()


@pytest.fixture
def store(request: pytest.FixtureRequest) -> Iterator[Store]:
    if not API_TEST_SERVER:
        yield MemoryStore()
        return
    from chronofish.store.sql import SQLStore

    server, template = request.getfixturevalue("migrated_database")
    name = f"api_{uuid4().hex}"
    with server.connect() as connection:
        connection.execute(text(f"CREATE DATABASE {name} TEMPLATE {template}"))
    store = SQLStore(_config("postgres", f"{API_TEST_SERVER}/{name}"))
    yield store
    store.close()
    with server.connect() as connection:
        connection.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))


@pytest.fixture
def client(store: Store) -> TestClient:
    config = Config(
        8080,
        "test",
        "memory",
        "",
        (),
        (),
        Path("."),
        10,
        5,
        session_cookie_secure=False,
        app_base_url="http://testserver",
        bootstrap_admin_email="peerapas.c@ku.th",
    )
    mailer = RecordingMailer()
    with TestClient(create_app(config, store, mailer)) as test_client:
        requested = test_client.post("/api/v1/auth/request-code", json={"email": "peerapas.c@ku.th"})
        assert requested.status_code == 202, requested.text
        code = re.search(r"\b\d{6}\b", mailer.messages[-1][2])
        assert code is not None
        verified = test_client.post(
            "/api/v1/auth/verify-code",
            headers={"X-Device-Id": "pytest-device"},
            json={"password": "correct horse battery staple", "email": "peerapas.c@ku.th", "code": code.group()},
        )
        assert verified.status_code == 200, verified.text
        test_client.app.state.rate_limit_hits.clear()
        yield test_client


@pytest.fixture
def write_headers(client: TestClient) -> dict[str, str]:
    actor_id = client.get("/api/v1/auth/me").json()["user"]["id"]
    return {
        "X-Operator-Id": "00000000-0000-7000-8000-000000000001",
        "X-Device-Id": "pytest",
        "X-Idempotency-Key": "01900000-0000-7000-8000-000000000099",
        "X-Actor-User-Id": actor_id,
    }


@pytest.fixture
def unique_key() -> Callable[[], str]:
    number = 1_000

    def next_key() -> str:
        nonlocal number
        number += 1
        return f"01900000-0000-7000-8000-{number:012d}"

    return next_key


@pytest.fixture
def master_data(client: TestClient, write_headers: dict[str, str], unique_key: Callable[[], str]) -> dict[str, Any]:
    def create(path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = client.post(path, headers={**write_headers, "X-Idempotency-Key": unique_key()}, json=body)
        assert response.status_code == 201, response.text
        return response.json()

    site = create("/api/v1/sites", {"code": "KU", "name": "KU Lab"})
    donor = create(
        "/api/v1/donor-cell-lines", {"strain": "AB", "preparation": "CHUNKS", "preservation": "CRYOPRESERVED"}
    )
    treatment = create("/api/v1/treatment-groups", {"code": "SCNT", "armType": "SCNT"})
    return {
        "site": site,
        "operator": store_operator(client),
        "donor": donor,
        "treatment": treatment,
        "fish_box": create("/api/v1/fish-boxes", {"boxCode": "A-01", "siteId": site["id"]}),
        "recipient_egg_lot": create("/api/v1/recipient-egg-lots", {"breed": "AB", "label": "REC-1"}),
        "csof_lot": create("/api/v1/csof-lots", {"lotCode": "CSOF-1"}),
    }


def store_operator(client: TestClient) -> dict[str, Any]:
    return client.get("/api/v1/operators").json()["items"][0]


@pytest.fixture
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> datetime:
    value = datetime(2026, 9, 2, 12, tzinfo=UTC)
    from chronofish.api.routes import fish, observations
    from chronofish.runtime import values

    monkeypatch.setattr(values, "utc_now", lambda: value)
    monkeypatch.setattr(observations, "utc_now", lambda: value)
    monkeypatch.setattr(fish, "utc_now", lambda: value)
    return value
