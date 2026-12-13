"""Dev observability configs (T7.4, T7.5) agree with the code and keep Grafana and Prometheus local.

The dashboard may only query metrics and labels that `metrics/prom.py` exports, must cover
every design.md section 9 metric, and must use the provisioned datasource. The compose file
must pin images, bind to loopback, take the Grafana password from `.env` and keep anonymous
access off. The alert rules (T7.5) query only exported metrics, match the documented
conditions, and deliver to a webhook that comes from `.env`.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from gateway.metrics import prom

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"
DASHBOARD = DEPLOY / "grafana" / "dashboards" / "gateway.json"
DATASOURCE = DEPLOY / "grafana" / "provisioning" / "datasources" / "prometheus.yaml"
PROVIDER = DEPLOY / "grafana" / "provisioning" / "dashboards" / "gateway.yaml"
PROMETHEUS = DEPLOY / "prometheus" / "prometheus.yml"
COMPOSE = DEPLOY / "compose.observability.yaml"
ALERTING = DEPLOY / "grafana" / "provisioning" / "alerting"

HISTOGRAM_SUFFIXES = ("_bucket", "_sum", "_count")
PROMQL_WORDS = {
    "sum",
    "by",
    "rate",
    "increase",
    "histogram_quantile",
    "ignoring",
    "group_left",
    "on",
    "without",
    "scalar",
    "max",
    "and",
}


def load_yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text())


def dashboard() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(DASHBOARD.read_text())
    return data


def exprs() -> list[str]:
    return [
        target["expr"] for panel in dashboard()["panels"] for target in panel.get("targets", [])
    ]


def metric_names(expr: str) -> set[str]:
    """Series names in a PromQL expression (no full parser: strips what is not a name)."""
    text = re.sub(r'"[^"]*"', "", expr)  # label values
    text = re.sub(r"\{[^}]*\}", "", text)  # matchers
    text = re.sub(r"\[[^\]]*\]", "", text)  # ranges
    text = re.sub(r"\b(?:by|ignoring|on|without)\s*\([^)]*\)", "", text)  # grouping labels
    names = set(re.findall(r"[a-zA-Z_:][a-zA-Z0-9_:]*", text))
    return {name for name in names if name not in PROMQL_WORDS}


def label_names(expr: str) -> set[str]:
    grouped = re.findall(r"\b(?:by|ignoring|on|without)\s*\(([^)]*)\)", expr)
    matchers = re.findall(r"\{([^}]*)\}", expr)
    names = {name.strip() for group in grouped for name in group.split(",") if name.strip()}
    for matcher in matchers:
        names |= set(re.findall(r"([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=~|!~|!=|=)", matcher))
    return names


def series_for(metric: str) -> set[str]:
    return {metric, *(metric + suffix for suffix in HISTOGRAM_SUFFIXES)}


def test_the_metric_name_parser_finds_names_not_labels_or_functions() -> None:
    expr = (
        "histogram_quantile(0.95, sum by (cache, le) (rate(request_latency_seconds_bucket"
        '{tenant=~"$tenant",cache!="none"}[$__rate_interval])))'
    )

    assert metric_names(expr) == {"request_latency_seconds_bucket"}
    assert label_names(expr) == {"cache", "le", "tenant"}


def test_the_dashboard_queries_only_exported_metrics() -> None:
    known = set().union(*(series_for(name) for name in prom.METRIC_NAMES))

    used = set().union(*(metric_names(expr) for expr in exprs()))

    assert used, "no queries found"
    assert used <= known, used - known


def test_every_design_metric_has_a_panel() -> None:
    used = set().union(*(metric_names(expr) for expr in exprs()))

    missing = {name for name in prom.METRIC_NAMES if not series_for(name) & used}

    assert not missing


def test_the_dashboard_groups_and_filters_only_on_exported_labels() -> None:
    allowed = {"le"} | {label for labels in prom.LABEL_NAMES.values() for label in labels}

    used = set().union(*(label_names(expr) for expr in exprs()))

    assert used <= allowed, used - allowed


def test_every_panel_and_variable_uses_the_provisioned_datasource() -> None:
    (source,) = load_yaml(DATASOURCE)["datasources"]
    board = dashboard()
    refs = [panel["datasource"] for panel in board["panels"] if panel["type"] != "row"]
    refs += [
        target["datasource"] for panel in board["panels"] for target in panel.get("targets", [])
    ]
    refs += [variable["datasource"] for variable in board["templating"]["list"]]

    assert {ref["uid"] for ref in refs} == {source["uid"]}
    assert {ref["type"] for ref in refs} == {source["type"]}


def test_panels_have_unique_ids_and_fit_the_grid() -> None:
    panels = dashboard()["panels"]
    ids = [panel["id"] for panel in panels]

    assert len(ids) == len(set(ids))
    for panel in panels:
        pos = panel["gridPos"]
        assert pos["x"] + pos["w"] <= 24, panel["title"]


def test_the_tenant_variable_filters_only_requests_total() -> None:
    # Only requests_total carries a tenant label; a $tenant filter elsewhere would match nothing.
    for expr in exprs():
        if "$tenant" in expr:
            assert metric_names(expr) <= {"requests_total"}, expr


def test_the_dashboard_provider_points_at_the_mounted_folder() -> None:
    (provider,) = load_yaml(PROVIDER)["providers"]
    grafana = load_yaml(COMPOSE)["services"]["grafana"]

    mounts = {volume.split(":")[1] for volume in grafana["volumes"]}

    assert provider["options"]["path"] in mounts
    assert provider["allowUiUpdates"] is False


def test_prometheus_scrapes_the_dev_proxy_every_5_seconds() -> None:
    config = load_yaml(PROMETHEUS)
    (job,) = config["scrape_configs"]
    makefile = (ROOT / "Makefile").read_text()
    port = re.search(r"uvicorn gateway\.main:app.*--port (\d+)", makefile)

    assert config["global"]["scrape_interval"] == "5s"
    assert job["metrics_path"] == "/metrics"
    assert port is not None
    assert job["static_configs"][0]["targets"] == [f"127.0.0.1:{port.group(1)}"]


def test_prometheus_sends_the_metrics_token_from_a_compose_secret() -> None:
    (job,) = load_yaml(PROMETHEUS)["scrape_configs"]
    compose = load_yaml(COMPOSE)
    prometheus = compose["services"]["prometheus"]

    assert job["authorization"] == {
        "type": "Bearer",
        "credentials_file": "/run/secrets/metrics_token",
    }
    assert "credentials" not in job["authorization"]  # never inline in the config
    assert prometheus["secrets"] == ["metrics_token"]
    assert compose["secrets"]["metrics_token"] == {"environment": "METRICS_TOKEN"}
    assert "METRICS_TOKEN=\n" in (ROOT / ".env.example").read_text()
    assert "secrets" not in compose["services"]["grafana"]  # only the scraper gets it


@pytest.mark.parametrize("service", ["prometheus", "grafana"])
def test_images_are_pinned_and_nothing_is_published_beyond_loopback(service: str) -> None:
    spec = load_yaml(COMPOSE)["services"][service]

    assert re.fullmatch(r"[\w./-]+:v?\d+\.\d+\.\d+", spec["image"]), spec["image"]
    assert spec["network_mode"] == "host"
    assert "ports" not in spec
    assert "mem_limit" in spec


@pytest.mark.parametrize("service", ["prometheus", "grafana"])
def test_containers_cannot_swap_beyond_their_memory_limit(service: str) -> None:
    # T7.8: Grafana pinned at a 256m limit with swap allowed thrashed (~240 MB swapped, 1-3.6
    # CPUs reclaiming) and starved the CPU-only model. No swap: a container at its limit reclaims
    # cache or is OOM-killed and restarted, visibly.
    spec = load_yaml(COMPOSE)["services"][service]

    assert spec["memswap_limit"] == spec["mem_limit"]


def test_grafana_has_room_for_its_working_set() -> None:
    # Measured in T7.8: Grafana 13 keeps ~250 MB of its own (anon) memory; 256m left no room.
    limit = load_yaml(COMPOSE)["services"]["grafana"]["mem_limit"]

    assert re.fullmatch(r"\d+m", limit), limit
    assert int(limit[:-1]) >= 512


def test_both_services_listen_on_loopback_only() -> None:
    services = load_yaml(COMPOSE)["services"]

    assert "--web.listen-address=127.0.0.1:9090" in services["prometheus"]["command"]
    assert services["grafana"]["environment"]["GF_SERVER_HTTP_ADDR"] == "127.0.0.1"
    (source,) = load_yaml(DATASOURCE)["datasources"]
    assert source["url"] == "http://127.0.0.1:9090"


def test_grafana_takes_its_password_from_env_and_disables_anonymous_access() -> None:
    env = load_yaml(COMPOSE)["services"]["grafana"]["environment"]

    assert env["GF_SECURITY_ADMIN_PASSWORD"].startswith("${GRAFANA_ADMIN_PASSWORD:?")
    assert env["GF_AUTH_ANONYMOUS_ENABLED"] == "false"
    assert env["GF_USERS_ALLOW_SIGN_UP"] == "false"


# T7.5: the four alerts in docs/deployment.md section 5 and runbook section 3.
EXPECTED_ALERTS = {
    "gateway-breaker-not-closed": ("2m", "gt", 0),
    "gateway-5xx-ratio": ("5m", "gt", 0.05),
    "gateway-queue-full": ("2m", "gt", 0),  # queue-full refusals per second (ADR-020)
    "gateway-ratelimit-degraded": ("0s", "gt", 0),
    "gateway-not-scraped": ("1m", "lt", 1),
}
# Series Prometheus writes itself for each scrape (not exported by prom.py), with their labels.
SCRAPE_SERIES = {"up": {"job"}}


def alert_rules() -> list[dict[str, Any]]:
    (group,) = load_yaml(ALERTING / "rules.yaml")["groups"]
    rules: list[dict[str, Any]] = group["rules"]
    return rules


def query(rule: dict[str, Any]) -> dict[str, Any]:
    (data,) = [d for d in rule["data"] if d["datasourceUid"] != "__expr__"]
    return data


def test_the_documented_alerts_have_their_thresholds_and_durations() -> None:
    found = {}
    for rule in alert_rules():
        (threshold,) = [d for d in rule["data"] if d["refId"] == rule["condition"]]
        (condition,) = threshold["model"]["conditions"]
        evaluator = condition["evaluator"]
        found[rule["uid"]] = (rule["for"], evaluator["type"], evaluator["params"][0])

    assert found == EXPECTED_ALERTS


def test_alert_queries_use_exported_metrics_labels_and_the_provisioned_datasource() -> None:
    (source,) = load_yaml(DATASOURCE)["datasources"]
    known = set().union(*(series_for(name) for name in prom.METRIC_NAMES)) | set(SCRAPE_SERIES)
    allowed = {"le"} | {label for labels in prom.LABEL_NAMES.values() for label in labels}
    allowed |= set().union(*SCRAPE_SERIES.values())

    for rule in alert_rules():
        data = query(rule)
        expr = data["model"]["expr"]
        assert data["datasourceUid"] == source["uid"]
        assert data["model"]["instant"] is True
        assert metric_names(expr) <= known, expr
        assert label_names(expr) <= allowed, expr
        assert rule["noDataState"] == "OK"  # no traffic or proxy not running: quiet
        assert rule["dashboardUid"] == dashboard()["uid"]
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,40}", rule["uid"])


def test_the_not_scraped_alert_watches_the_gateway_job() -> None:
    (job,) = load_yaml(PROMETHEUS)["scrape_configs"]
    (rule,) = [r for r in alert_rules() if r["uid"] == "gateway-not-scraped"]

    assert query(rule)["model"]["expr"] == f'max(up{{job="{job["job_name"]}"}})'
    assert rule["labels"]["severity"] == "critical"


def test_alerts_route_to_the_discord_contact_point() -> None:
    (contact,) = load_yaml(ALERTING / "contact-points.yaml")["contactPoints"]
    (policy,) = load_yaml(ALERTING / "policies.yaml")["policies"]
    (receiver,) = contact["receivers"]

    assert policy["receiver"] == contact["name"]
    assert receiver["type"] == "discord"
    assert receiver["settings"]["url"] == "$ALERT_DISCORD_WEBHOOK_URL"  # secret stays in .env


def test_an_unset_webhook_still_gives_grafana_a_url() -> None:
    # Grafana refuses to start with an empty Discord URL ("could not find webhook url").
    env = load_yaml(COMPOSE)["services"]["grafana"]["environment"]
    value = env["ALERT_DISCORD_WEBHOOK_URL"]

    match = re.fullmatch(r"\$\{ALERT_DISCORD_WEBHOOK_URL:-(.+)\}", value)
    assert match is not None, value
    assert match.group(1).startswith("http://127.0.0.1:")
