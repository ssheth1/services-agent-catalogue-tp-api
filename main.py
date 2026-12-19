from datetime import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import flask
from flask import Flask, jsonify, request

# --- Monkey patch Flask to support older Flasgger ---
import markupsafe
flask.Markup = markupsafe.Markup
# ----------------------------------------------------

from flasgger import Swagger

app = Flask(__name__)
swagger = Swagger(app)

US_EAST_TZ = ZoneInfo("America/New_York")

SOQL_AGENTS = "SELECT Id, DeveloperName, MasterLabel, Type FROM BotDefinition ORDER BY DeveloperName"
SOQL_VERSIONS = "SELECT BotDefinitionId, VersionNumber, Status FROM BotVersion"
SOQL_PLANNERS = "SELECT Id, DeveloperName, PlannerType FROM GenAiPlannerDefinition"

SF_TIMEOUT_SECONDS = float(os.environ.get("SF_TIMEOUT_SECONDS", "30.0"))


def _now_us_east_iso() -> str:
    return datetime.now(US_EAST_TZ).isoformat()


def _get_sf_env() -> tuple[str, str, str]:
    domain = os.environ.get("SF_DOMAIN", "").strip()
    client_id = os.environ.get("SF_CLIENT_ID", "").strip()
    client_secret = os.environ.get("SF_CLIENT_SECRET", "").strip()
    return domain, client_id, client_secret


def _normalize_domain(raw_domain: str) -> str:
    domain = (raw_domain or "").strip()
    if sys.version_info >= (3, 9):
        domain = domain.removeprefix("https://").removeprefix("http://")
    else:
        domain = domain.replace("https://", "").replace("http://", "")
    domain = domain.strip("/")
    if not domain or not domain.endswith(".my.salesforce.com") or "/" in domain or "@" in domain:
        raise ValueError("SF_DOMAIN environment variable must look like xxx.my.salesforce.com")
    return domain


def _domain_slug(domain: str) -> str:
    prefix = domain.removesuffix(".my.salesforce.com")
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", prefix).strip("-").lower() or "sf"


def _sf_request(url: str, token: str = None, form: dict = None) -> dict:
    data = urllib.parse.urlencode(form).encode("utf-8") if form else None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if form:
        headers["Content-Type"] = "application/x-www-form-urlencoded"

    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=SF_TIMEOUT_SECONDS) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Salesforce HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not connect to Salesforce: {exc.reason}") from exc


def _sf_query_all(base_url: str, api_path: str, soql: str, token: str) -> list[dict]:
    encoded_q = urllib.parse.quote(soql)
    page = _sf_request(f"{base_url}{api_path}?q={encoded_q}", token=token)
    rows = list(page.get("records", []))
    while not page.get("done", True) and page.get("nextRecordsUrl"):
        page = _sf_request(f"{base_url}{page['nextRecordsUrl']}", token=token)
        rows.extend(page.get("records", []))
    return rows


def _map_salesforce_agents(
    agents: list[dict],
    versions: list[dict],
    domain: str,
    api_version: str,
) -> list[dict]:
    """One unified catalog record per BotDefinition. 'Active' version wins; otherwise latest."""
    now_iso = _now_us_east_iso()
    slug = _domain_slug(domain)
    mapped = []

    for agent in agents:
        sf_id = agent.get("Id")
        developer_name = agent.get("DeveloperName") or sf_id
        master_label = agent.get("MasterLabel") or developer_name
        bot_type = agent.get("Type") or "Bot"

        mine = sorted(
            (v for v in versions if v.get("BotDefinitionId") == sf_id),
            key=lambda v: v.get("VersionNumber") or 0,
        )
        active = [v for v in mine if v.get("Status") == "Active"]
        chosen = (active or mine or [None])[-1]

        raw_version = chosen.get("VersionNumber") if chosen else None
        raw_status = chosen.get("Status") if chosen else "NoVersion"
        is_active = raw_status == "Active"

        mapped.append({
            "agent_id": f"agt-sf-{slug}-{sf_id}",
            "agent_name": master_label,
            "description": f"Salesforce {bot_type} ({developer_name})",
            "cloud_provider": "Salesforce",
            "cloud_service": "Agentforce / Einstein Bots",
            "account_id": domain,
            "project_id": domain,
            "region": "global",
            "resource_arn": f"https://{domain}/services/data/{api_version}/sobjects/BotDefinition/{sf_id}",
            "resource_uri": f"https://{domain}/lightning/setup/EinsteinBots/home",
            "agent_version": f"v{raw_version}" if raw_version is not None else "v0.0.0",
            "deployment_alias": "active" if is_active else ("latest" if chosen else "unversioned"),
            "deployment_status": raw_status,
            "environment": "production" if is_active else "staging",
            "creation_date": now_iso,
            "last_modified": now_iso,
            "last_discovered": now_iso,
        })

    return mapped


