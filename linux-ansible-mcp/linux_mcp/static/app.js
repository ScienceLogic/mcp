const $ = (id) => document.getElementById(id);
const view = location.pathname.endsWith("/topology")
  ? "topology"
  : location.pathname.endsWith("/operator")
    ? "operator"
    : "business";
const base = location.pathname
  .replace(/\/(business|topology|operator)\/?$/, "")
  .replace(/\/$/, "");
for (const id of ["business", "topology", "operator"])
  $(id).hidden = id !== view;
document
  .querySelector(`nav a[href="${view}"]`)
  ?.setAttribute("aria-current", "page");
let csrf = null;
function element(tag, text, cls) {
  const e = document.createElement(tag);
  if (text !== undefined) e.textContent = text;
  if (cls) e.className = cls;
  return e;
}
function stateClass(value) {
  return value === true ? "healthy" : value === false ? "down" : "unknown";
}
function siteName(site) {
  return site ? site[0].toUpperCase() + site.slice(1) : "Region";
}
function node(name, value, text) {
  const card = element("div", undefined, "node " + stateClass(value));
  const status =
    value === true
      ? "Healthy"
      : value === false
        ? "Check failed"
        : "Unobserved";
  card.append(
    element("strong", name),
    element("small", status, "node-status"),
    element("small", text),
  );
  return card;
}
function checkLabel(result, fresh) {
  if (!fresh || !result) return "Awaiting fresh check";
  if (result.http_status == null) return "No HTTP response";
  return `HTTP ${result.http_status} · ${result.latency_ms} ms`;
}
function journalMessage(event) {
  let detail = {};
  try {
    detail = JSON.parse(event.detail) || {};
  } catch {
    /* Older audit rows may contain plain text. */
  }
  const region = siteName(detail.site);
  switch (event.action) {
    case "service_transition":
      return `${region} ${detail.healthy ? "connected" : "path unavailable"} · ${detail.http_status == null ? "No HTTP response" : "HTTP " + detail.http_status}`;
    case "isolated_fault_injected":
      return `${region} upstream port changed`;
    case "change_proposed":
      return detail.action === "rollback_known_good"
        ? "Configuration rollback proposed"
        : `${region} restoration proposed`;
    case "change_execution_started":
      return "Approved configuration change started";
    case "change_executed":
      return "Approved configuration change applied";
    case "change_failed":
      return "Configuration change failed";
    default:
      return event.action.replaceAll("_", " ");
  }
}
async function refresh() {
  try {
    const response = await fetch(base + "/api/state");
    if (!response.ok) throw Error("State unavailable");
    const data = await response.json();
    const fresh = data.observed_at && Date.now() / 1000 - data.observed_at < 9;
    $("freshness").textContent = fresh
      ? "LIVE · " + new Date(data.observed_at * 1000).toLocaleTimeString()
      : "STALE OR UNOBSERVED";
    $("freshness").className = "badge " + (fresh ? "healthy" : "unknown");
    const status = fresh && data.status ? data.status : "unknown";
    for (const id of ["overall", "topology-status"]) {
      $(id).textContent = siteName(status);
      $(id).className = "badge " + status;
    }
    $("available").textContent =
      fresh && data.synthetic_subscribers !== undefined
        ? (
            data.synthetic_subscribers - data.affected_synthetic_subscribers
          ).toLocaleString()
        : "—";
    $("impact").textContent =
      fresh && data.synthetic_subscribers !== undefined
        ? `${data.affected_synthetic_subscribers.toLocaleString()} of ${data.synthetic_subscribers.toLocaleString()} synthetic subscribers affected`
        : "Waiting for a fresh measured service state";
    $("regions").replaceChildren();
    $("site-nodes").replaceChildren();
    for (const [site, result] of Object.entries(data.sites || {})) {
      const healthy = fresh ? result.healthy : null;
      const name = siteName(site);
      const card = element(
        "section",
        undefined,
        "region " + stateClass(healthy),
      );
      card.append(
        element("h2", name),
        element(
          "span",
          healthy === true
            ? "Connected"
            : healthy === false
              ? "Path unavailable"
              : "Unknown",
          "badge",
        ),
        element("div", result.synthetic_subscribers.toLocaleString(), "number"),
        element("div", "Simulated subscribers", "sub"),
        element("p", checkLabel(result, fresh), "label"),
      );
      $("regions").append(card);
      $("site-nodes").append(node(name, healthy, checkLabel(result, fresh)));
    }
    const components = data.components || {};
    $("component-strip").replaceChildren();
    for (const [key, label] of [
      ["gateway", "Access gateway"],
      ["service", "Session API"],
      ["database", "Database"],
    ]) {
      const result = components[key] || {};
      const healthy = fresh ? result.healthy : null;
      $("component-strip").append(
        element("span", "● " + label, stateClass(healthy)),
      );
      const measurement =
        key === "database"
          ? `${result.evidence?.engine || "Database"} · Query check`
          : checkLabel(components[key], fresh);
      $(key + "-node").replaceChildren(node(label, healthy, measurement));
    }
    $("history").replaceChildren(
      ...(data.history || []).map((sample) => {
        const e = element(
          "div",
          undefined,
          "sample" + (sample.affected ? " affected" : ""),
        );
        e.title = `${new Date(sample.at * 1000).toLocaleTimeString()}: ${sample.affected} affected`;
        return e;
      }),
    );
    $("events").replaceChildren(
      ...(data.audit || []).map((event) => {
        const e = element("div", undefined, "event");
        e.append(
          element("time", new Date(event.at * 1000).toLocaleTimeString()),
          element("span", journalMessage(event)),
        );
        return e;
      }),
    );
    $("topology-evidence").textContent = JSON.stringify(
      {
        observed_at: data.observed_at,
        configuration_hash: data.config_hash,
        components: data.components,
        sites: data.sites,
      },
      null,
      2,
    );
  } catch (error) {
    $("freshness").textContent = "CONNECTION LOST";
    $("freshness").className = "badge unknown";
    for (const id of ["overall", "topology-status"]) {
      $(id).textContent = "Unknown";
      $(id).className = "badge unknown";
    }
    $("available").textContent = "—";
    $("impact").textContent =
      "Monitoring connection lost. Service health is unknown.";
    for (const id of [
      "regions",
      "site-nodes",
      "component-strip",
      "gateway-node",
      "service-node",
      "database-node",
    ])
      $(id).replaceChildren();
    $("topology-evidence").textContent =
      "No fresh observations. Previous green indicators have been cleared.";
  }
}
async function operatorRequest(path, body) {
  const response = await fetch(base + path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(csrf ? { "X-CSRF-Token": csrf } : {}),
    },
    body: JSON.stringify(body || {}),
  });
  const result = await response.json();
  if (!response.ok) throw Error(result.detail || "Request failed");
  return result;
}
$("login").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const result = await operatorRequest("/api/operator/login", {
      password: $("password").value,
    });
    $("password").value = "";
    csrf = result.csrf;
    $("login").hidden = true;
    $("operator-controls").hidden = false;
    $("operator-result").textContent = "";
    await proposals();
  } catch (error) {
    $("operator-result").textContent = error.message;
  }
});
async function proposals() {
  try {
    const rows = await operatorRequest("/api/operator/proposals");
    $("proposals").replaceChildren(
      ...rows.map((p) => {
        const e = element("div", undefined, "proposal");
        const action =
          p.action === "rollback_known_good"
            ? "Configuration rollback"
            : "Restore regional upstream";
        const status =
          p.status === "pending"
            ? "Awaiting Advisor approval"
            : siteName(p.status);
        e.append(
          element("strong", `${siteName(p.site)} · ${action} · ${status}`),
          element(
            "div",
            `Requested by ${p.requested_by}. Expires ${new Date(p.expires * 1000).toLocaleTimeString()}.`,
          ),
          element("code", `Proposal ${p.id}`),
        );
        return e;
      }),
    );
    if (!rows.length) $("proposals").textContent = "No change proposals.";
  } catch (error) {
    $("operator-result").textContent = error.message;
  }
}
$("refresh-proposals").onclick = proposals;
$("inject").onclick = async () => {
  const site = $("fault-site").value;
  const name = siteName(site);
  if (
    !confirm(
      `Change the ${name} upstream port to 9? This will interrupt the regional connection.`,
    )
  )
    return;
  $("inject").disabled = true;
  try {
    await operatorRequest("/api/operator/fault", { site });
    $("operator-result").textContent = `${name} upstream port changed to 9.`;
    await refresh();
  } catch (error) {
    $("operator-result").textContent = error.message;
  } finally {
    $("inject").disabled = false;
  }
};
refresh();
setInterval(refresh, 2000);
