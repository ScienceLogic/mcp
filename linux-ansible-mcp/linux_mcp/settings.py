from dataclasses import dataclass
import json
import os
import re
from pathlib import Path
from urllib.parse import urlparse

SITES = {"north": 6200, "south": 4400, "east": 3100, "west": 2300}
ROOT = Path(__file__).absolute().parent


@dataclass(frozen=True)
class Settings:
    state: Path
    backend: str
    gateway: str
    mcp_token: str
    operator_password: str
    session_secret: str
    public_origin: str
    ansible: str = "ansible-playbook"
    probe_interval: float = 2.0
    public_base_path: str = ""
    mcp_public_host: str = ""

    @classmethod
    def from_env(cls):
        def required(name):
            value = os.environ.get(name, "")
            if len(value) < 32:
                raise ValueError(
                    f"{name} must be a privately supplied random secret of at least 32 characters"
                )
            return value

        return cls(
            state=Path(
                os.environ.get("LINUX_MCP_STATE", str(Path.cwd() / ".runtime"))
            ).resolve(),
            backend=os.environ.get("BACKEND_URL", "http://backend:8100"),
            gateway=os.environ.get("GATEWAY_URL", "http://gateway:8200"),
            mcp_token=required("MCP_TOKEN"),
            operator_password=required("OPERATOR_PASSWORD"),
            session_secret=required("SESSION_SECRET"),
            public_origin=os.environ.get(
                "PUBLIC_ORIGIN", "http://127.0.0.1:8765"
            ).rstrip("/"),
            ansible=os.environ.get("ANSIBLE_PLAYBOOK", "ansible-playbook"),
            public_base_path=os.environ.get("PUBLIC_BASE_PATH", "").rstrip("/"),
            mcp_public_host=os.environ.get("MCP_PUBLIC_HOST", ""),
        )


def bootstrap(settings: Settings):
    if settings.mcp_public_host and not re.fullmatch(
        r"[a-z0-9][a-z0-9.-]+", settings.mcp_public_host
    ):
        raise ValueError("MCP_PUBLIC_HOST must be a single DNS hostname")
    if settings.public_base_path and not re.fullmatch(
        r"/[a-z0-9-]+", settings.public_base_path
    ):
        raise ValueError("PUBLIC_BASE_PATH must be a single simple path prefix")
    settings.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = settings.state / ".linux-mcp-root"
    if not marker.exists() and any(settings.state.iterdir()):
        raise ValueError(
            "Refusing to initialise a nonempty directory without the demo marker"
        )
    marker.write_text("linux-ansible-mcp-v1\n")
    baseline = {
        "version": 1,
        "sites": {site: {"upstream": settings.backend} for site in SITES},
    }
    for name in ("baseline.json", "gateway.json"):
        path = settings.state / name
        if not path.exists():
            path.write_text(json.dumps(baseline, indent=2) + "\n")
            path.chmod(0o600)
    origin = urlparse(settings.public_origin)
    if origin.scheme not in ("http", "https") or not origin.netloc or origin.path:
        raise ValueError("PUBLIC_ORIGIN must be an origin without a path")
    if origin.scheme != "https" and origin.hostname not in ("127.0.0.1", "localhost"):
        raise ValueError("Remote deployments require an HTTPS PUBLIC_ORIGIN")
    for url in (settings.backend, settings.gateway):
        parsed = urlparse(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ValueError("Invalid internal service URL")
