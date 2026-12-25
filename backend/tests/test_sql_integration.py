from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from conftest import read_all
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from chronofish.app import create_app
from chronofish.config import Config
from chronofish.domain.state import DEMO_OPERATOR_ID, PROTOCOL_ID
from chronofish.runtime.values import uuid7
from chronofish.services.mail import RecordingMailer
from chronofish.store.auth import AuthRepository
from chronofish.store.database import create_database_engine
from chronofish.store.migrations import _execute_script, migrate
from chronofish.store.sql import SQLStore

DRIVER = os.getenv("CHRONOFISH_TEST_DATABASE_DRIVER")
DATABASE_URL = os.getenv("CHRONOFISH_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DRIVER or not DATABASE_URL, reason="integration database is not configured")


_actor_id: str | None = None
_bootstrap_email: str | None = None


def test_sql_guest_password_persists_roles_lockout_and_reset():
    bootstrap_email = f"sql-admin-{uuid7()}@ku.th"
    config = _config(bootstrap_email)
    store = SQLStore(config)
    admin = _client(store, bootstrap_email)
    guest = TestClient(admin.app)
    email = f"sql-guest-{uuid7()}@ku.th"
    password = "a secure sql test password"
    headers = {"X-Device-Id": "sql-guest-device"}
    invited = admin.post("/api/v1/auth/admin/users", json={"email": email})
    assert invited.status_code == 201
    assert (
        admin.patch(f"/api/v1/auth/admin/users/{invited.json()['user']['id']}", json={"role": "guest"}).status_code
        == 200
    )
    assert guest.post("/api/v1/auth/register", json={"email": email, "password": password}).status_code == 202
    code = re.search(r"\b\d{6}\b", admin.app.state.auth.mailer.messages[-1][2]).group()
    verified = guest.post(
        "/api/v1/auth/verify-code", headers=headers, json={"email": email, "password": password, "code": code}
    )
    assert verified.status_code == 200, verified.text
    user = verified.json()["user"]
    assert user["role"] == "guest"
    assert guest.get("/api/v1/analytics/guest-dashboard").status_code == 200
    assert guest.get("/api/v1/batches").status_code == 403
    other_store = SQLStore(config)
    other = TestClient(create_app(config, other_store, RecordingMailer()))
    body = {"email": email, "password": password}
    login = other.post("/api/v1/auth/login", headers=headers, json=body)
    assert login.status_code == 200, login.text
    assert "password_hash" not in admin.get("/api/v1/auth/admin/users").text
    for _ in range(5):
        assert (
            other.post(
                "/api/v1/auth/login", headers=headers, json={"email": email, "password": "wrong sql password"}
            ).status_code
            == 401
        )
    assert guest.post("/api/v1/auth/login", headers=headers, json=body).status_code == 401
    with store.engine.connect() as connection:
        assert (
            connection.execute(
                text("SELECT password_locked_until FROM auth_user WHERE id = :id"), {"id": user["id"]}
            ).scalar_one()
            is not None
        )
    with store.engine.begin() as connection:
        connection.execute(
            text("UPDATE auth_user SET password_locked_until = :past WHERE id = :id"),
            {"past": datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1), "id": user["id"]},
        )
        connection.execute(
            text("UPDATE auth_login_challenge SET last_sent_at = :past WHERE email = :email"),
            {"past": datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=2), "email": email},
        )
    assert guest.post("/api/v1/auth/login", headers=headers, json=body).status_code == 200
    body["password"] = "another secure sql password"
    assert guest.post("/api/v1/auth/register", json=body).status_code == 202
    code = re.search(r"\b\d{6}\b", admin.app.state.auth.mailer.messages[-1][2]).group()
    reset = guest.post("/api/v1/auth/verify-code", headers=headers, json={**body, "code": code})
    assert reset.status_code == 200, reset.text
    assert reset.json()["user"]["role"] == "guest"
    assert other.get("/api/v1/auth/me").status_code == 401
    assert other.post("/api/v1/auth/login", headers=headers, json=body).status_code == 200
    assert admin.patch(f"/api/v1/auth/admin/users/{user['id']}", json={"role": "member"}).status_code == 200
    assert other.get("/api/v1/batches").status_code == 200
    assert other.post("/api/v1/auth/login", headers=headers, json=body).status_code == 200
    assert admin.patch(f"/api/v1/auth/admin/users/{user['id']}", json={"role": "guest"}).status_code == 200
    assert other.get("/api/v1/batches").status_code == 403
    guest.close()
    other.close()
    other_store.close()
    admin.close()
    store.close()


