import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
import json
from datetime import datetime, timezone
import os
from pathlib import Path
import signal
import re
import sqlite3
import subprocess
import time
import uuid
import httpx
from .settings import ROOT, SITES, Settings, bootstrap

PROPOSAL_TTL_SECONDS = 2 * 60 * 60


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class OperationsEngine:
    def __init__(self, settings: Settings):
        self.settings = settings
        bootstrap(settings)
        self.db = settings.state / "control.sqlite"
        with self.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS proposals (
                  id TEXT PRIMARY KEY, action TEXT, site TEXT, requested_by TEXT,
                  expected_hash TEXT, desired_json TEXT, created REAL, expires REAL,
                  status TEXT, result_json TEXT);
                CREATE TABLE IF NOT EXISTS audit (
                  id INTEGER PRIMARY KEY, at REAL, actor TEXT, action TEXT, detail TEXT);
            """)
        self.snapshot = {
            "observed_at": None,
            "sites": {},
            "components": {},
            "status": "unknown",
        }
        self.history = []
        self._previous = {}

    def connect(self):
        conn = sqlite3.connect(self.db, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def config(self, baseline=False):
        path = self.settings.state / ("baseline.json" if baseline else "gateway.json")
        if path.is_symlink() or path.resolve().parent != self.settings.state:
            raise ValueError(
                "Configuration must remain inside the isolated demo volume"
            )
        config = json.loads(path.read_text())
        if (
            set(config) != {"version", "sites"}
            or config.get("version") != 1
            or set(config.get("sites", {})) != set(SITES)
        ):
            raise ValueError("Unexpected demo configuration schema")
        allowed = {
            self.settings.backend,
            self.settings.backend.rsplit(":", 1)[0] + ":9",
        }
        for site in SITES:
            if (
                set(config["sites"][site]) != {"upstream"}
                or config["sites"][site].get("upstream") not in allowed
            ):
                raise ValueError("Configuration references an unapproved upstream")
        if baseline and any(
            value["upstream"] != self.settings.backend
            for value in config["sites"].values()
        ):
            raise ValueError(
                "Known-good baseline has been altered. Restoration refused"
            )
        return config

    def log(self, actor, action, detail):
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO audit(at,actor,action,detail) VALUES(?,?,?,?)",
                (time.time(), actor, action, json.dumps(detail)),
            )

    @contextmanager
    def mutation_lock(self):
        with (self.settings.state / "mutation.lock").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Another demonstration change is in progress")
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def ansible(self, playbook, variables):
        if playbook not in ("inspect", "apply"):
            raise ValueError("Unknown playbook")
        run_id = uuid.uuid4().hex
        run_dir = self.settings.state / "runs" / run_id
        run_dir.mkdir(parents=True, mode=0o700)
        variables_file = run_dir / "variables.json"
        variables_file.write_text(json.dumps(variables))
        variables_file.chmod(0o600)
        env = os.environ.copy()
        env.update(
            ANSIBLE_HOME=str(self.settings.state / "ansible"),
            ANSIBLE_LOCAL_TEMP=str(run_dir / "tmp"),
            ANSIBLE_REMOTE_TEMP=str(run_dir / "remote-tmp"),
            ANSIBLE_NOCOLOR="1",
            ANSIBLE_HOST_KEY_CHECKING="True",
        )
        command = [
            self.settings.ansible,
            "-i",
            "localhost,",
            str(ROOT / "playbooks" / f"{playbook}.yml"),
            "--extra-vars",
            "@" + str(variables_file),
        ]
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=ROOT,
            start_new_session=True,
            text=True,
        )
        try:
            output, _ = process.communicate(timeout=35)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise ValueError(
                "Ansible timed out. Inspect the recorded state before retrying"
            )
        (run_dir / "ansible.log").write_text(output)
        if process.returncode:
            raise ValueError(f"Ansible failed. Run evidence: {run_id}")
        return {"run_id": run_id, "return_code": process.returncode}

    async def probe(self):
        async with httpx.AsyncClient(timeout=3, trust_env=False) as client:

            async def check(url):
                started = time.monotonic()
                try:
                    response = await client.get(url)
                    data = response.json()
                    return {
                        "healthy": response.status_code == 200
                        and data.get("healthy") is True,
                        "http_status": response.status_code,
                        "latency_ms": round((time.monotonic() - started) * 1000, 1),
                        "evidence": data,
                    }
                except (httpx.HTTPError, ValueError):
                    return {
                        "healthy": False,
                        "http_status": None,
                        "latency_ms": round((time.monotonic() - started) * 1000, 1),
                        "evidence": {
                            "error": "HTTP probe did not receive a valid service response"
                        },
                    }

            results = await asyncio.gather(
                check(self.settings.backend + "/health"),
                check(self.settings.gateway + "/health"),
                *(check(self.settings.gateway + "/service/" + site) for site in SITES),
            )
        sites = {
            site: {**result, "synthetic_subscribers": SITES[site]}
            for site, result in zip(SITES, results[2:])
        }
        components = {
            "service": results[0],
            "gateway": results[1],
            "database": {
                "healthy": results[0]["evidence"].get("database", {}).get("healthy"),
                "evidence": results[0]["evidence"].get(
                    "database", {"error": "database health unobserved"}
                ),
            },
        }
        for site, result in sites.items():
            if self._previous.get(site) != result["healthy"]:
                self.log(
                    "monitor",
                    "service_transition",
                    {
                        "site": site,
                        "healthy": result["healthy"],
                        "http_status": result["http_status"],
                    },
                )
                self._previous[site] = result["healthy"]
        affected = sum(SITES[site] for site in sites if not sites[site]["healthy"])
        self.snapshot = {
            "observed_at": time.time(),
            "status": "healthy" if affected == 0 else "degraded",
            "sites": sites,
            "components": components,
            "synthetic_subscribers": sum(SITES.values()),
            "affected_synthetic_subscribers": affected,
            "impact_basis": "Configured synthetic customer cohorts, affected only when their real HTTP path fails",
            "config_hash": digest(self.config()),
        }
        self.history = (self.history + [{"at": time.time(), "affected": affected}])[
            -120:
        ]
        return self.snapshot

    def differences(self):
        current, baseline = self.config(), self.config(True)
        return {
            "current_hash": digest(current),
            "known_good_hash": digest(baseline),
            "changes": [
                {
                    "site": site,
                    "current": current["sites"][site],
                    "known_good": baseline["sites"][site],
                }
                for site in SITES
                if current["sites"][site] != baseline["sites"][site]
            ],
        }

    def diagnose(self, site):
        if site not in SITES:
            raise ValueError("Unknown demo site")
        result_path = self.settings.state / (
            "diagnostics-" + uuid.uuid4().hex + ".json"
        )
        run = self.ansible(
            "inspect",
            {
                "backend_url": self.settings.backend,
                "gateway_url": self.settings.gateway,
                "demo_site": site,
                "result_path": str(result_path),
            },
        )
        return {
            **run,
            "measured_diagnostics": json.loads(result_path.read_text()),
            "configuration": self.differences(),
        }

    def propose(self, action, site, actor="advisor"):
        if action not in ("restore_site", "rollback_known_good") or site not in SITES:
            raise ValueError(
                "Only isolated site restoration or known-good rollback is permitted"
            )
        current, baseline = self.config(), self.config(True)
        desired = json.loads(json.dumps(current))
        if action == "rollback_known_good":
            desired = baseline
        else:
            desired["sites"][site] = baseline["sites"][site]
        if current == desired:
            raise ValueError("The requested configuration is already present")
        proposal_id = uuid.uuid4().hex
        now = time.time()
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO proposals VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    proposal_id,
                    action,
                    site,
                    actor,
                    digest(current),
                    json.dumps(desired),
                    now,
                    now + PROPOSAL_TTL_SECONDS,
                    "pending",
                    None,
                ),
            )
        self.log(
            actor,
            "change_proposed",
            {"proposal_id": proposal_id, "action": action, "site": site},
        )
        return {
            "proposal_id": proposal_id,
            "action": action,
            "site": site,
            "status": "pending_advisor_approval",
            "expires_at": now + PROPOSAL_TTL_SECONDS,
            "expires_at_utc": datetime.fromtimestamp(
                now + PROPOSAL_TTL_SECONDS, timezone.utc
            ).isoformat(),
            "approval_authority": "Advisor",
            "next_tool": {
                "name": "execute_approved_change",
                "arguments": {"proposal_id": proposal_id},
            },
            "instruction": f'Request execute_approved_change with proposal_id="{proposal_id}" through Advisor approval. Copy this ID exactly into the execution form. Never substitute the site name. No operator approval is needed. The proposal lasts two hours and is invalidated by configuration drift.',
        }

    def proposals(self):
        with self.connect() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT id,action,site,requested_by,expected_hash,created,expires,status FROM proposals ORDER BY created DESC LIMIT 20"
                )
            ]

    def execute(self, proposal_id, actor="advisor"):
        if not isinstance(proposal_id, str) or not re.fullmatch(
            r"[0-9a-f]{32}", proposal_id
        ):
            raise ValueError(
                "Invalid proposal_id. Copy the exact 32-character proposal_id returned by propose_restoration, not a site name. No change was made"
            )
        with self.mutation_lock():
            with self.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM proposals WHERE id=?", (proposal_id,)
                ).fetchone()
                # Approval is enforced by the MCP client before it calls this tool.
                if (
                    not row
                    or row["status"] != "pending"
                    or row["requested_by"] != actor
                ):
                    raise ValueError(
                        "Proposal is absent, already consumed or belongs to another client"
                    )
                if time.time() >= row["expires"]:
                    raise ValueError(
                        "Proposal "
                        + proposal_id
                        + " expired at "
                        + datetime.fromtimestamp(
                            row["expires"], timezone.utc
                        ).isoformat()
                        + ". Request a fresh proposal. No change was made"
                    )
                if row["expected_hash"] != digest(self.config()):
                    raise ValueError(
                        "Configuration changed after the proposal. Execution refused"
                    )
                conn.execute(
                    "UPDATE proposals SET status='executing' WHERE id=?", (proposal_id,)
                )
            self.log(
                actor,
                "change_execution_started",
                {"proposal_id": proposal_id, "approval_authority": "Advisor"},
            )
            try:
                result = self.ansible(
                    "apply",
                    {
                        "demo_root": str(self.settings.state),
                        "config_json": row["desired_json"],
                    },
                )
                if digest(self.config()) != digest(json.loads(row["desired_json"])):
                    raise ValueError("Post-change configuration verification failed")
                result.update(
                    proposal_id=proposal_id,
                    configuration_verified=True,
                    service_recovery="Not yet verified. Call verify_recovery for fresh measured results",
                )
                with self.connect() as conn:
                    conn.execute(
                        "UPDATE proposals SET status='executed',result_json=? WHERE id=?",
                        (json.dumps(result), proposal_id),
                    )
                self.log(actor, "change_executed", result)
                return result
            except Exception:
                with self.connect() as conn:
                    conn.execute(
                        "UPDATE proposals SET status='failed' WHERE id=?",
                        (proposal_id,),
                    )
                self.log(actor, "change_failed", {"proposal_id": proposal_id})
                raise

    def inject_fault(self, site):
        if site not in SITES:
            raise ValueError("Unknown demo site")
        with self.mutation_lock():
            config = self.config()
            config["sites"][site]["upstream"] = (
                self.settings.backend.rsplit(":", 1)[0] + ":9"
            )
            result = self.ansible(
                "apply",
                {
                    "demo_root": str(self.settings.state),
                    "config_json": json.dumps(config),
                },
            )
            self.log(
                "human-operator", "isolated_fault_injected", {"site": site, **result}
            )
            return result

    def audit(self):
        with self.connect() as conn:
            return [
                dict(row)
                for row in conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 50")
            ]
