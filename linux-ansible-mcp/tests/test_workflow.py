from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
import httpx
import pytest
from fastmcp import Client
from linux_mcp.engine import OperationsEngine
from linux_mcp.settings import Settings

PROJECT = Path(__file__).resolve().parent.parent


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def running_demo(tmp_path):
    ports = [free_port() for _ in range(3)]
    token, password, signing = (secrets.token_urlsafe(40) for _ in range(3))
    backend, gateway, control = (f"http://127.0.0.1:{port}" for port in ports)
    config = Settings(
        state=tmp_path / "state",
        backend=backend,
        gateway=gateway,
        mcp_token=token,
        operator_password=password,
        session_secret=signing,
        public_origin=control,
        ansible=str(Path(sys.executable).parent / "ansible-playbook"),
    )
    engine = OperationsEngine(config)
    env = os.environ.copy()
    env.update(
        LINUX_MCP_STATE=str(config.state),
        BACKEND_URL=backend,
        GATEWAY_URL=gateway,
        GATEWAY_CONFIG=str(config.state / "gateway.json"),
        BACKEND_DB=str(tmp_path / "service.sqlite"),
        MCP_TOKEN=token,
        OPERATOR_PASSWORD=password,
        SESSION_SECRET=signing,
        PUBLIC_ORIGIN=control,
        ANSIBLE_PLAYBOOK=config.ansible,
        PYTHONPATH=str(PROJECT),
    )
    processes = []
    files = []
    try:
        for app, port in zip(
            [
                "linux_mcp.services:backend",
                "linux_mcp.services:gateway",
                "linux_mcp.control:create_app",
            ],
            ports,
        ):
            log = (tmp_path / f"{port}.log").open("w+")
            files.append(log)
            args = [
                sys.executable,
                "-m",
                "uvicorn",
                app,
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ]
            if app.endswith("create_app"):
                args.append("--factory")
            processes.append(
                subprocess.Popen(args, env=env, cwd=PROJECT, stdout=log, stderr=log)
            )
        deadline = time.monotonic() + 25
        for url in [backend + "/health", gateway + "/health", control + "/healthz"]:
            while True:
                try:
                    response = httpx.get(url, timeout=1, trust_env=False)
                    if response.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if time.monotonic() > deadline:
                    for log in files:
                        log.seek(0)
                        print(log.read())
                    pytest.fail("Local demo process did not become ready")
                time.sleep(0.1)
        yield {
            "engine": engine,
            "origin": control,
            "mcp": control + "/mcp/",
            "token": token,
            "password": password,
            "processes": processes,
            "logs": files,
            "config": config,
        }
    finally:
        for process in reversed(processes):
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for log in files:
            log.close()


@contextmanager
def human_login(demo):
    client = httpx.Client(
        base_url=demo["origin"],
        headers={"Origin": demo["origin"]},
        timeout=45,
        trust_env=False,
    )
    response = client.post("/api/operator/login", json={"password": demo["password"]})
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["csrf"]
    try:
        yield client
    finally:
        client.close()


async def call(client, name, **arguments):
    result = await client.call_tool(name, arguments)
    return result.data


@pytest.mark.asyncio
async def test_mcp_ansible_remediation_and_rollback(running_demo):
    demo = running_demo
    with human_login(demo) as human:
        async with Client(demo["mcp"], auth=demo["token"]) as mcp:
            tools = await mcp.list_tools()
            assert {tool.name for tool in tools} == {
                "get_service_health",
                "get_configuration_diff",
                "investigate_site",
                "propose_restoration",
                "execute_approved_change",
                "verify_recovery",
            }
            health = await call(mcp, "get_service_health")
            assert health["status"] == "healthy"
            assert (
                human.post("/api/operator/fault", json={"site": "south"}).status_code
                == 200
            )
            bad = await call(mcp, "get_service_health")
            assert bad["sites"]["south"]["http_status"] == 502
            assert bad["affected_synthetic_subscribers"] == 4400
            assert bad["components"]["database"]["healthy"] is True
            diagnosis = await call(mcp, "investigate_site", site="south")
            assert diagnosis["return_code"] == 0
            assert diagnosis["measured_diagnostics"]["customer_path_status"] == 502
            assert diagnosis["configuration"]["changes"][0]["site"] == "south"
            proposal = await call(mcp, "propose_restoration", site="south")
            assert proposal["approval_authority"] == "Advisor"
            assert proposal["next_tool"]["arguments"] == {
                "proposal_id": proposal["proposal_id"]
            }
            assert proposal["expires_at"] - time.time() > 7190
            definition = next(
                tool for tool in tools if tool.name == "execute_approved_change"
            )
            assert (
                definition.input_schema["properties"]["proposal_id"]["pattern"]
                == "^[0-9a-f]{32}$"
            )
            with pytest.raises(Exception):
                await call(mcp, "execute_approved_change", proposal_id="south")
            assert "approval_page" not in proposal
            # The direct client exercises the server contract. Advisor enforces its own approval gate.
            assert (
                human.post(
                    "/api/operator/approve/" + proposal["proposal_id"]
                ).status_code
                == 404
            )
            result = await call(
                mcp, "execute_approved_change", proposal_id=proposal["proposal_id"]
            )
            assert result["configuration_verified"] is True
            assert (await call(mcp, "verify_recovery"))["recovery_verified"] is True
            with pytest.raises(Exception, match="consumed"):
                await call(
                    mcp, "execute_approved_change", proposal_id=proposal["proposal_id"]
                )
            # Rollback restores the saved whole configuration, including two changed regions.
            for site in ["south", "east"]:
                assert (
                    human.post("/api/operator/fault", json={"site": site}).status_code
                    == 200
                )
            rollback = await call(
                mcp, "propose_restoration", site="south", action="rollback_known_good"
            )
            await call(
                mcp, "execute_approved_change", proposal_id=rollback["proposal_id"]
            )
            assert (await call(mcp, "verify_recovery"))["recovery_verified"] is True
            assert not demo["engine"].differences()["changes"]
            audit = demo["engine"].audit()
            assert not any(row["action"] == "change_approved" for row in audit)
            assert any(
                row["action"] == "change_execution_started"
                and json.loads(row["detail"])["approval_authority"] == "Advisor"
                for row in audit
            )