def test_sql_operator_request_and_account_update_roll_back_together(monkeypatch):
    from chronofish.runtime.errors import APIError

    email = f"operator-admin-{uuid7()}@ku.th"
    store = SQLStore(_config(email))
    admin = _client(store, email)
    member_email = f"operator-member-{uuid7()}@ku.th"
    assert admin.post("/api/v1/auth/admin/users", json={"email": member_email}).status_code == 201
    member = _client(store, member_email)
    admin_id = admin.get("/api/v1/auth/me").json()["user"]["id"]
    member_id = member.get("/api/v1/auth/me").json()["user"]["id"]

    def headers(actor):
        return {"X-Actor-User-Id": actor, "X-Device-Id": "operator-sql", "X-Idempotency-Key": uuid7()}

    operator = admin.post(
        "/api/v1/operators",
        headers={**headers(admin_id), "X-Operator-Id": DEMO_OPERATOR_ID},
        json={"name": f"SQL requested operator {uuid7()}"},
    )
    assert operator.status_code == 201, operator.text
    created = member.post(
        "/api/v1/corrections",
        headers=headers(member_id),
        json={
            "targetTable": "auth_user",
            "targetId": member_id,
            "fieldName": "operatorId",
            "proposedValue": operator.json()["id"],
            "reason": "Research assignment",
        },
    )
    assert created.status_code == 201, created.text
    request_id = created.json()["id"]
    persist = store.persist_changes

    def failing_persist(connection, before, after):
        persist(connection, before, after)
        raise APIError(409, "injected_failure", "Simulated persistence failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "persist_changes", failing_persist)
        failed = admin.post(
            f"/api/v1/corrections/{request_id}/decide", headers=headers(admin_id), json={"decision": "approve"}
        )
        assert failed.status_code == 409, failed.text
    assert member.get("/api/v1/auth/me").json()["user"]["operatorId"] is None
    assert admin.get(f"/api/v1/corrections/{request_id}").json()["status"] == "pending"
    decided = admin.post(
        f"/api/v1/corrections/{request_id}/decide", headers=headers(admin_id), json={"decision": "approve"}
    )
    assert decided.status_code == 200, decided.text
    assert member.get("/api/v1/auth/me").json()["user"]["operatorId"] == operator.json()["id"]
    assert admin.get(f"/api/v1/corrections/{request_id}").json()["status"] == "approved"
    member.close()
    admin.close()


def _config(bootstrap_email: str) -> Config:
    return Config(
        8080,
        "test",
        str(DRIVER),
        str(DATABASE_URL),
        (),
        (),
        Path(__file__).parents[1] / "db" / "migrations" / str(DRIVER),
        3,
        1,
        bootstrap_admin_email=bootstrap_email,
        session_cookie_secure=False,
    )


def _client(store: SQLStore, bootstrap_email: str | None = None, session_token: str | None = None) -> TestClient:
    global _actor_id, _bootstrap_email
    bootstrap_email = bootstrap_email or f"sql-{uuid7()}@ku.th"
    mailer = RecordingMailer()
    client = TestClient(create_app(_config(bootstrap_email), store, mailer))
    if session_token:
        client.cookies.set("chronofish_session", session_token)
    else:
        requested = client.post("/api/v1/auth/request-code", json={"email": bootstrap_email})
        assert requested.status_code == 202, requested.text
        code = re.search(r"\b\d{6}\b", mailer.messages[-1][2])
        assert code
        verified = client.post(
            "/api/v1/auth/verify-code",
            headers={"X-Device-Id": "pytest-sql"},
            json={"password": "correct horse battery staple", "email": bootstrap_email, "code": code.group()},
        )
        assert verified.status_code == 200, verified.text
    _bootstrap_email = bootstrap_email
    _actor_id = client.app.state.auth.repository.user_by_email(bootstrap_email)["id"]
    return client


def _headers() -> dict[str, str]:
    assert _actor_id, "Create an authenticated SQL test client before building write headers"
    return {
        "X-Operator-Id": DEMO_OPERATOR_ID,
        "X-Device-Id": "pytest-sql",
        "X-Idempotency-Key": uuid7(),
        "X-Actor-User-Id": _actor_id,
    }


@pytest.mark.skipif(DRIVER != "mysql", reason="MySQL rollback syntax and index dependencies")
def test_authentication_migration_rolls_back_on_mysql():
    database_name = f"chronofish_rollback_{uuid4().hex[:12]}"
    root_url = make_url(str(DATABASE_URL))
    admin_engine = create_engine(root_url.set(database="mysql"))
    rollback_config = replace(
        _config("rollback-admin@ku.th"),
        database_url=root_url.set(database=database_name).render_as_string(hide_password=False),
    )
    try:
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(f"CREATE DATABASE {database_name}")
        migrate(rollback_config)
        engine = create_database_engine(rollback_config)
        try:
            with engine.begin() as connection:
                for migration in sorted(rollback_config.migrations_dir.glob("*.down.sql"), reverse=True):
                    if int(migration.name[:6]) >= 12:
                        _execute_script(connection, migration.read_text(encoding="utf-8"))
            with engine.connect() as connection:
                assert connection.execute(text("SHOW TABLES LIKE 'auth_user'")).first() is None
                assert connection.execute(text("SHOW COLUMNS FROM audit_log LIKE 'actor_user_id'")).first() is None
        finally:
            engine.dispose()
    finally:
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {database_name}")
        admin_engine.dispose()


@pytest.mark.parametrize("legacy_passwords", [False, True])
def test_main_v24_upgrade_and_legacy_passwords_are_preserved(legacy_passwords):
    name = f"chronofish_upgrade_{uuid4().hex[:12]}"
    root_url = make_url(str(DATABASE_URL))
    admin_engine = create_engine(
        root_url.set(database="postgres" if DRIVER == "postgres" else "mysql"), isolation_level="AUTOCOMMIT"
    )
    config = replace(
        _config("upgrade@ku.th"), database_url=root_url.set(database=name).render_as_string(hide_password=False)
    )
    engine = None
    try:
        with admin_engine.connect() as connection:
            connection.exec_driver_sql(f"CREATE DATABASE {name}")
        engine = create_database_engine(config)
        with engine.begin() as connection:
            for path in sorted(config.migrations_dir.glob("*.up.sql")):
                if int(path.name[:6]) <= 24:
                    _execute_script(connection, path.read_text(encoding="utf-8"))
            connection.exec_driver_sql(
                "CREATE TABLE schema_migrations (version BIGINT PRIMARY KEY, dirty BOOLEAN NOT NULL)"
            )
            connection.execute(text("INSERT INTO schema_migrations VALUES (24, :dirty)"), {"dirty": False})
            if legacy_passwords:
                # Equivalent to the old branch's version 23, before the schema reached 24.
                script = (config.migrations_dir / "000025_guest_password.up.sql").read_text(encoding="utf-8")
                _execute_script(connection, script)
        repository = AuthRepository(SimpleNamespace(engine=engine), "upgrade-test-secret")
        now = datetime.now(UTC)
        repository.ensure_bootstrap("upgrade@ku.th", now)
        # Seed a pre-password deployment session directly; the current sign-in flow requires v25 columns.
        stored_now = now.replace(tzinfo=None)
        with engine.begin() as connection:
            user_id = connection.execute(text("SELECT id FROM auth_user WHERE email = 'upgrade@ku.th'")).scalar_one()
            connection.execute(
                text("UPDATE auth_user SET verified_at = :now WHERE id = :id"), {"now": stored_now, "id": user_id}
            )
            connection.execute(
                text(
                    "INSERT INTO auth_session "
                    "(id, token_hash, user_id, device_id, created_at, last_seen_at, absolute_expires_at) "
                    "VALUES (:id, 'upgrade-session', :user, 'upgrade-device', :now, :now, :expires)"
                ),
                {"id": uuid7(), "user": user_id, "now": stored_now, "expires": stored_now + timedelta(days=90)},
            )
        legacy_donors = [
            {"id": uuid7(), "strain": "AB", "preparation": "DISSOCIATED"},
            {"id": uuid7(), "strain": " ab ", "preparation": "CHUNKS"},
            {"id": uuid7(), "strain": "TU", "preparation": "DISSOCIATED"},
        ]
        with engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO donor_cell_line "
                    "(id, strain, preparation, batch_code, created_at, updated_at) "
                    "VALUES (:id, :strain, :preparation, 'legacy-batch', :now, :now)"
                ),
                [{**donor, "now": stored_now} for donor in legacy_donors],
            )
        if legacy_passwords:
            with engine.begin() as connection:
                connection.execute(
                    text("UPDATE auth_user SET password_hash = :hash, password_attempts = 3 WHERE email = :email"),
                    {"hash": "existing-credential-must-survive", "email": "upgrade@ku.th"},
                )
        with engine.connect() as connection:
            before = dict(
                connection.execute(text("SELECT * FROM auth_user WHERE email = 'upgrade@ku.th'")).mappings().one()
            )
            session = dict(
                connection.execute(text("SELECT * FROM auth_session WHERE token_hash = 'upgrade-session'"))
                .mappings()
                .one()
            )
            protocols = list(connection.execute(text("SELECT * FROM protocol ORDER BY id")).mappings())
        migrate(config)
        migrate(config)
        with engine.begin() as connection:
            # The DDL itself also tolerates a second application without resetting credentials.
            _execute_script(
                connection, (config.migrations_dir / "000025_guest_password.up.sql").read_text(encoding="utf-8")
            )
            after = dict(
                connection.execute(text("SELECT * FROM auth_user WHERE email = 'upgrade@ku.th'")).mappings().one()
            )
            assert all(after[key] == value for key, value in before.items())
            assert "password_hash" in after and "password_locked_until" in after
            assert connection.execute(text("SELECT version FROM schema_migrations")).scalar_one() == 30
            assert (
                dict(
                    connection.execute(text("SELECT * FROM auth_session WHERE token_hash = 'upgrade-session'"))
                    .mappings()
                    .one()
                )
                == session
            )
            assert list(connection.execute(text("SELECT * FROM protocol ORDER BY id")).mappings()) == protocols
            strain_ids = dict(connection.execute(text("SELECT code_norm, id FROM donor_strain")).all())
            assert set(strain_ids) == {"ab", "tu"}
            donors = {
                row["id"]: dict(row)
                for row in connection.execute(
                    text("SELECT id, strain, preparation, strain_id FROM donor_cell_line")
                ).mappings()
            }
            assert donors == {
                donor["id"]: {**donor, "strain_id": strain_ids[donor["strain"].strip().lower()]}
                for donor in legacy_donors
            }
            for migration in (
                "000030_egg_material_classes.down.sql",
                "000029_historical_lot_donor.down.sql",
                "000028_donor_strains.down.sql",
            ):
                _execute_script(connection, (config.migrations_dir / migration).read_text(encoding="utf-8"))
            assert {
                row["id"]: dict(row)
                for row in connection.execute(text("SELECT id, strain, preparation FROM donor_cell_line")).mappings()
            } == {donor["id"]: donor for donor in legacy_donors}
        actor = repository.user_by_email("upgrade@ku.th")
        repository.invite_user("after-upgrade@example.org", actor, now)
        assert repository.user_by_email("after-upgrade@example.org")["role"] == "member"
    finally:
        if engine:
            engine.dispose()
        with admin_engine.connect() as connection:
            connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {name}")
        admin_engine.dispose()


