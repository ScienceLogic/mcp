import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager
import hashlib
import hmac
import secrets
import time
from typing import Annotated, Literal
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastmcp import FastMCP
from fastmcp.server.auth import TokenVerifier, AccessToken
from fastmcp.server.dependencies import get_access_token
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from urllib.parse import urlparse
from .engine import OperationsEngine
from .settings import ROOT, Settings


class OperationsTokenVerifier(TokenVerifier):
    def __init__(self, token):
        super().__init__(required_scopes=["demo:access"])
        self.expected = hashlib.sha256(token.encode()).digest()

    async def verify_token(self, token):
        if hmac.compare_digest(hashlib.sha256(token.encode()).digest(), self.expected):
            return AccessToken(
                token=token,
                client_id="advisor",
                subject="advisor",
                scopes=["demo:access"],
            )
        return None


class Login(BaseModel):
    password: str = Field(max_length=256)


class Fault(BaseModel):
    site: Literal["north", "south", "east", "west"]


def create_app(settings=None):
    settings = settings or Settings.from_env()
    engine = OperationsEngine(settings)
    signer = URLSafeTimedSerializer(settings.session_secret, salt="linux-mcp-operator")
    attempts = defaultdict(list)
    mcp = FastMCP(
        "Linux Service Operations",
        auth=OperationsTokenVerifier(settings.mcp_token),
        instructions="Operate only the isolated Linux sample. Use measured evidence. Propose changes, request human approval through Advisor's existing execution-tool gate, then execute the exact proposal. No separate backend approval is required. Verify recovery afterwards. Fault injection remains exclusive to the operator UI. The backend trusts the authenticated MCP caller and does not independently attest Advisor approval.",
    )

    def caller():
        token = get_access_token()
        if token is None or token.client_id != "advisor":
            raise ValueError("An authenticated Advisor MCP client is required")
        return token.client_id

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": False})
    async def get_service_health() -> dict:
        """Measure the real gateway, service and database paths and synthetic customer impact now."""
        caller()
        return await engine.probe()

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": False})
    def get_configuration_diff() -> dict:
        """Compare the active isolated gateway configuration against its immutable known-good baseline."""
        caller()
        return engine.differences()

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": False}, timeout=45)
    async def investigate_site(site: Literal["north", "south", "east", "west"]) -> dict:
        """Run the fixed Ansible diagnostics playbook. Return real HTTP and database-health evidence plus configuration drift."""
        caller()
        return await asyncio.to_thread(engine.diagnose, site)

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "openWorldHint": False,
        }
    )
    def propose_restoration(
        site: Literal["north", "south", "east", "west"],
        action: Literal["restore_site", "rollback_known_good"] = "restore_site",
    ) -> dict:
        """Create a bounded proposal without changing infrastructure. The returned next_tool.arguments.proposal_id must be copied exactly to Execute Approved Change. Never pass the site as proposal_id. The proposal lasts two hours. Advisor approval is required for execution."""
        return engine.propose(action, site, caller())

    @mcp.tool(
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        timeout=45,
        tags={"human-approval-required"},
    )
    async def execute_approved_change(
        proposal_id: Annotated[
            str,
            Field(
                pattern=r"^[0-9a-f]{32}$",
                description="Exact 32-character hexadecimal proposal_id returned by propose_restoration in next_tool.arguments.proposal_id. Never a site or region name such as south. Copy the latest returned ID without alteration.",
            ),
        ],
    ) -> dict:
        """Execute the exact proposal_id from propose_restoration, never the site name, through Ansible after Advisor's existing human approval gate permits this call. Proposals last two hours. No second backend approval. Replays and stale configuration are refused. Verify recovery afterwards."""
        actor = caller()
        return await asyncio.to_thread(engine.execute, proposal_id, actor)

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": False})
    async def verify_recovery() -> dict:
        """Take three fresh probe rounds. Report recovery only if every customer path and database check succeeds in all rounds."""
        caller()
        samples = []
        for index in range(3):
            if index:
                await asyncio.sleep(1)
            samples.append(await engine.probe())
        recovered = all(
            sample["status"] == "healthy"
            and sample["components"]["database"]["healthy"] is True
            for sample in samples
        )
        return {"recovery_verified": recovered, "samples": samples}

    mcp_app = mcp.http_app(path="/", stateless_http=True)

    async def monitor():
        while True:
            try:
                await engine.probe()
            except Exception:
                engine.snapshot = {
                    "observed_at": time.time(),
                    "status": "unknown",
                    "error": "Monitoring failed. Do not infer service health",
                    "sites": {},
                    "components": {},
                }
            await asyncio.sleep(settings.probe_interval)

    @asynccontextmanager
    async def lifespan(app):
        async with mcp_app.lifespan(mcp_app):
            task = asyncio.create_task(monitor())
            try:
                yield
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(
        title="Linux Service Operations",
        lifespan=lifespan,
        root_path=settings.public_base_path,
    )
    app.state.engine = engine
    app.state.mcp = mcp
    hostname = urlparse(settings.public_origin).hostname
    allowed_hosts = {hostname, "127.0.0.1", "localhost", "testserver", "control"}
    if settings.mcp_public_host:
        allowed_hosts.add(settings.mcp_public_host)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(allowed_hosts))

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'"
        )
        return response

    def same_origin(request):
        if request.headers.get("origin") != settings.public_origin:
            raise HTTPException(403, "A same-origin human operator session is required")

    def operator(request):
        same_origin(request)
        try:
            session = signer.loads(
                request.cookies.get("linux_mcp_operator", ""), max_age=1800
            )
        except (BadSignature, SignatureExpired):
            raise HTTPException(401, "Sign in as the human operator")
        if not hmac.compare_digest(
            request.headers.get("x-csrf-token", ""), session["csrf"]
        ):
            raise HTTPException(403, "Invalid operator request token")
        return session

    @app.exception_handler(ValueError)
    async def invalid(request, error):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "service": "linux-mcp-control"}

    @app.get("/")
    @app.get("/business")
    @app.get("/topology")
    @app.get("/operator")
    def dashboard():
        return FileResponse(ROOT / "static" / "index.html")

    @app.get("/app.js")
    def javascript():
        return FileResponse(
            ROOT / "static" / "app.js", media_type="application/javascript"
        )

    @app.get("/app.css")
    def css():
        return FileResponse(ROOT / "static" / "app.css", media_type="text/css")

    @app.get("/api/state")
    def state():
        return {
            **engine.snapshot,
            "history": engine.history,
            "audit": engine.audit()[:12],
        }

    @app.get("/metrics")
    def metrics():
        lines = ["# TYPE linux_mcp_path_up gauge"]
        for site, value in engine.snapshot.get("sites", {}).items():
            lines.append(f'linux_mcp_path_up{{site="{site}"}} {int(value["healthy"])}')
        if engine.snapshot.get("observed_at") is not None:
            lines.append(
                f'linux_mcp_last_observation_seconds {engine.snapshot["observed_at"]}'
            )
            if "affected_synthetic_subscribers" in engine.snapshot:
                lines.append(
                    f'linux_mcp_affected_synthetic_subscribers {engine.snapshot["affected_synthetic_subscribers"]}'
                )
        return PlainTextResponse(
            "\n".join(lines) + "\n", media_type="text/plain; version=0.0.4"
        )

    @app.post("/api/operator/login")
    def login(body: Login, request: Request):
        same_origin(request)
        address = request.client.host if request.client else "unknown"
        now = time.time()
        attempts[address] = [stamp for stamp in attempts[address] if now - stamp < 60]
        if len(attempts[address]) >= 5:
            raise HTTPException(429, "Wait one minute before trying again")
        attempts[address].append(now)
        if not hmac.compare_digest(body.password, settings.operator_password):
            raise HTTPException(401, "Invalid operator credential")
        csrf = secrets.token_urlsafe(32)
        response = JSONResponse({"csrf": csrf})
        response.set_cookie(
            "linux_mcp_operator",
            signer.dumps({"actor": "human-operator", "csrf": csrf}),
            httponly=True,
            samesite="strict",
            secure=settings.public_origin.startswith("https:"),
            max_age=1800,
        )
        return response

    @app.post("/api/operator/proposals")
    def proposals(request: Request):
        operator(request)
        return engine.proposals()

    @app.post("/api/operator/fault")
    async def fault(body: Fault, request: Request):
        operator(request)
        return await asyncio.to_thread(engine.inject_fault, body.site)

    app.mount("/mcp", mcp_app)
    return app