def test_operator_and_mcp_authentication(running_demo):
    demo = running_demo
    with httpx.Client(base_url=demo["origin"], trust_env=False) as client:
        assert (
            client.post(
                "/mcp/",
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            ).status_code
            == 401
        )
        assert (
            client.post("/api/operator/fault", json={"site": "south"}).status_code
            == 403
        )
        assert (
            client.post(
                "/api/operator/fault",
                headers={
                    "Origin": demo["origin"],
                    "Authorization": "Bearer " + demo["token"],
                },
                json={"site": "south"},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/operator/login",
                headers={"Origin": "https://other.example"},
                json={"password": demo["password"]},
            ).status_code
            == 403
        )
    with human_login(demo) as human:
        human.headers["X-CSRF-Token"] = "invalid"
        assert (
            human.post("/api/operator/fault", json={"site": "south"}).status_code == 403
        )


def test_stale_expired_foreign_and_consumed_proposals_are_rejected(running_demo):
    engine = running_demo["engine"]
    engine.inject_fault("south")
    proposal = engine.propose("restore_site", "south")
    with pytest.raises(ValueError, match="Invalid proposal_id"):
        engine.execute("south")
    with engine.connect() as conn:
        conn.execute(
            "UPDATE proposals SET created=created-660, expires=expires-660 WHERE id=?",
            (proposal["proposal_id"],),
        )
    # The proposal remains valid within its two-hour lifetime.
    with pytest.raises(ValueError, match="another client"):
        engine.execute(proposal["proposal_id"], "other-client")
    engine.inject_fault("east")
    with pytest.raises(ValueError, match="changed"):
        engine.execute(proposal["proposal_id"])
    fresh = engine.propose("rollback_known_good", "south")
    with engine.connect() as conn:
        conn.execute(
            "UPDATE proposals SET expires=0 WHERE id=?", (fresh["proposal_id"],)
        )
    with pytest.raises(ValueError, match="expired"):
        engine.execute(fresh["proposal_id"])
    fresh = engine.propose("rollback_known_good", "south")
    engine.execute(fresh["proposal_id"])
    with pytest.raises(ValueError, match="consumed"):
        engine.execute(fresh["proposal_id"])


def test_target_boundary_and_url_validation(tmp_path):
    config = Settings(
        tmp_path / "state",
        "http://backend:8100",
        "http://gateway:8200",
        "a" * 40,
        "b" * 40,
        "c" * 40,
        "http://127.0.0.1:8765",
    )
    engine = OperationsEngine(config)
    with pytest.raises(ValueError):
        engine.inject_fault("production-router")
    data = engine.config()
    data["sites"]["south"]["upstream"] = "http://169.254.169.254"
    (config.state / "gateway.json").write_text(json.dumps(data))
    with pytest.raises(ValueError, match="unapproved upstream"):
        engine.config()
    (config.state / "gateway.json").unlink()
    (config.state / "gateway.json").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError, match="isolated"):
        engine.config()


def test_proposal_survives_an_eleven_minute_approval_delay(running_demo):
    engine = running_demo["engine"]
    engine.inject_fault("south")
    proposal = engine.propose("restore_site", "south")
    with engine.connect() as conn:
        conn.execute(
            "UPDATE proposals SET created=created-660, expires=expires-660 WHERE id=?",
            (proposal["proposal_id"],),
        )
    result = engine.execute(proposal["proposal_id"])
    assert result["configuration_verified"] is True
    assert not engine.differences()["changes"]