def test_sql_guest_invitation_and_password_policy():
    email = f"sql-guest-{uuid7()}@ku.th"
    admin_email = f"sql-policy-admin-{uuid7()}@ku.th"
    store = SQLStore(_config(admin_email))
    admin = _client(store, admin_email)
    browser = TestClient(admin.app)
    headers = {"X-Device-Id": "guest-test"}
    body = {"email": email, "password": "correct horse battery staple"}
    assert browser.post("/api/v1/auth/register", json=body).status_code == 202
    guest_code = re.search(r"\b\d{6}\b", admin.app.state.auth.mailer.messages[-1][2]).group()
    invited = admin.post("/api/v1/auth/admin/users", json={"email": email})
    assert invited.status_code == 201, invited.text
    assert invited.json()["user"]["role"] == "member"
    assert (
        browser.post("/api/v1/auth/verify-code", json={**body, "code": guest_code}, headers=headers).status_code == 401
    )
    assert browser.post("/api/v1/auth/login", json=body, headers=headers).status_code == 401
    # The invitation invalidates the unverified registration challenge; a fresh OTP works.
    with store.engine.begin() as connection:
        connection.execute(
            text("UPDATE auth_login_challenge SET last_sent_at = :at WHERE email = :email"),
            {"at": datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=2), "email": email},
        )
    assert browser.post("/api/v1/auth/request-code", json={"email": email}).status_code == 202
    code = re.search(r"\b\d{6}\b", admin.app.state.auth.mailer.messages[-1][2]).group()
    assert (
        browser.post("/api/v1/auth/verify-code", json={"email": email, "code": code}, headers=headers).status_code
        == 400
    )
    verified = browser.post(
        "/api/v1/auth/verify-code",
        json={"password": "correct horse battery staple", "email": email, "code": code},
        headers=headers,
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["user"]["role"] == "member"
    browser.close()
    admin.close()


def test_sql_otp_reuse_daily_limit_and_session_identity():
    email = f"sql-otp-{uuid7()}@ku.th"
    store = SQLStore(_config(email))
    repository = AuthRepository(store, "test-auth-secret")
    now = datetime.now(UTC)
    repository.ensure_bootstrap(email, now)
    try:
        for batch in range(3):
            issued_at = now + timedelta(minutes=11 * batch)
            assert repository.issue_code(email, repository.code_hash(email, str(batch).zfill(6)), issued_at)
            assert not repository.issue_code(
                email, repository.code_hash(email, "999999"), issued_at + timedelta(seconds=61)
            )
            for attempt in range(5):
                user, alert = repository.verify_and_create_session(
                    email,
                    repository.code_hash(email, "888888"),
                    uuid7(),
                    repository.token_hash(uuid7()),
                    "sql-device",
                    issued_at + timedelta(seconds=62 + attempt),
                    password="correct horse battery staple",
                )
                assert user is None
                assert alert == (batch == 2 and attempt == 4)

        assert not repository.issue_code(email, repository.code_hash(email, "123456"), now + timedelta(hours=1))
        assert repository.issue_code(email, repository.code_hash(email, "123456"), now + timedelta(days=1, minutes=24))
        user, alert = repository.verify_and_create_session(
            email,
            repository.code_hash(email, "123456"),
            uuid7(),
            repository.token_hash(uuid7()),
            "sql-device",
            now + timedelta(days=1, minutes=25),
            password="correct horse battery staple",
        )
        assert alert is False
        assert user and user["sessionId"] and user["deviceId"] == "sql-device"
    finally:
        store.close()


def test_member_duplicate_is_owned_by_linked_operator_on_sql():
    suffix = uuid7()[-12:]
    store = SQLStore(_config(f"sql-duplicate-admin-{uuid7()}@ku.th"))
    admin = _client(store)
    site = admin.post("/api/v1/sites", headers=_headers(), json={"code": f"SD-{suffix}", "name": "SQL duplicate site"})
    treatment = admin.post(
        "/api/v1/treatment-groups",
        headers=_headers(),
        json={"code": f"TD-{suffix}", "name": "SQL duplicate treatment", "armType": "SCNT"},
    )
    linked_operator = admin.post("/api/v1/operators", headers=_headers(), json={"name": f"Linked {suffix}"})
    assert site.status_code == treatment.status_code == linked_operator.status_code == 201
    source = admin.post(
        "/api/v1/batches",
        headers=_headers(),
        json={
            "experimentDate": "2026-09-01",
            "siteId": site.json()["id"],
            "operatorId": DEMO_OPERATOR_ID,
            "protocolId": PROTOCOL_ID,
            "treatmentGroupId": treatment.json()["id"],
        },
    )
    assert source.status_code == 201, source.text
    invited_email = f"sql-duplicate-member-{uuid7()}@ku.th"
    invited = admin.post("/api/v1/auth/admin/users", json={"email": invited_email})
    assert invited.status_code == 201, invited.text
    assert (
        admin.patch(
            f"/api/v1/auth/admin/users/{invited.json()['user']['id']}",
            json={"operatorId": linked_operator.json()["id"]},
        ).status_code
        == 200
    )
    member = TestClient(admin.app)
    assert member.post("/api/v1/auth/request-code", json={"email": invited_email}).status_code == 202
    code = re.search(r"\b\d{6}\b", admin.app.state.auth.mailer.messages[-1][2]).group()
    verified = member.post(
        "/api/v1/auth/verify-code",
        headers={"X-Device-Id": "sql-member-browser"},
        json={"password": "correct horse battery staple", "email": invited_email, "code": code},
    )
    assert verified.status_code == 200, verified.text
    member_headers = {
        **_headers(),
        "X-Operator-Id": linked_operator.json()["id"],
        "X-Actor-User-Id": verified.json()["user"]["id"],
    }
    foreign_edit = member.patch(
        f"/api/v1/batches/{source.json()['id']}", headers=member_headers, json={"notes": "forged"}
    )
    duplicated = member.post(
        f"/api/v1/batches/{source.json()['id']}/duplicate",
        headers={**member_headers, "X-Idempotency-Key": uuid7()},
        json={"experimentDate": "2026-09-02"},
    )
    assert foreign_edit.status_code == 403
    assert duplicated.status_code == 201, duplicated.text
    assert duplicated.json()["operatorId"] == linked_operator.json()["id"]
    assert admin.get(f"/api/v1/batches/{source.json()['id']}").json()["operatorId"] == DEMO_OPERATOR_ID
    member.close()
    admin.close()
    store.close()


def test_sql_store_persists_workflow_idempotency_and_audit_across_instances():
    suffix = uuid7()[-12:]
    first_store = SQLStore(_config(f"sql-store-{uuid7()}@ku.th"))
    first = _client(first_store)
    site_headers = _headers()
    site_body = {"code": f"SQL-{suffix}", "name": f"SQL site {suffix}"}
    site_response = first.post("/api/v1/sites", headers=site_headers, json=site_body)
    assert site_response.status_code == 201, site_response.text
    duplicate_site = first.post("/api/v1/sites", headers=site_headers, json=site_body)
    assert duplicate_site.status_code == 201
    assert duplicate_site.content == site_response.content
    site = site_response.json()
    donor = first.post(
        "/api/v1/donor-cell-lines",
        headers=_headers(),
        json={"strain": f"strain-{suffix}", "preparation": "DISSOCIATED", "preservation": "CRYOPRESERVED"},
    ).json()
    treatment = first.post(
        "/api/v1/treatment-groups",
        headers=_headers(),
        json={"code": f"T-{suffix}", "name": "SQL treatment", "armType": "SCNT"},
    ).json()
    group_response = first.post(
        "/api/v1/experiment-groups", headers=_headers(), json={"code": f"G-{suffix}", "name": "Cloning programme"}
    )
    assert group_response.status_code == 201, group_response.text
    group_id = group_response.json()["id"]
    batch_response = first.post(
        "/api/v1/batches",
        headers=_headers(),
        json={
            "batchCode": f"B-{suffix}",
            "experimentDate": datetime.now(UTC).date().isoformat(),
            "siteId": site["id"],
            "operatorId": DEMO_OPERATOR_ID,
            "protocolId": PROTOCOL_ID,
            "treatmentGroupId": treatment["id"],
            "experimentGroupId": group_id,
        },
    )
    assert batch_response.status_code == 201, batch_response.text
    batch_id = batch_response.json()["id"]
    activated = (datetime.now(UTC) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    lot_response = first.post(
        f"/api/v1/batches/{batch_id}/injection-lots",
        headers=_headers(),
        json={"lotNo": "1", "donorCellLineId": donor["id"], "activatedAt": activated, "nActivated": 1},
    )
    assert lot_response.status_code == 201, lot_response.text
    embryo = lot_response.json()["embryos"][0]
    observation = first.post(
        "/api/v1/observations/embryo",
        headers=_headers(),
        json={
            "observations": [
                {
                    "clientUuid": uuid7(),
                    "embryoId": embryo["id"],
                    "stageCode": "stage_05_16C",
                    "observedAt": datetime.now(UTC).isoformat(),
                    "outcome": "ALIVE",
                    "condition": "NORMAL",
                }
            ]
        },
    )
    assert observation.status_code == 200, observation.text
    kpi = first.get("/api/v1/analytics/kpi", params={"batchId": batch_id}).json()
    assert kpi["stage1"]["nActivated"] == 1
    assert kpi["meta"]["denominators"]["activated"] == 1
    survival = first.get("/api/v1/analytics/survival", params={"batchId": batch_id}).json()
    stage_05 = next(item for item in survival["items"] if item["stageOrder"] == 5)
    assert (stage_05["riskSet"], stage_05["alive"], stage_05["nPrev"], stage_05["nDead"]) == (1, 1, 1, 0)
    assert stage_05["surv"] == 1
    funnel = first.get("/api/v1/analytics/funnel", params={"batchId": batch_id}).json()
    assert funnel["items"][4]["pctOfActivated"] == 100
    duplicated = first.post(
        f"/api/v1/batches/{batch_response.json()['id']}/duplicate",
        headers=_headers(),
        json={"experimentDate": datetime.now(UTC).date().isoformat(), "copyInjectionLots": True},
    )
    assert duplicated.status_code == 201, duplicated.text
    duplicated_id = duplicated.json()["id"]
    first_store.close()

    second_store = SQLStore(_config(f"sql-store-{uuid7()}@ku.th"))
    second = _client(second_store, _bootstrap_email, first.cookies.get("chronofish_session"))
    assert (
        next(item for item in second.get("/api/v1/experiment-groups").json()["items"] if item["id"] == group_id)["name"]
        == "Cloning programme"
    )
    assert second.get(f"/api/v1/batches/{duplicated_id}").json()["experimentGroupId"] == group_id
    assert len(second.get("/api/v1/batches", params={"experimentGroupId": group_id}).json()["items"]) == 2
    sites = second.get("/api/v1/sites").json()["items"]
    assert sum(item["id"] == site["id"] for item in sites) == 1
    embryos = second.get(f"/api/v1/injection-lots/{lot_response.json()['id']}/embryos").json()["items"]
    assert embryos[0]["id"] == embryo["id"]
    draft = second.get(f"/api/v1/batches/{duplicated_id}").json()["injectionLots"][0]
    assert draft["activatedAt"] is None
    activated_template = second.patch(
        f"/api/v1/injection-lots/{draft['id']}",
        headers=_headers(),
        json={"activatedAt": activated, "nActivated": 1},
    )
    assert activated_template.status_code == 200, activated_template.text
    assert len(activated_template.json()["embryos"]) == 1
    audits = second.get(f"/api/v1/audit-log?recordId={site['id']}").json()["items"]
    assert audits and audits[0]["action"] == "INSERT"
    second_store.close()


def test_concurrent_timing_versions_are_serialized_with_one_current_profile():
    store = SQLStore(_config(f"sql-store-{uuid7()}@ku.th"))
    client = _client(store)

    def create_profile(expected_hpa: float):
        return client.post(
            "/api/v1/timing-profiles",
            headers=_headers(),
            json={
                "protocolId": PROTOCOL_ID,
                "name": f"Concurrent {expected_hpa}",
                "entries": [{"stageCode": "stage_02_2C", "expectedHpa": expected_hpa}],
            },
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(create_profile, (0.81, 0.82)))

    assert [response.status_code for response in responses] == [201, 201]
    versions = sorted(response.json()["version"] for response in responses)
    assert versions[1] == versions[0] + 1
    profiles = client.get(f"/api/v1/timing-profiles?protocolId={PROTOCOL_ID}").json()["items"]
    assert sum(profile["isCurrent"] for profile in profiles) == 1
    assert profiles[0]["version"] == versions[1]
    store.close()


def test_concurrent_batch_codes_and_live_wells_remain_unique():
    suffix = uuid7()[-12:]
    store = SQLStore(_config(f"sql-store-{uuid7()}@ku.th"))
    client = _client(store)
    site = client.post(
        "/api/v1/sites", headers=_headers(), json={"code": f"W-{suffix}", "name": f"Well site {suffix}"}
    ).json()
    operator = client.post("/api/v1/operators", headers=_headers(), json={"name": f"Well tech {suffix}"}).json()
    donor = client.post(
        "/api/v1/donor-cell-lines",
        headers=_headers(),
        json={"strain": f"well-{suffix}", "preparation": "CHUNKS", "preservation": "CRYOPRESERVED"},
    ).json()
    treatment = client.post(
        "/api/v1/treatment-groups",
        headers=_headers(),
        json={"code": f"W-{suffix}", "name": "Well test", "armType": "SCNT"},
    ).json()
    batch_body = {
        "batchCode": f"CONCURRENT-{suffix}",
        "experimentDate": datetime.now(UTC).date().isoformat(),
        "siteId": site["id"],
        "operatorId": operator["id"],
        "protocolId": PROTOCOL_ID,
        "treatmentGroupId": treatment["id"],
    }

    def create_batch():
        return client.post("/api/v1/batches", headers=_headers(), json=batch_body)

    with ThreadPoolExecutor(max_workers=2) as executor:
        batch_responses = list(executor.map(lambda _index: create_batch(), range(2)))

    assert sorted(response.status_code for response in batch_responses) == [201, 409]
    batch = next(response.json() for response in batch_responses if response.status_code == 201)
    lot = client.post(
        f"/api/v1/batches/{batch['id']}/injection-lots",
        headers=_headers(),
        json={
            "lotNo": "1",
            "donorCellLineId": donor["id"],
            "activatedAt": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
            "nActivated": 2,
        },
    ).json()

    def claim_well(embryo_id: str):
        return client.patch(f"/api/v1/embryos/{embryo_id}", headers=_headers(), json={"wellPosition": "A1"})

    with ThreadPoolExecutor(max_workers=2) as executor:
        well_responses = list(executor.map(claim_well, [item["id"] for item in lot["embryos"]]))

    assert sorted(response.status_code for response in well_responses) == [200, 409]
    embryos = client.get(f"/api/v1/injection-lots/{lot['id']}/embryos").json()["items"]
    assert sum(item.get("wellPosition") == "A1" for item in embryos) == 1
    store.close()


def test_concurrent_promotions_allocate_unique_fish_numbers():
    suffix = uuid7()[-12:]
    store = SQLStore(_config(f"sql-store-{uuid7()}@ku.th"))
    client = _client(store)
    try:
        site = client.post(
            "/api/v1/sites", headers=_headers(), json={"code": f"F-{suffix}", "name": f"Fish site {suffix}"}
        ).json()
        donor = client.post(
            "/api/v1/donor-cell-lines",
            headers=_headers(),
            json={"strain": f"fish-{suffix}", "preparation": "CHUNKS", "preservation": "CRYOPRESERVED"},
        ).json()
        treatment = client.post(
            "/api/v1/treatment-groups",
            headers=_headers(),
            json={"code": f"F-{suffix}", "name": "Fish promotion", "armType": "SCNT"},
        ).json()
        batch = client.post(
            "/api/v1/batches",
            headers=_headers(),
            json={
                "batchCode": f"FISH-{suffix}",
                "experimentDate": datetime.now(UTC).date().isoformat(),
                "siteId": site["id"],
                "operatorId": DEMO_OPERATOR_ID,
                "protocolId": PROTOCOL_ID,
                "treatmentGroupId": treatment["id"],
            },
        ).json()
        lot = client.post(
            f"/api/v1/batches/{batch['id']}/injection-lots",
            headers=_headers(),
            json={
                "lotNo": "1",
                "donorCellLineId": donor["id"],
                "activatedAt": (datetime.now(UTC) - timedelta(days=6)).isoformat(),
                "nActivated": 2,
            },
        ).json()
        observations = [
            {
                "clientUuid": uuid7(),
                "embryoId": embryo["id"],
                "stageCode": "stage_26_5D",
                "observedAt": datetime.now(UTC).isoformat(),
                "outcome": "ALIVE",
                "condition": "NORMAL",
            }
            for embryo in lot["embryos"]
        ]
        assert (
            client.post(
                "/api/v1/observations/embryo", headers=_headers(), json={"observations": observations}
            ).status_code
            == 200
        )

        def promote(index: int):
            return client.post(
                "/api/v1/promotions",
                headers=_headers(),
                json={"promotions": [{"clientUuid": uuid7(), "embryoId": lot["embryos"][index]["id"]}]},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(promote, range(2)))

        assert [response.status_code for response in responses] == [201, 201]
        running_numbers = sorted(response.json()["items"][0]["fish"]["runningNo"] for response in responses)
        assert running_numbers[1] == running_numbers[0] + 1
    finally:
        store.close()


def test_concurrent_observation_save_correction_and_soft_delete_are_consistent():
    suffix = uuid7()[-12:]
    store = SQLStore(_config(f"sql-store-{uuid7()}@ku.th"))
    client = _client(store)
    site = client.post(
        "/api/v1/sites", headers=_headers(), json={"code": f"O-{suffix}", "name": f"Observation site {suffix}"}
    ).json()
    donor = client.post(
        "/api/v1/donor-cell-lines",
        headers=_headers(),
        json={"strain": f"observation-{suffix}", "preparation": "CHUNKS", "preservation": "CRYOPRESERVED"},
    ).json()
    treatment = client.post(
        "/api/v1/treatment-groups",
        headers=_headers(),
        json={"code": f"O-{suffix}", "name": "Observation test", "armType": "SCNT"},
    ).json()
    batch = client.post(
        "/api/v1/batches",
        headers=_headers(),
        json={
            "batchCode": f"OBS-{suffix}",
            "experimentDate": datetime.now(UTC).date().isoformat(),
            "siteId": site["id"],
            "operatorId": DEMO_OPERATOR_ID,
            "protocolId": PROTOCOL_ID,
            "treatmentGroupId": treatment["id"],
        },
    ).json()
    activated = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    embryo = client.post(
        f"/api/v1/batches/{batch['id']}/injection-lots",
        headers=_headers(),
        json={"lotNo": "1", "donorCellLineId": donor["id"], "activatedAt": activated, "nActivated": 1},
    ).json()["embryos"][0]

    def observe(_index: int):
        return client.post(
            "/api/v1/observations/embryo",
            headers=_headers(),
            json={
                "observations": [
                    {
                        "clientUuid": uuid7(),
                        "embryoId": embryo["id"],
                        "stageCode": "stage_02_2C",
                        "observedAt": datetime.now(UTC).isoformat(),
                        "outcome": "ALIVE",
                        "condition": "NORMAL",
                    }
                ]
            },
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(observe, range(2)))

    assert [response.status_code for response in responses] == [200, 200]
    results = [response.json()["results"][0] for response in responses]
    assert sorted(item["status"] for item in results) == ["created", "duplicate"]
    assert len({item["id"] for item in results}) == 1
    observation_id = results[0]["id"]
    corrected = client.patch(
        f"/api/v1/observations/embryo/{observation_id}",
        headers=_headers(),
        json={"condition": "ABNORMAL", "correctionReason": "microscope review"},
    )
    assert corrected.status_code == 200, corrected.text
    delete_headers = _headers()
    delete_path = f"/api/v1/observations/embryo/{observation_id}?reason=duplicate-lab-entry"
    assert client.delete(delete_path, headers=delete_headers).status_code == 204
    assert client.delete(delete_path, headers=delete_headers).status_code == 204
    audits = client.get(f"/api/v1/audit-log?table=embryo_observation&recordId={observation_id}").json()["items"]
    assert {item["action"] for item in audits} == {"INSERT", "UPDATE", "DELETE"}
    store.close()


def test_sql_store_round_trips_feedback_fields():
    suffix = uuid7()[-12:]
    lab_today = datetime.now(ZoneInfo("Asia/Bangkok")).date().isoformat()
    store = SQLStore(_config(f"sql-store-{uuid7()}@ku.th"))
    client = _client(store)
    try:
        donor_response = client.post(
            "/api/v1/donor-cell-lines",
            headers=_headers(),
            json={
                "strain": f"roundtrip-{suffix}",
                "preparation": "DISSOCIATED",
                "preservation": "CRYOPRESERVED",
                "sampleInfo": f"Cryovial details {suffix}",
            },
        )
        assert donor_response.status_code == 201, donor_response.text
        donor = donor_response.json()

        recipient_response = client.post(
            "/api/v1/recipient-egg-lots",
            headers=_headers(),
            json={"breed": "AB", "label": f"SQL recipient {suffix}", "donorFishCode": f"EGG-DONOR-{suffix}"},
        )
        assert recipient_response.status_code == 201, recipient_response.text
        recipient = recipient_response.json()

        site_response = client.post(
            "/api/v1/sites", headers=_headers(), json={"code": f"RT-{suffix}", "name": f"Round-trip {suffix}"}
        )
        assert site_response.status_code == 201, site_response.text
        site = site_response.json()
        treatment_response = client.post(
            "/api/v1/treatment-groups",
            headers=_headers(),
            json={"code": f"RT-{suffix}", "name": "Round-trip", "armType": "SCNT"},
        )
        assert treatment_response.status_code == 201, treatment_response.text
        batch_response = client.post(
            "/api/v1/batches",
            headers=_headers(),
            json={
                "batchCode": f"RT-{suffix}",
                "experimentDate": lab_today,
                "wellPlateSize": 48,
                "siteId": site["id"],
                "operatorId": DEMO_OPERATOR_ID,
                "protocolId": PROTOCOL_ID,
                "treatmentGroupId": treatment_response.json()["id"],
            },
        )
        assert batch_response.status_code == 201, batch_response.text
        lot_response = client.post(
            f"/api/v1/batches/{batch_response.json()['id']}/injection-lots",
            headers=_headers(),
            json={
                "lotNo": "1",
                "donorCellLineId": donor["id"],
                "activatedAt": datetime.now(UTC).isoformat(),
                "nEggs": 4,
                "nManipulated": 3,
                "nActivated": 1,
            },
        )
        assert lot_response.status_code == 201, lot_response.text
        injection_lot_id = lot_response.json()["id"]
        embryo_id = lot_response.json()["embryos"][0]["id"]
        embryo_observation = client.post(
            "/api/v1/observations/embryo",
            headers=_headers(),
            json={
                "observations": [
                    {
                        "clientUuid": uuid7(),
                        "embryoId": embryo_id,
                        "stageCode": "stage_01_1C",
                        "observedAt": datetime.now(UTC).isoformat(),
                        "outcome": "ALIVE",
                        "condition": "ABNORMAL",
                    }
                ]
            },
        )
        assert embryo_observation.json()["results"][0]["status"] == "created", embryo_observation.text

        fish_response = client.post(
            "/api/v1/fish",
            headers=_headers(),
            json={
                "fishCode": f"ROUNDTRIP-{suffix}",
                "dob": lab_today,
                "donorCellLineId": donor["id"],
                "recipientEggLotId": recipient["id"],
                "siteId": site["id"],
                "healthStatus": "WEAK",
            },
        )
        assert fish_response.status_code == 201, fish_response.text
        fish_id = fish_response.json()["id"]
        assert read_all(store).entities["fish"][fish_id]["healthStatus"] == "WEAK"
        observation_response = client.post(
            "/api/v1/observations/fish",
            headers=_headers(),
            json={
                "observations": [
                    {
                        "clientUuid": uuid7(),
                        "cloneFishId": fish_id,
                        "observedOn": lab_today,
                        "outcome": "ALIVE",
                        "condition": "ABNORMAL",
                        "healthStatus": "SICK",
                        "sickNote": "Not eating",
                    }
                ]
            },
        )
        assert observation_response.status_code == 200, observation_response.text
        observation_id = observation_response.json()["results"][0]["id"]

        # Simulate legacy Normal rows after an earlier Abnormal observation, then exercise the migration backfill.
        with store.engine.begin() as connection:
            connection.execute(text("UPDATE embryo SET is_disabled = FALSE WHERE id = :id"), {"id": embryo_id})
            connection.execute(
                text("UPDATE embryo_observation SET is_disabled = FALSE WHERE embryo_id = :id"), {"id": embryo_id}
            )
            connection.execute(
                text("UPDATE clone_fish SET is_disabled = FALSE, biological_condition = 'NORMAL' WHERE id = :id"),
                {"id": fish_id},
            )
            connection.execute(
                text("UPDATE fish_observation SET is_disabled = FALSE WHERE id = :id"), {"id": observation_id}
            )
            migration = (_config("unused@example.org").migrations_dir / "000026_client_feedback.up.sql").read_text(
                encoding="utf-8"
            )
            _execute_script(connection, migration[migration.index("UPDATE embryo_observation") :])
        store.close()
        store = SQLStore(_config(f"sql-store-{uuid7()}@ku.th"))
        reloaded = read_all(store)
        assert reloaded.entities["donor-cell-lines"][donor["id"]]["preservation"] == "CRYOPRESERVED"
        assert reloaded.entities["donor-cell-lines"][donor["id"]]["sampleInfo"] == f"Cryovial details {suffix}"
        assert reloaded.entities["recipient-egg-lots"][recipient["id"]]["donorFishCode"] == f"EGG-DONOR-{suffix}"
        assert reloaded.entities["injection-lots"][injection_lot_id]["nManipulated"] == 3
        assert reloaded.entities["fish"][fish_id]["recipientEggLotId"] == recipient["id"]
        assert reloaded.entities["batches"][batch_response.json()["id"]]["wellPlateSize"] == 48
        assert reloaded.entities["embryos"][embryo_id]["isDisabled"] is True
        assert reloaded.entities["fish"][fish_id]["isDisabled"] is True
        assert reloaded.entities["fish"][fish_id]["sickNote"] == "Not eating"
        assert reloaded.fish_observations[observation_id]["isDisabled"] is True
        assert reloaded.fish_observations[observation_id]["sickNote"] == "Not eating"
        assert reloaded.entities["fish"][fish_id]["healthStatus"] == "SICK"
        assert reloaded.fish_observations[observation_id]["healthStatus"] == "SICK"
        # Migration adds derived flags without rewriting the recorded registry condition.
        assert reloaded.entities["fish"][fish_id]["condition"] == "NORMAL"
        assert reloaded.entities["fish"][fish_id]["disabilityAtRegistration"] is False
        browser = _client(store)
        assert browser.get(f"/api/v1/fish/{fish_id}").json()["condition"] == "ABNORMAL"
        corrected = browser.patch(
            f"/api/v1/observations/fish/{observation_id}",
            headers=_headers(),
            json={"condition": "NORMAL", "correctionReason": "Source transcription error"},
        )
        assert corrected.status_code == 200, corrected.text
        assert corrected.json()["condition"] == "NORMAL"
        corrected_embryo = browser.patch(
            f"/api/v1/observations/embryo/{embryo_observation.json()['results'][0]['id']}",
            headers=_headers(),
            json={"condition": "NORMAL", "correctionReason": "Source transcription error"},
        )
        assert corrected_embryo.status_code == 200, corrected_embryo.text
        reloaded = read_all(store)
        assert reloaded.entities["embryos"][embryo_id]["isDisabled"] is False
        assert reloaded.entities["fish"][fish_id]["isDisabled"] is False
        assert browser.get(f"/api/v1/fish/{fish_id}").json()["condition"] == "NORMAL"
        browser.close()
    finally:
        store.close()
