# Linux MCP with Ansible

A standalone FastMCP server for inspecting Linux services, proposing configuration changes, running Ansible repairs, and verifying recovery. The included sample runs a regional HTTP gateway, a backend service, and PostgreSQL in separate Linux containers.

The server exposes six tools. Each operates on the sample gateway and its saved configuration. To use it with another service, replace the probes and playbooks and define the allowed targets for that service.

## Tools

| Tool | Operation |
| --- | --- |
| `get_service_health` | Check regional HTTP paths, backend health, and the database query. |
| `get_configuration_diff` | Compare the active gateway configuration with the saved baseline. |
| `investigate_site` | Run the Ansible inspection playbook for one site. |
| `propose_restoration` | Save a proposed site repair or full configuration rollback. |
| `execute_approved_change` | Apply a proposal through Ansible and verify the resulting configuration. |
| `verify_recovery` | Take three fresh measurements of every regional path and database health. |

Sites are `north`, `south`, `east`, and `west`. A controlled fault changes a site's upstream from port 8100 to port 9, producing an actual HTTP 502. The service and topology pages show measured responses. Subscriber counts are synthetic.

## Start the sample

Requirements are Docker with Compose and Python 3.13 or later. Run these commands from this folder.

```sh
python3 scripts/init_env.py
docker compose up --build -d --wait
curl --fail http://127.0.0.1:8765/healthz
```

The first command creates a private `.env` containing four generated credentials. It refuses to overwrite an existing file. Keep that file outside source control.

Open these local pages after the service starts.

- Service status at `http://127.0.0.1:8765/business`.
- Topology at `http://127.0.0.1:8765/topology`.
- Operator at `http://127.0.0.1:8765/operator`.
- Metrics at `http://127.0.0.1:8765/metrics`.

Sign in to the Operator page with the `OPERATOR_PASSWORD` value from your local `.env`. Select a site and use **Change upstream port** to introduce the fault. This changes only the sample's gateway configuration.

Compose publishes the control service on loopback port 8765 through a frontend bridge. Its internal network connects the gateway, backend, database, and control service. Named volumes preserve the gateway configuration, proposal history, Ansible run logs, and PostgreSQL data across container restarts.

Use `docker compose down` to stop the sample. Add `--volumes` only when you intend to delete its stored state and database.

## Connect an MCP client

The local Streamable HTTP endpoint is `http://127.0.0.1:8765/mcp/`. Supply the generated `MCP_TOKEN` as a bearer token.

For a remote client, place the control service behind an HTTPS reverse proxy. Set `PUBLIC_ORIGIN` to the dashboard's origin, set `MCP_PUBLIC_HOST` if the MCP endpoint uses a different hostname, and route only the intended paths. Set `PUBLIC_BASE_PATH` when the proxy strips a path prefix before forwarding requests. The proxy needs access to the Docker host's loopback port or a private service address.

In Skylar Advisor, register this as a separate MCP service, enable its six tools, and configure a human approval gate on **Execute Approved Change** before using the repair workflow. Select the approver group and approval windows in that client's settings. Requester and approver use separate accounts.

Approval is enforced by the MCP client. The server checks the bearer token, proposal ownership, expiry, configuration drift, and execution state. Possession of the bearer token grants execution rights for valid proposals. Keep it with the client that enforces approval. MCP tool annotations and the tool's name describe the intended workflow, while the client implements the approval gate.

## Run the workflow

1. Check that all four sites and PostgreSQL are healthy.
2. On the Operator page, select `south`, click **Change upstream port**, and confirm port 9.
3. Call `get_service_health`, `get_configuration_diff`, and `investigate_site` for `south`. Confirm HTTP 502 on that site's path while the backend and database remain healthy.
4. Call `propose_restoration` with `site="south"` and `action="restore_site"`.
5. Request approval in the MCP client to run `execute_approved_change`. Copy `next_tool.arguments.proposal_id` from the proposal response into the execution request.
6. After the other account approves, run the request in the requester account.
7. Call `verify_recovery` and `get_configuration_diff`. Confirm recovery in all three probe rounds and an empty configuration diff.

