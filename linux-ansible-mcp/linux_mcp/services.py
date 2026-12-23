"""Real HTTP gateway and database-backed service, run as separate Linux containers."""

import json
import os
from pathlib import Path
import sqlite3
import time
import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from .settings import SITES

backend = FastAPI(title="Example synthetic subscriber session service")
gateway = FastAPI(title="Linux sample regional access gateway")


def database_check():
    dsn = os.environ.get("DATABASE_URL")
    if dsn:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=2) as conn:
            result = conn.execute("SELECT 1").fetchone()[0]
        return {"healthy": result == 1, "engine": "postgresql", "check": "SELECT 1"}
    path = Path(os.environ.get("BACKEND_DB", ".runtime/service.sqlite"))
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        result = conn.execute("SELECT 1").fetchone()[0]
    return {
        "healthy": result == 1,
        "engine": "sqlite",
        "check": "SELECT 1",
        "mode": "local acceptance test",
    }


@backend.get("/health")
@backend.get("/service")
def backend_health():
    start = time.monotonic()
    try:
        check = database_check()
        return {
            "healthy": check["healthy"],
            "database": check,
            "latency_ms": round((time.monotonic() - start) * 1000, 2),
        }
    except Exception:
        return JSONResponse(
            {
                "healthy": False,
                "database": {"healthy": False, "error": "database query failed"},
            },
            status_code=503,
        )


@gateway.get("/health")
def gateway_health():
    return {"healthy": True, "component": "regional access gateway"}


@gateway.get("/service/{site}")
async def gateway_service(site: str):
    if site not in SITES:
        raise HTTPException(404, "Unknown demo site")
    try:
        config = json.loads(Path(os.environ["GATEWAY_CONFIG"]).read_text())
        upstream = config["sites"][site]["upstream"]
        backend_url = os.environ["BACKEND_URL"]
        if upstream not in {backend_url, backend_url.rsplit(":", 1)[0] + ":9"}:
            raise ValueError("Unapproved demo upstream")
        # The control service validates and writes this isolated configuration.
        async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
            response = await client.get(upstream + "/service")
        payload = response.json()
        return JSONResponse(
            {
                "site": site,
                "healthy": response.status_code == 200
                and payload.get("healthy") is True,
                "upstream_status": response.status_code,
            },
            status_code=response.status_code,
        )
    except (httpx.HTTPError, OSError, ValueError, KeyError):
        return JSONResponse(
            {
                "site": site,
                "healthy": False,
                "error": "gateway cannot reach its configured service upstream",
            },
            status_code=502,
        )
