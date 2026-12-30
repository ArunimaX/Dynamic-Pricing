"""Real PostgreSQL 16 integration tests for SEC-002 least-privilege roles & TLS (Phase 1 Batch 2).

Uses a dedicated disposable database (`uc4_batch2_sec_test`) and dedicated test roles
(`uc4_test_migrator`, `uc4_test_app`, `uc4_test_readonly`), plus an ephemeral Docker
TLS PostgreSQL container when Docker is available. Never touches `uc4`, `uc4_demo`,
`uc4_provenance_demo`, `uc4_collaboration_demo`, or shared `uc4_test` data.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi.testclient import TestClient
import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError, ProgrammingError

from api.main import create_app
from db.migrate import migrate
from db.provision_roles import (
    PROTECTED_DBS,
    apply_least_privilege_grants,
    provision_roles,
)
from infra import audit
from infra.auth import DEMO_HEADER
from infra.db import get_engine
from infra.settings import AuthConfigError, get_settings
from mockworld.load import load as load_mockworld

FORBIDDEN_DBS = set(PROTECTED_DBS) | {"uc4_test", "uc4_ci", "postgres", "template0", "template1"}
SEC_TEST_DB = "uc4_batch2_sec_test"
MIGRATOR_ROLE = "uc4_test_migrator"
APP_ROLE = "uc4_test_app"
READONLY_ROLE = "uc4_test_readonly"


def _build_role_url(base_url: str, *, username: str, password: str, db_name: str) -> str:
    parsed = urlsplit(base_url.strip())
    host = parsed.hostname or "localhost"
    port = f":{parsed.port}" if parsed.port else ""
    netloc = f"{quote(username, safe='')}:{quote(password, safe='')}@{host}{port}"
    return parsed._replace(netloc=netloc, path=f"/{db_name}").geturl()


def _to_psycopg_dsn(url: str) -> str:
    if url.startswith("postgresql+psycopg://"):
        return "postgresql://" + url[len("postgresql+psycopg://"):]
    return url


def _admin_base_url() -> str:
    candidate = (
        os.environ.get("TEST_ADMIN_DATABASE_URL")
        or os.environ.get("TEST_DATABASE_URL")
        or ""
    ).strip()
    if not candidate:
        candidate = get_settings().test_database_url
    try:
        parsed = urlsplit(candidate)
        maint_url = parsed._replace(path="/postgres").geturl()
        with psycopg.connect(_to_psycopg_dsn(maint_url), connect_timeout=3) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname = current_user"
                )
                row = cur.fetchone()
                if row is None or not (row[0] or (row[1] and row[2])):
                    pytest.skip("Admin role with CREATEDB + CREATEROLE is required for disposable DB test")
        return maint_url
    except pytest.skip.Exception:
        raise
    except Exception:
        pytest.skip("Reachable PostgreSQL admin instance required for Batch 2 DB security tests")


def _drop_disposable_db_and_roles(admin_maint_url: str) -> None:
    with psycopg.connect(_to_psycopg_dsn(admin_maint_url), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS {SEC_TEST_DB} WITH (FORCE)")
            for role in (APP_ROLE, READONLY_ROLE, MIGRATOR_ROLE):
                cur.execute(f"DROP ROLE IF EXISTS {role}")


@pytest.fixture(scope="module")
def sec_env():
    admin_maint_url = _admin_base_url()
    _drop_disposable_db_and_roles(admin_maint_url)

    migrator_pw = f"Migr_{uuid4().hex}"
    app_pw = f"App_{uuid4().hex}"
    readonly_pw = f"Ro_{uuid4().hex}"

    with psycopg.connect(_to_psycopg_dsn(admin_maint_url), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE {SEC_TEST_DB}")

    provision_roles(
        admin_maint_url,
        target_db=SEC_TEST_DB,
        migrator_password=migrator_pw,
        app_password=app_pw,
        readonly_password=readonly_pw,
        migrator_role=MIGRATOR_ROLE,
        app_role=APP_ROLE,
        readonly_role=READONLY_ROLE,
    )

    migrator_url = _build_role_url(admin_maint_url, username=MIGRATOR_ROLE, password=migrator_pw, db_name=SEC_TEST_DB)
    app_url = _build_role_url(admin_maint_url, username=APP_ROLE, password=app_pw, db_name=SEC_TEST_DB)
    readonly_url = _build_role_url(admin_maint_url, username=READONLY_ROLE, password=readonly_pw, db_name=SEC_TEST_DB)

    # Migrations (001-025), seeding, and least-privilege grants executed strictly as non-superuser migrator.
    assert len(migrate(migrator_url)) > 0
    assert migrate(migrator_url) == []  # idempotent
    load_mockworld(migrator_url)
    grant_summary = apply_least_privilege_grants(
        migrator_url,
        target_db=SEC_TEST_DB,
        migrator_role=MIGRATOR_ROLE,
        app_role=APP_ROLE,
        readonly_role=READONLY_ROLE,
    )

    env_info = {
        "admin_maint_url": admin_maint_url,
        "migrator_url": migrator_url,
        "app_url": app_url,
        "readonly_url": readonly_url,
        "grant_summary": grant_summary,
    }
    try:
        yield env_info
    finally:
        get_engine.cache_clear()
        _drop_disposable_db_and_roles(admin_maint_url)


def test_protected_db_guard_blocks_demo_and_primary_dbs() -> None:
    for db_name in PROTECTED_DBS:
        with pytest.raises(ValueError, match="protected database"):
            provision_roles(
                "postgresql://unused:unused@localhost:5433/postgres",
                target_db=db_name,
                migrator_password="LongEnoughPassword1",
                app_password="LongEnoughPassword2",
                readonly_password="LongEnoughPassword3",
            )
        with pytest.raises(ValueError, match="protected database"):
            apply_least_privilege_grants(
                f"postgresql://unused:unused@localhost:5433/{db_name}",
                target_db=db_name,
            )


def test_provisioned_role_privileges_and_hierarchy_isolation(sec_env) -> None:
    eng = create_engine(sec_env["migrator_url"], future=True)
    try:
        with eng.connect() as conn:
            cur_user, is_super = conn.execute(
                text("SELECT current_user, usesuper FROM pg_user WHERE usename = current_user")
            ).one()
            assert cur_user == MIGRATOR_ROLE
            assert is_super is False

            rows = conn.execute(
                text(
                    "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, "
                    "       rolbypassrls, rolreplication, rolinherit, rolcanlogin "
                    "FROM pg_roles WHERE rolname = ANY(:roles)"
                ),
                {"roles": [MIGRATOR_ROLE, APP_ROLE, READONLY_ROLE]},
            ).mappings().all()
            assert len(rows) == 3
            for r in rows:
                assert r["rolsuper"] is False
                assert r["rolcreatedb"] is False
                assert r["rolcreaterole"] is False
                assert r["rolbypassrls"] is False
                assert r["rolreplication"] is False
                assert r["rolinherit"] is False
                assert r["rolcanlogin"] is True

            # Verify no role inheritance/assumption between app, readonly, and migrator.
            for child, parent in (
                (APP_ROLE, MIGRATOR_ROLE),
                (READONLY_ROLE, MIGRATOR_ROLE),
                (READONLY_ROLE, APP_ROLE),
                (APP_ROLE, READONLY_ROLE),
            ):
                has_member = conn.execute(
                    text("SELECT pg_has_role(:child, :parent, 'MEMBER')"),
                    {"child": child, "parent": parent},
                ).scalar()
                assert has_member is False

            # PUBLIC must not hold CONNECT or CREATE on protected DB/public schema.
            assert conn.execute(
                text("SELECT has_database_privilege('public', :db, 'CONNECT')"),
                {"db": SEC_TEST_DB},
            ).scalar() is False
            assert conn.execute(
                text("SELECT has_schema_privilege('public', 'public', 'CREATE,USAGE')")
            ).scalar() is False
            assert conn.execute(
                text("SELECT has_table_privilege(:app, 'audit.log', 'TRUNCATE')"),
                {"app": APP_ROLE},
            ).scalar() is False
            assert sec_env["grant_summary"]["schemas_configured"] >= 13
    finally:
        eng.dispose()


def test_app_role_executes_runtime_fastapi_and_cascade_cleanly(sec_env, monkeypatch) -> None:
    app_url = sec_env["app_url"]
    eng = create_engine(app_url, future=True)
    try:
        with eng.connect() as conn:
            assert conn.execute(text("SELECT current_user")).scalar() == APP_ROLE

        monkeypatch.setenv("APP_ENV", "testing")
        monkeypatch.setenv("AUTH_MODE", "demo")
        monkeypatch.delenv("DB_SSLROOTCERT", raising=False)
        get_settings.cache_clear()
        get_engine.cache_clear()

        emp = {DEMO_HEADER: "demo.employee"}
        mgr = {DEMO_HEADER: "demo.pricing.manager"}
        oils_mgr = {DEMO_HEADER: "demo.oils.manager"}
        director = {DEMO_HEADER: "demo.category.director"}
        viewer = {DEMO_HEADER: "demo.viewer"}

        app = create_app(db_url=app_url, app_env="testing", auth_mode="demo")
        with TestClient(app) as client:
            assert client.get("/api/health").status_code == 200
            for hdrs, expected_role in (
                (emp, "employee_contributor"),
                (mgr, "pricing_manager"),
                (director, "category_director"),
                (viewer, "viewer"),
            ):
                me = client.get("/api/me", headers=hdrs)
                assert me.status_code == 200
                assert me.json()["role"] == expected_role

            assert client.get("/api/products", headers=mgr).status_code == 200
            assert client.get("/api/commercial/recommendations", headers=mgr).status_code == 200

            # 1) Create & DELETE a draft (exercises ON DELETE CASCADE on child collaboration tables).
            del_draft = client.post(
                "/api/submissions/drafts",
                headers=emp,
                json={
                    "title": "Temporary draft to delete",
                    "description": "Tests uc4_app DELETE cascade on submission_transition cleanly.",
                    "submission_type": "OTHER",
                    "category": "cooking_oils",
                    "idempotency_key": f"del-{uuid4().hex}",
                },
            )
            assert del_draft.status_code == 201, del_draft.text
            del_sid = del_draft.json()["submission_id"]
            del_res = client.delete(f"/api/submissions/{del_sid}", headers=emp)
            assert del_res.status_code == 204, del_res.text

            # 2) Full 4-role lifecycle strictly through uc4_app DB connection.
            draft = client.post(
                "/api/submissions/drafts",
                headers=emp,
                json={
                    "title": "Least-privilege Oil Observation",
                    "description": "Competitor cut Sunflower Oil 1L price to 1.79 in 4 stores.",
                    "submission_type": "COMPETITOR_PRICE_OBSERVATION",
                    "category": "cooking_oils",
                    "sku": "OIL-001",
                    "priority": "HIGH",
                    "reason_for_attention": "Significant margin erosion risk",
                    "evidence_refs": ["photo-lp-1"],
                    "idempotency_key": f"lp-{uuid4().hex}",
                },
            )
            assert draft.status_code == 201, draft.text
            sid = draft.json()["submission_id"]

            assert client.patch(
                f"/api/submissions/{sid}",
                headers=emp,
                json={"expected_version": 1, "priority": "URGENT"},
            ).status_code == 200

            assert client.post(
                f"/api/submissions/{sid}/submit",
                headers=emp,
                json={"expected_version": 2},
            ).status_code == 200

            assert client.post(
                f"/api/submissions/{sid}/review",
                headers=oils_mgr,
                json={"expected_version": 3},
            ).status_code == 200

            assert client.post(
                f"/api/submissions/{sid}/request-info",
                headers=oils_mgr,
                json={"expected_version": 4, "reason": "Verify competitor pack size please."},
            ).status_code == 200

            assert client.post(
                f"/api/submissions/{sid}/respond",
                headers=emp,
                json={"expected_version": 5, "reason": "Confirmed 1L glass bottle."},
            ).status_code == 200

            assert client.post(
                f"/api/submissions/{sid}/accept",
                headers=oils_mgr,
                json={"expected_version": 6, "reason": "Verified observation accepted."},
            ).status_code == 200

            conv = client.post(
                f"/api/submissions/{sid}/convert",
                headers=oils_mgr,
                json={"expected_version": 7, "reason": "Convert to commercial recommendation."},
            )
            assert conv.status_code == 200, conv.text
            rec_id = conv.json()["linked_recommendation_id"]

            rec_detail = client.get(f"/api/commercial/recommendations/{rec_id}", headers=oils_mgr)
            assert rec_detail.status_code == 200, rec_detail.text
            checksum = rec_detail.json()["content_checksum"]

            esc = client.post(
                f"/api/commercial/recommendations/{rec_id}/escalate",
                headers=oils_mgr,
                json={
                    "shown_checksum": checksum,
                    "reason": "Escalate manual observation to Category Director.",
                    "source_submission_id": sid,
                },
            )
            assert esc.status_code == 201, esc.text
            esc_id = esc.json()["escalation_id"]

            approved = client.post(
                f"/api/team-review/{esc_id}/approve",
                headers=director,
                json={
                    "shown_checksum": checksum,
                    "reason": "Director approves least-privilege verified recommendation.",
                    "acknowledge_unvalidated_assumptions": True,
                },
            )
            assert approved.status_code == 200, approved.text
            assert approved.json()["outcome"] == "APPROVED"

            dir_notifs = client.get("/api/workflow-notifications", headers=director)
            assert dir_notifs.status_code == 200
            items = dir_notifs.json()["items"]
            assert len(items) >= 1
            mark = client.post(
                f"/api/workflow-notifications/{items[0]['notification_id']}/read",
                headers=director,
            )
            assert mark.status_code == 200

        with eng.connect() as conn:
            assert audit.verify_chain(conn)["valid"] is True
    finally:
        get_settings.cache_clear()
        get_engine.cache_clear()
        eng.dispose()


def _assert_insufficient_privilege(conn, stmt: str) -> None:
    nested = conn.begin_nested()
    try:
        with pytest.raises(DBAPIError) as exc:
            conn.execute(text(stmt))
        assert isinstance(exc.value.orig, psycopg.errors.InsufficientPrivilege) or (
            getattr(exc.value.orig, "sqlstate", None) == "42501"
        ), f"Unexpected SQL error for {stmt!r}: {exc.value.orig!r}"
    finally:
        nested.rollback()


def test_app_role_cannot_execute_ddl_truncate_role_admin_or_mutate_audit(sec_env) -> None:
    app_eng = create_engine(sec_env["app_url"], future=True)
    mig_eng = create_engine(sec_env["migrator_url"], future=True)
    try:
        with mig_eng.connect() as mconn:
            sample_rec_id = mconn.execute(
                text("SELECT recommendation_id FROM commercial.recommendation LIMIT 1")
            ).scalar()

        with app_eng.begin() as conn:
            for denied_sql in (
                "CREATE SCHEMA rogue_schema",
                "CREATE TABLE core.rogue_tbl (id int)",
                "ALTER TABLE commercial.recommendation ADD COLUMN rogue_col text",
                "DROP TABLE collaboration.submission_comment",
                "TRUNCATE TABLE audit.log",
                "TRUNCATE TABLE commercial.recommendation",
                "CREATE ROLE rogue_role",
                f"SET ROLE {MIGRATOR_ROLE}",
                "UPDATE audit.log SET actor = 'tampered'",
                "DELETE FROM audit.log",
                "INSERT INTO core.product DEFAULT VALUES",
                "UPDATE core.product SET category = 'tampered'",
                "DELETE FROM core.product",
                "INSERT INTO facts.our_price DEFAULT VALUES",
            ):
                _assert_insufficient_privilege(conn, denied_sql)

            # CREATE DATABASE cannot run inside a transaction block; test via autocommit connection.
            with psycopg.connect(_to_psycopg_dsn(sec_env["app_url"]), autocommit=True) as raw_conn:
                with raw_conn.cursor() as raw_cur:
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        raw_cur.execute("CREATE DATABASE rogue_db")

            # Even though uc4_app can UPDATE status on commercial.recommendation,
            # immutability trigger forbids mutating evidence_snapshot!
            if sample_rec_id is not None:
                nested = conn.begin_nested()
                try:
                    with pytest.raises(DBAPIError):
                        conn.execute(
                            text(
                                "UPDATE commercial.recommendation "
                                "SET evidence_snapshot = '{}'::jsonb "
                                "WHERE recommendation_id = :rid"
                            ),
                            {"rid": sample_rec_id},
                        )
                finally:
                    nested.rollback()
    finally:
        app_eng.dispose()
        mig_eng.dispose()


def test_readonly_role_can_select_only_and_cannot_write_or_advance_sequences(sec_env) -> None:
    ro_eng = create_engine(sec_env["readonly_url"], future=True)
    try:
        with ro_eng.begin() as conn:
            assert conn.execute(text("SELECT current_user")).scalar() == READONLY_ROLE

            for tbl in (
                "public.schema_migrations",
                "core.product",
                "facts.our_price",
                "recs.recommendation",
                "commercial.recommendation",
                "collaboration.submission",
                "audit.log",
            ):
                cnt = conn.execute(text(f"SELECT count(*) FROM {tbl}")).scalar()
                assert cnt is not None and cnt >= 0

            for denied_sql in (
                "INSERT INTO audit.log (prev_hash, hash, actor, action, subject, payload) "
                "VALUES ('0', '0', 'ro', 'TEST', 'test', '{}'::jsonb)",
                "INSERT INTO collaboration.submission DEFAULT VALUES",
                "UPDATE commercial.recommendation SET status = 'APPROVED'",
                "DELETE FROM collaboration.submission",
                "TRUNCATE TABLE core.product",
                "SELECT nextval('audit.log_seq_seq')",
                "CREATE SCHEMA ro_rogue",
                f"SET ROLE {MIGRATOR_ROLE}",
                f"SET ROLE {APP_ROLE}",
            ):
                _assert_insufficient_privilege(conn, denied_sql)
    finally:
        ro_eng.dispose()


def test_future_objects_created_by_migrator_inherit_default_privileges(sec_env) -> None:
    mig_eng = create_engine(sec_env["migrator_url"], future=True)
    app_eng = create_engine(sec_env["app_url"], future=True)
    ro_eng = create_engine(sec_env["readonly_url"], future=True)
    try:
        with mig_eng.begin() as mconn:
            mconn.execute(
                text(
                    "CREATE TABLE commercial.batch2_future_tbl ("
                    "id SERIAL PRIMARY KEY, label TEXT NOT NULL)"
                )
            )
            mconn.execute(
                text("INSERT INTO commercial.batch2_future_tbl (label) VALUES ('future-row')")
            )

        with ro_eng.begin() as rconn:
            assert (
                rconn.execute(text("SELECT label FROM commercial.batch2_future_tbl")).scalar()
                == "future-row"
            )
            _assert_insufficient_privilege(
                rconn, "INSERT INTO commercial.batch2_future_tbl (label) VALUES ('ro-fail')"
            )

        with app_eng.begin() as aconn:
            assert (
                aconn.execute(text("SELECT label FROM commercial.batch2_future_tbl")).scalar()
                == "future-row"
            )
            _assert_insufficient_privilege(
                aconn, "INSERT INTO commercial.batch2_future_tbl (label) VALUES ('app-fail')"
            )
    finally:
        with mig_eng.begin() as mconn:
            mconn.execute(text("DROP TABLE IF EXISTS commercial.batch2_future_tbl"))
        mig_eng.dispose()
        app_eng.dispose()
        ro_eng.dispose()


def _generate_tls_bundle(cert_dir: Path) -> dict[str, Path]:
    """Create ephemeral Root CA, rogue CA, and server cert with SAN DNS:localhost ONLY."""
    now = datetime.now(timezone.utc)

    def _make_ca(cn: str):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256())
        )
        return key, cert

    ca_key, ca_cert = _make_ca("UC4 Ephemeral Test CA")
    _, rogue_cert = _make_ca("UC4 Rogue Untrusted CA")

    srv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    srv_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    srv_cert = (
        x509.CertificateBuilder()
        .subject_name(srv_name)
        .issuer_name(ca_cert.subject)
        .public_key(srv_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_path = cert_dir / "ca.crt"
    rogue_path = cert_dir / "rogue.crt"
    srv_cert_path = cert_dir / "server.crt"
    srv_key_path = cert_dir / "server.key"

    ca_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    rogue_path.write_bytes(rogue_cert.public_bytes(serialization.Encoding.PEM))
    srv_cert_path.write_bytes(srv_cert.public_bytes(serialization.Encoding.PEM))
    srv_key_path.write_bytes(
        srv_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    return {"ca": ca_path, "rogue": rogue_path, "cert": srv_cert_path, "key": srv_key_path}


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_real_postgres_tls_verify_full_and_failure_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        pytest.skip("docker binary not installed")
    probe = subprocess.run([docker_bin, "info"], capture_output=True, text=True, timeout=10)
    if probe.returncode != 0:
        pytest.skip("Docker daemon not available for real PostgreSQL TLS verification test")

    bundle = _generate_tls_bundle(tmp_path)
    port = _free_local_port()
    cname = f"uc4_tls_test_{uuid4().hex[:8]}"
    tls_pw = f"TlsStrong_{uuid4().hex[:12]}"

    subprocess.run(
        [
            docker_bin,
            "create",
            "--rm",
            "--name",
            cname,
            "-p",
            f"127.0.0.1:{port}:5432",
            "-e",
            "POSTGRES_USER=uc4_tls_app",
            "-e",
            f"POSTGRES_PASSWORD={tls_pw}",
            "-e",
            "POSTGRES_DB=uc4_tls",
            "--entrypoint",
            "/bin/sh",
            "postgres:16-alpine",
            "-c",
            (
                "mkdir -p /tmp/pgc && cp /certs/server.crt /certs/server.key /tmp/pgc/ && "
                "chown postgres:postgres /tmp/pgc/server.key && chmod 600 /tmp/pgc/server.key && "
                "chmod 644 /tmp/pgc/server.crt && "
                "exec docker-entrypoint.sh postgres "
                "-c ssl=on -c ssl_cert_file=/tmp/pgc/server.crt -c ssl_key_file=/tmp/pgc/server.key"
            ),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    subprocess.run(
        [docker_bin, "cp", str(tmp_path.resolve()), f"{cname}:/certs"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    subprocess.run(
        [docker_bin, "start", cname],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )

    get_settings.cache_clear()
    get_engine.cache_clear()
    try:
        ready = False
        valid_dsn = f"postgresql://uc4_tls_app:{tls_pw}@localhost:{port}/uc4_tls?sslmode=verify-full&sslrootcert={bundle['ca']}"
        for _ in range(40):
            try:
                with psycopg.connect(valid_dsn, connect_timeout=2) as conn:
                    is_ssl = conn.execute(
                        "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
                    ).fetchone()[0]
                    if is_ssl:
                        ready = True
                        break
            except Exception:
                time.sleep(0.5)
        assert ready, "Ephemeral TLS PostgreSQL container did not accept verify-full TLS connection"

        # 1. Production config with ?sslmode=verify-full&sslrootcert=<ca> connects via get_engine()
        with monkeypatch.context() as mp:
            mp.setenv("APP_ENV", "production")
            mp.setenv("AUTH_MODE", "deny")
            mp.setenv(
                "DATABASE_URL",
                f"postgresql+psycopg://uc4_tls_app:{tls_pw}@localhost:{port}/uc4_tls"
                f"?sslmode=verify-full&sslrootcert={bundle['ca']}",
            )
            mp.delenv("DB_SSLROOTCERT", raising=False)
            get_settings.cache_clear()
            get_engine.cache_clear()
            with get_engine().connect() as conn:
                assert (
                    conn.execute(text("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")).scalar()
                    is True
                )

        # 2. Production config with DB_SSLROOTCERT env var connects via get_engine()
        with monkeypatch.context() as mp:
            mp.setenv("APP_ENV", "production")
            mp.setenv("AUTH_MODE", "deny")
            mp.setenv(
                "DATABASE_URL",
                f"postgresql+psycopg://uc4_tls_app:{tls_pw}@localhost:{port}/uc4_tls?sslmode=verify-full",
            )
            mp.setenv("DB_SSLROOTCERT", str(bundle["ca"]))
            get_settings.cache_clear()
            get_engine.cache_clear()
            with get_engine().connect() as conn:
                assert (
                    conn.execute(text("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")).scalar()
                    is True
                )

        # 3. Weak sslmode=require in production is blocked at URL validation before opening socket
        with monkeypatch.context() as mp:
            mp.setenv("APP_ENV", "production")
            mp.setenv("AUTH_MODE", "deny")
            mp.setenv(
                "DATABASE_URL",
                f"postgresql+psycopg://uc4_tls_app:{tls_pw}@localhost:{port}/uc4_tls?sslmode=require",
            )
            mp.setenv("DB_SSLROOTCERT", str(bundle["ca"]))
            get_settings.cache_clear()
            get_engine.cache_clear()
            with pytest.raises(AuthConfigError, match="verify-full"):
                get_engine()

        # 4. Untrusted rogue CA fails real TLS handshake
        with monkeypatch.context() as mp:
            mp.setenv("APP_ENV", "production")
            mp.setenv("AUTH_MODE", "deny")
            mp.setenv(
                "DATABASE_URL",
                f"postgresql+psycopg://uc4_tls_app:{tls_pw}@localhost:{port}/uc4_tls"
                f"?sslmode=verify-full&sslrootcert={bundle['rogue']}",
            )
            mp.delenv("DB_SSLROOTCERT", raising=False)
            get_settings.cache_clear()
            get_engine.cache_clear()
            with pytest.raises(OperationalError):
                with get_engine().connect():
                    pass

        # 5. Hostname mismatch (cert SAN is DNS:localhost ONLY, connecting to 127.0.0.1) fails verify-full
        with monkeypatch.context() as mp:
            mp.setenv("APP_ENV", "production")
            mp.setenv("AUTH_MODE", "deny")
            mp.setenv(
                "DATABASE_URL",
                f"postgresql+psycopg://uc4_tls_app:{tls_pw}@127.0.0.1:{port}/uc4_tls"
                f"?sslmode=verify-full&sslrootcert={bundle['ca']}",
            )
            mp.delenv("DB_SSLROOTCERT", raising=False)
            get_settings.cache_clear()
            get_engine.cache_clear()
            with pytest.raises(OperationalError):
                with get_engine().connect():
                    pass
    finally:
        get_settings.cache_clear()
        get_engine.cache_clear()
        subprocess.run([docker_bin, "rm", "-f", cname], capture_output=True, timeout=15)