Each proposal contains a 32-character hexadecimal ID and lasts two hours. It becomes invalid when the active configuration changes. A completed proposal can be used only once.

For a full rollback, introduce faults in two sites and propose `action="rollback_known_good"`. This restores the complete saved gateway configuration through the same approval and verification workflow.

Example prompts for Advisor follow.

> Check the South site's live health, inspect it with Ansible, and compare its configuration with the baseline. Explain the cause and customer impact.

> Propose restoring South with action restore_site. Return the fresh proposal_id and wait for approval.

> Request approval for Execute Approved Change using this exact proposal_id, then wait for sign-off.

> Verify recovery with three fresh observations, then compare the current configuration with the baseline.

The Operator page displays proposal history and provides fault injection. Restoration runs through the MCP client and Ansible.

## Configuration

| Variable | Purpose |
| --- | --- |
| `MCP_TOKEN` | Bearer credential accepted by the MCP endpoint. |
| `OPERATOR_PASSWORD` | Separate credential for the Operator page. |
| `SESSION_SECRET` | Signs the operator session cookie. |
| `POSTGRES_PASSWORD` | Database password used by Compose. |
| `LINUX_MCP_STATE` | Directory for configuration, SQLite proposal history, and Ansible logs. |
| `BACKEND_URL` | Backend service origin, set to `http://backend:8100` by Compose. |
| `GATEWAY_URL` | Gateway origin, set to `http://gateway:8200` by Compose. |
| `GATEWAY_CONFIG` | Gateway configuration file, set on the gateway container. |
| `PUBLIC_ORIGIN` | Browser origin allowed to sign in and change a sample port. |
| `MCP_PUBLIC_HOST` | Additional allowed hostname for a separate HTTPS MCP endpoint. |
| `PUBLIC_BASE_PATH` | Optional path prefix used by a reverse proxy. |
| `ANSIBLE_PLAYBOOK` | Optional path to the Ansible executable. |

The three application credentials must each contain at least 32 characters. The Operator API uses a signed, expiring cookie and a request token. The server rejects unsupported site names, target URLs, and configuration schemas. Ansible writes only within a marked sample state directory and preserves a backup when it replaces the gateway configuration.

Only the fixed inspection and apply playbooks are callable. To extend the framework, add a bounded tool with explicit inputs, a reviewed playbook, and a recovery check. Define the target allowlist before exposing a new operation.

The `/metrics` endpoint publishes `linux_mcp_path_up` for each site, `linux_mcp_last_observation_seconds`, and `linux_mcp_affected_synthetic_subscribers`. A monitoring platform can collect these gauges. Configure event forwarding and its polling interval in that monitoring environment.

## Develop and test

Use a separate Python environment for this project.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.lock
pip install --no-deps -e .
python -m pytest -q
```

The tests start temporary HTTP services on loopback and exercise the real MCP endpoint and Ansible playbooks. They cover fault detection, restoration, rollback, credential separation, invalid proposal IDs, expiry, replay, and configuration drift. Local tests use SQLite for the sample service database. Compose uses PostgreSQL. Test the configured approval gate in your MCP client separately.

## Files

- `linux_mcp/control.py` registers MCP tools and serves the Operator and status pages.
- `linux_mcp/engine.py` stores proposals, validates configuration, and runs Ansible.
- `linux_mcp/settings.py` defines allowed sites and initial configuration.
- `linux_mcp/services.py` contains the sample gateway and backend.
- `linux_mcp/playbooks/` contains inspection and configuration apply operations.
- `linux_mcp/static/` contains service, topology, and Operator views.
- `scripts/init_env.py` generates local credentials.
- `tests/test_workflow.py` exercises the complete backend workflow.

This project uses the repository's Apache 2.0 license.