def fetch_salesforce_catalogue(
    domain: str,
    client_id: str,
    client_secret: str,
    include_planners: bool = True,
) -> dict:
    clean_domain = _normalize_domain(domain)
    if not client_id or not client_secret:
        raise ValueError("SF_CLIENT_ID and SF_CLIENT_SECRET environment variables are required")

    base_url = f"https://{clean_domain}"
    token_resp = _sf_request(
        f"{base_url}/services/oauth2/token",
        form={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )
    access_token = token_resp.get("access_token")
    if not access_token:
        raise RuntimeError("Salesforce token response did not include access_token")

    versions_api = _sf_request(f"{base_url}/services/data/", token=access_token)
    if not versions_api:
        raise RuntimeError("Salesforce /services/data/ returned no API versions")

    latest_version = max(versions_api, key=lambda v: float(v["version"]))["version"]
    api_version_str = f"v{latest_version}"
    api_path = f"/services/data/{api_version_str}"

    raw_agents = _sf_query_all(base_url, f"{api_path}/query", SOQL_AGENTS, access_token)
    raw_versions = _sf_query_all(base_url, f"{api_path}/query", SOQL_VERSIONS, access_token)
    agents = _map_salesforce_agents(raw_agents, raw_versions, clean_domain, api_version_str)

    payload = {
        "provider": "Salesforce",
        "domain": clean_domain,
        "api_version": api_version_str,
        "fetched_at": _now_us_east_iso(),
        "synced_count": len(agents),
        "active_count": sum(1 for a in agents if a["deployment_status"] == "Active"),
        "agents": agents,
    }

    if include_planners:
        try:
            payload["planners"] = _sf_query_all(base_url, f"{api_path}/tooling/query", SOQL_PLANNERS, access_token)
            payload["planners_warning"] = None
        except RuntimeError as exc:
            payload["planners"] = []
            payload["planners_warning"] = f"Planner query failed (optional): {exc}"

    return payload


@app.route("/", methods=["GET"])
@app.route("/health", methods=["GET"])
def health_check():
    """
    Health check for agent-catalogue-tp
    ---
    responses:
      200:
        description: Service is running
    """
    return jsonify({
        "service": "agent-catalogue-tp",
        "status": "active",
        "providers_configured": ["Salesforce"],
        "timestamp": _now_us_east_iso(),
    }), 200


@app.route("/env/status", methods=["GET"])
def env_status():
    """
    Check whether SF_DOMAIN, SF_CLIENT_ID, and SF_CLIENT_SECRET environment variables are set
    ---
    responses:
      200:
        description: Environment variable presence summary
    """
    domain, client_id, client_secret = _get_sf_env()
    return jsonify({
        "status": "success",
        "env_vars": {
            "SF_DOMAIN_set": bool(domain),
            "SF_DOMAIN": domain or None,
            "SF_CLIENT_ID_set": bool(client_id),
            "SF_CLIENT_SECRET_set": bool(client_secret),
            "SF_TIMEOUT_SECONDS": SF_TIMEOUT_SECONDS,
        },
        "ready": bool(domain and client_id and client_secret),
        "timestamp": _now_us_east_iso(),
    }), 200


@app.route("/salesforce/agents", methods=["GET"])
def get_salesforce_agents():
    """
    Fetch Salesforce agents normalized to the unified agent catalog schema
    ---
    parameters:
      - in: query
        name: include_planners
        type: boolean
        default: true
        description: Whether to query GenAiPlannerDefinition via the Tooling API
    responses:
      200:
        description: Unified Salesforce agent catalog items
      400:
        description: Missing or invalid environment variables
      502:
        description: Salesforce API or authentication error
    """
    include_planners_raw = request.args.get("include_planners", "true").strip().lower()
    include_planners = include_planners_raw not in {"false", "0", "no"}

    domain, client_id, client_secret = _get_sf_env()

    try:
        result = fetch_salesforce_catalogue(
            domain=domain,
            client_id=client_id,
            client_secret=client_secret,
            include_planners=include_planners,
        )
        return jsonify({
            "status": "success",
            **result,
        }), 200
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 502
    except Exception as exc:
        return jsonify({"status": "error", "message": f"Unexpected error: {exc}"}), 500


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)