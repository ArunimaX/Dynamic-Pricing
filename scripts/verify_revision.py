"""Run from the project root via python -m scripts.verify_revision.

Uses two fresh databases in a single disposable local Docker container.
Does not connect to an existing project database. No persistent volumes.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from uuid import uuid4


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def matrix(url):
    from fastapi.testclient import TestClient
    from api.main import create_app
    from infra.auth import DEMO_HEADER
    app = create_app(url, auth_mode="demo")
    headers = {DEMO_HEADER: "demo.category.director"}
    body = {"reason": "Missing record route check", "shown_checksum": "0"*64}
    rows = []
    with TestClient(app, headers=headers) as client, TestClient(create_app(url, auth_mode="deny")) as denied:
        for path, operations in app.openapi()["paths"].items():
            if not path.startswith("/api/"):
                continue
            for method in sorted(set(operations) & {"get", "post"}):
                concrete = re.sub(r"\{[^}]+\}", str(uuid4()), path)
                kwargs = {"json": body} if method == "post" else {}
                result = client.request(method, concrete, **kwargs)
                expected = 404 if "{" in path else 200
                item = dict(method=method, path=path, expected=expected, observed=result.status_code)
                if method == "post":
                    item["denied"] = denied.post(concrete, json=body).status_code
                    item["invalid_body"] = client.post(concrete, json={}).status_code
                rows.append(item)
    return rows


def database_state(url):
    from infra.db import get_engine
    from infra.audit import verify_chain
    from sqlalchemy import text
    with get_engine(url).begin() as conn:
        conn.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        result = {}
        quote = conn.dialect.identifier_preparer.quote
        for schema, table in conn.execute(text("""
            SELECT schemaname, tablename FROM pg_tables
            WHERE schemaname NOT IN ('pg_catalog','information_schema')
            AND schemaname NOT LIKE 'pg_%' ORDER BY 1,2
        """)).all():
            name = f"{quote(schema)}.{quote(table)}"
            digest = hashlib.sha256()
            n = 0
            for row in conn.execute(text(f"SELECT to_jsonb(t)::text FROM {name} t ORDER BY 1")):
                digest.update((row[0]+"\n").encode())
                n += 1
            result[name] = [n, digest.hexdigest()]
        result["chain"] = verify_chain(conn)
        if not result["chain"]["valid"] or not result["chain"]["rows"]:
            raise RuntimeError("Invalid or empty audit chain")
        return result


def main():
    if not __debug__:
        raise RuntimeError("Run without -O so acceptance assertions are enabled")
    out = Path("verification-" + uuid4().hex[:10]).resolve()
    out.mkdir()
    context = run("docker","context","inspect","--format","{{.Endpoints.docker.Host}}",
                  capture_output=True,text=True).stdout.strip()
    if not (os.environ.get("DOCKER_HOST") or context).startswith(("unix://","npipe://")):
        raise RuntimeError("Use a local Docker engine")
    password = secrets.token_hex(20)
    cid = run("docker","run","-d","--rm","--tmpfs","/var/lib/postgresql/data:rw",
              "-p","127.0.0.1::5432","-e","POSTGRES_PASSWORD","postgres:16",
              env=dict(os.environ, POSTGRES_PASSWORD=password), capture_output=True, text=True).stdout.strip()
    try:
        def inside(*args, **kw):
            return run("docker","exec",cid,*args,**kw)
        port = run("docker","port",cid,"5432/tcp",capture_output=True,text=True).stdout.strip()
        if not re.fullmatch(r"127\.0\.0\.1:\d+", port):
            raise RuntimeError("Expected a loopback-only PostgreSQL instance")
        for _ in range(120):
            try:
                inside("pg_isready","-h","127.0.0.1","-U","postgres",capture_output=True)
                break
            except subprocess.CalledProcessError:
                time.sleep(.5)
        else:
            raise RuntimeError("PostgreSQL startup failed")
        for name in ("uc4_test","restored"):
            inside("createdb","-U","postgres",name)
        base = f"postgresql+psycopg://postgres:{password}@{port}/"
        url = base+"uc4_test"
        os.environ.update(DATABASE_URL=url,TEST_DATABASE_URL=url,AUTH_MODE="deny",LLM_ENABLED="false")
        from db.migrate import migrate
        from mockworld.load import load
        from scripts.run_four_agent_acceptance import run_facts_driven_four_agent_acceptance
        from xml.etree import ElementTree
        def save(name, data):
            (out/name).write_text(json.dumps(data,indent=2,default=str),encoding="utf8")
        def suite(name, *args):
            xml = out/(name+".xml")
            run(sys.executable,"-m","pytest","-q","-ra",*args,"--junitxml",str(xml))
            root = ElementTree.parse(xml)
            if root.find(".//skipped") is not None or not root.findall(".//testcase"):
                raise RuntimeError("Missing or skipped tests in "+name)
        suite("recovery","tests/integration/test_phase2b_p_reliability.py",
              "tests/integration/test_phase2a_m1_migration_and_provenance.py")
        suite("full","--cov=engines","--cov-branch","--cov-report=json:"+str(out/"coverage.json"))
        migrate(url,reset=True)
        load(url)
        save("connected.json",run_facts_driven_four_agent_acceptance(db_url=url))
        rows = matrix(url)
        save("routes.json",rows)
        if len(rows)<50 or any(r["observed"]!=r["expected"] or r.get("denied",403)!=403
                              or r.get("invalid_body",422)!=422 for r in rows):
            raise RuntimeError("Route check failed, inspect routes.json")
        before = database_state(url)
        inside("pg_dump","-U","postgres","-Fc","-f","/tmp/uc4.dump","uc4_test")
        inside("pg_restore","-U","postgres","--exit-on-error","-d","restored","/tmp/uc4.dump")
        after = database_state(base+"restored")
        save("restore.json",dict(before=before,after=after))
        if before != after or migrate(base+"restored"):
            raise RuntimeError("Restored database differs or has pending migrations")
        print("Verified suite, routes and database round trip",out)
    finally:
        run("docker","rm","-f",cid)


if __name__ == "__main__":
    main()
