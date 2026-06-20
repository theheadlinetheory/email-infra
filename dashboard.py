#!/usr/bin/env python3
"""THT Infrastructure Dashboard — local web server.

Works both locally (reads .env file) and hosted (reads environment variables).
"""

import warnings
warnings.filterwarnings("ignore")

import gc
import json
import os
import re
import sys
import time
import requests
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, parse_qs
from datetime import datetime, timedelta, timezone
from pathlib import Path
import threading
from concurrent.futures import ThreadPoolExecutor

# Limit concurrent heavy API calls to prevent OOM on 512MB Render
_api_lock = threading.Lock()
from pipeline import (
    create_pipeline, load_pipeline, load_all_pipelines,
    run_pipeline_steps, save_pipeline, start_monitor_thread,
)
from zapmail_ops import (
    zm_get_wallet_balance, zm_get_domain_health,
    zm_get_subscriptions, zm_get_subscription_mailboxes,
    zm_get_placement_results, zm_get_placement_eligible_mailboxes,
    zm_run_placement_test, zm_get_placement_credits,
)
from sheets import get_available_domains, get_acquisition_domains, get_all_master_domains, write_range, setup_client_tab, get_service as get_sheets_service, SHEET_ID, MASTER_TAB
from clients.smartlead import (
    RateLimiter, sl_rest_limiter as _sl_rate,
    sl_get_all_tags, sl_find_or_create_tag, sl_tag_account, sl_gql,
    sl_internal_headers, sl_list_accounts_safe as sl_list_accounts,
    SMARTLEAD_API, SMARTLEAD_KEY, SMARTLEAD_INTERNAL_API, SMARTLEAD_JWT,
)
from clients.zapmail import (
    zm_headers, zm_list_domains,
    zm_list_domain_tags, zm_create_domain_tag, zm_assign_domain_tag, zm_set_forwarding,
)
from clients.registrars import (
    Spaceship,
    list_domains as registrar_list_domains,
    set_auto_renew as registrar_set_auto_renew,
    PORKBUN_API, PORKBUN_KEY, PORKBUN_SECRET,
    SPACESHIP_API, SPACESHIP_KEY, SPACESHIP_SECRET,
)
from setup import calculate_infra, find_existing_config
import db as store
from tag_utils import (
    parse_group_tag, get_group_tag_from_account, build_client_group_tag,
    build_acquisition_tag, build_generic_tag, group_accounts_by_tag,
    ZAPMAIL_TAG_ID,
)
import inbox_history
import marsha
import pipeline_engine
from health import (
    parse_rate, calculate_health_score, group_accounts_by_domain,
    get_health_metrics, get_warmup_start_dates,
)
from cache import (
    configure_sync, start_sync_thread, invalidate_cache,
)
from routes.overview import (
    _CLIENT_NAME_ALIASES, _normalize_client_name,
    get_crm_client_names, is_crm_client,
    _compute_overview, _compute_client_accounts, _check_inbox_group_drift,
    api_overview, api_client_accounts, api_unassigned,
    api_debug_supabase, api_untagged_count,
)
from routes.campaigns import (
    api_acquisition, _compute_acquisition,
    api_inbox_groups, api_acquisition_assignments,
    _find_empty_acquisition_campaigns, api_acquisition_campaigns,
    api_assign_group_campaign,
    api_inbox_campaigns, api_remove_from_campaign, api_remove_from_all_campaigns,
)
from routes.domains import (
    sync_spaceship_to_sheet,
    api_zapmail, api_domains, api_zapmail_sync,
    api_wallet, api_domain_inventory, api_domains_list,
    api_aging_pool, api_aging_pool_add, api_aging_pool_activate,
    api_placement_tests, api_subscriptions,
    api_domain_renewals, sync_domain_renewals,
)
from routes.groups import (
    get_global_campaign_counts, get_global_campaign_details,
    _load_sr_groups, _warmup_days, _compute_group_stats,
    _enrich_groups_with_campaigns,
    _global_campaign_counts, _global_campaign_details,
    api_generic_groups, swap_client_group, api_rotation_status,
    next_generic_name,
)
from routes.client_ops import (
    debug_client_trends,
    api_client_trends,
    delete_client_infra_sse,
    transition_client_sse,
    api_clients_list,
    assign_client_sse,
)

SCRIPT_DIR = Path(__file__).parent
ENV_PATH = SCRIPT_DIR / ".env"


def load_env():
    """Load from .env file if present, then fall back to os.environ."""
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_env()

ZAPMAIL_API = os.environ.get("ZAPMAIL_API", "https://api.zapmail.ai/api")
ZAPMAIL_KEY = os.environ.get("ZAPMAIL_API_KEY", "")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")

CRM_SUPABASE_URL = os.environ.get("CRM_SUPABASE_URL", "https://vjwkafnlgqidftxbeqjp.supabase.co").strip()
CRM_SUPABASE_KEY = os.environ.get("CRM_SUPABASE_KEY", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InZqd2thZm5sZ3FpZGZ0eGJlcWpwIiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzU4NTM3MzcsImV4cCI6MjA5MTQyOTczN30.27x_IdhtcJaAr0wdx6RhoWr1d6_o3zfzEPk9uneq1h8").strip()



# --- ZapMail API helpers ---


def zm_delete_domains(domain_ids):
    """Delete domains from ZapMail (stops billing). Domains stay on Spaceship."""
    r = requests.delete(
        f"{ZAPMAIL_API}/v2/domains",
        headers=zm_headers(),
        json={"domainIds": domain_ids},
        timeout=30,
    )
    return r.json() if r.status_code == 200 else {"error": r.text[:300], "status": r.status_code}


# --- Domain Registrar helpers (delegated to clients.registrars) ---

def porkbun_list_domains():
    return registrar_list_domains("porkbun")


def spaceship_list_domains():
    return registrar_list_domains("spaceship")


def porkbun_set_auto_renew(domain, enabled):
    return registrar_set_auto_renew("porkbun", domain, enabled)


def spaceship_set_auto_renew(domain, enabled):
    return registrar_set_auto_renew("spaceship", domain, enabled)


# --- SmartLead API helpers ---

_clients_cache = {"data": None, "time": 0}

def get_clients():
    if os.environ.get("VERCEL"):
        return _clients_cache["data"] or []
    now = time.time()
    if _clients_cache["data"] is not None and now - _clients_cache["time"] < 120:
        return _clients_cache["data"]
    _sl_rate.wait()
    try:
        r = requests.get(f"{SMARTLEAD_API}/client?api_key={SMARTLEAD_KEY}", timeout=30)
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
        return _clients_cache["data"] or []
    if r.status_code == 429:
        return _clients_cache["data"] or []
    result = r.json() if r.status_code == 200 else []
    if result:
        _clients_cache["data"] = result
        _clients_cache["time"] = now
    return result


def get_accounts_by_client(client_id):
    accounts = []
    offset = 0
    while True:
        _sl_rate.wait()
        try:
            r = requests.get(
                f"{SMARTLEAD_API}/email-accounts/?api_key={SMARTLEAD_KEY}"
                f"&client_id={client_id}&offset={offset}&limit=100",
                timeout=30,
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            break
        if r.status_code == 429:
            break
        batch = r.json() if r.status_code == 200 else []
        if not isinstance(batch, list):
            break
        accounts.extend(batch)
        if len(batch) < 100:
            break
        offset += 100
    enrich_accounts_with_tags(accounts)
    return accounts


_accounts_cache = {"data": None, "time": 0}
_accounts_lock = threading.Lock()

def get_all_accounts():
    """Fetch all accounts with 120-second cache. Thread-safe — only one fetch at a time.
    On Vercel, returns empty list — all data comes from Supabase cache."""
    if os.environ.get("VERCEL"):
        return _accounts_cache["data"] or []
    now = time.time()
    if _accounts_cache["data"] is not None and now - _accounts_cache["time"] < 120:
        return _accounts_cache["data"]
    if not _accounts_lock.acquire(timeout=90):
        return _accounts_cache["data"] or []
    try:
        # Re-check cache after acquiring lock (another thread may have populated it)
        now = time.time()
        if _accounts_cache["data"] is not None and now - _accounts_cache["time"] < 120:
            return _accounts_cache["data"]
        accounts = []
        offset = 0
        while True:
            batch = sl_list_accounts(offset=offset, limit=100)
            if batch is None:
                if _accounts_cache["data"] is not None:
                    print(f"[accounts] Rate limited at offset {offset}, returning stale cache ({len(_accounts_cache['data'])} accounts)")
                    return _accounts_cache["data"]
                print(f"[accounts] Rate limited at offset {offset}, no cache available, returning partial {len(accounts)}")
                break
            accounts.extend(batch)
            if len(batch) < 100:
                break
            offset += 100
        if accounts:
            enrich_accounts_with_tags(accounts)
            _accounts_cache["data"] = accounts
            _accounts_cache["time"] = now
        return accounts
    finally:
        _accounts_lock.release()


_tag_mappings_cache = {"data": None, "time": 0}

def get_all_tag_mappings():
    """Fetch all email_account_tag_mappings via GraphQL. Returns {account_id: [{name, id}, ...]}."""
    now = time.time()
    if _tag_mappings_cache["data"] is not None and now - _tag_mappings_cache["time"] < 120:
        return _tag_mappings_cache["data"]
    mappings = {}
    offset = 0
    while True:
        try:
            result = sl_gql(
                '{ email_account_tag_mappings(limit: 1000, offset: %d) '
                '{ email_account_id tag { id name } } }' % offset
            )
        except Exception as e:
            print(f"[tags] GQL error at offset {offset}: {e}")
            break
        if not result or "data" not in result:
            print(f"[tags] GQL returned no data at offset {offset}: {result}")
            break
        rows = result.get("data", {}).get("email_account_tag_mappings", [])
        for row in rows:
            acc_id = row["email_account_id"]
            tag = row.get("tag", {})
            mappings.setdefault(acc_id, []).append({"id": tag.get("id"), "name": tag.get("name", "")})
        if len(rows) < 1000:
            break
        offset += 1000
    if mappings:
        print(f"[tags] Enriched {len(mappings)} accounts with tags")
    else:
        print(f"[tags] WARNING: No tag mappings returned from GQL")
    _tag_mappings_cache["data"] = mappings
    _tag_mappings_cache["time"] = now
    return mappings


def enrich_accounts_with_tags(accounts):
    """Add tags to accounts from GraphQL tag mappings (public API doesn't return tags)."""
    tag_map = get_all_tag_mappings()
    for a in accounts:
        a["tags"] = tag_map.get(a["id"], [])


def assign_accounts_to_client(account_ids, client_id, old_client_id=None,
                               client_name="", old_client_name=""):
    success = 0
    fail = 0
    history_events = []
    for acc_id in account_ids:
        body = {"id": acc_id, "clientId": client_id}
        _sl_rate.wait()
        r = requests.post(
            f"{SMARTLEAD_INTERNAL_API}/email-account/save-management-details",
            headers=sl_internal_headers(),
            json=body,
            timeout=30,
        )
        if r.status_code == 200 and r.json().get("ok"):
            success += 1
            history_events.append({
                "account_id": acc_id,
                "email": "",
                "event_type": "client_change",
                "old_value": {"client_id": old_client_id, "client_name": old_client_name},
                "new_value": {"client_id": client_id, "client_name": client_name},
            })
        else:
            fail += 1
        time.sleep(0.15)
    if history_events:
        store.log_inbox_events(history_events)
    return {"success": success, "fail": fail}





# _compute_overview moved to routes/overview.py
# sync_spaceship_to_sheet moved to routes/domains.py


# --- API endpoint logic (cache-first) ---

# get_global_campaign_counts, get_global_campaign_details, _load_sr_groups,
# _warmup_days, _compute_group_stats, _enrich_groups_with_campaigns,
# api_generic_groups, swap_client_group, api_rotation_status, next_generic_name
# moved to routes/groups.py (imported at top of file)


def api_get_replacements():
    state = store.get_state("domain_replacements") or {"jobs": []}
    return state

def api_create_replacement(body):
    import uuid
    required = ["old_domain", "group_name", "group_type", "bounce_rate"]
    for field in required:
        if not body.get(field):
            return {"error": f"{field} required"}
    state = store.get_state("domain_replacements") or {"jobs": []}
    for j in state["jobs"]:
        if j["old_domain"] == body["old_domain"] and j["status"] not in ("swapped", "cancelled"):
            return {"error": f"{body['old_domain']} already flagged"}
    job = {
        "id": str(uuid.uuid4())[:8],
        "old_domain": body["old_domain"],
        "new_domain": None,
        "group_name": body["group_name"],
        "group_type": body["group_type"],
        "bounce_rate": body["bounce_rate"],
        "status": "flagged",
        "campaigns": body.get("campaigns", []),
        "flagged_at": datetime.now().strftime("%Y-%m-%d"),
        "warming_started_at": None,
        "swapped_at": None,
        "cancelled_at": None,
        "old_cancelled": False,
        "old_cancel_date": None,
        "tags_updated": False,
        "forwarding_updated": False,
        "removed_zapmail": False,
        "removed_smartlead": False,
        "domain_cancelled": False,
    }
    state["jobs"].append(job)
    store.set_state("domain_replacements", state)
    return {"ok": True, "job": job}

def api_update_replacement(body):
    job_id = body.get("id")
    if not job_id:
        return {"error": "id required"}
    state = store.get_state("domain_replacements") or {"jobs": []}
    job = None
    for j in state["jobs"]:
        if j["id"] == job_id:
            job = j
            break
    if not job:
        return {"error": "Job not found"}
    new_status = body.get("status")
    new_domain = body.get("new_domain")
    valid_transitions = {
        "flagged": ["warming", "cancelled"],
        "warming": ["ready", "cancelled"],
        "ready": ["swapped", "cancelled"],
        "swapped": ["cancelled"],
    }
    if new_status:
        allowed = valid_transitions.get(job["status"], [])
        if new_status not in allowed:
            return {"error": f"Cannot go from {job['status']} to {new_status}"}
        job["status"] = new_status
        now = datetime.now().strftime("%Y-%m-%d")
        if new_status == "warming":
            job["warming_started_at"] = now
        elif new_status == "swapped":
            job["swapped_at"] = now
        elif new_status == "cancelled":
            job["cancelled_at"] = now
    if new_domain:
        job["new_domain"] = new_domain
    if body.get("old_cancelled"):
        job["old_cancelled"] = True
        job["old_cancel_date"] = datetime.now().strftime("%Y-%m-%d")
    for flag in ("tags_updated", "forwarding_updated", "removed_zapmail", "removed_smartlead", "domain_cancelled"):
        if flag in body:
            job[flag] = bool(body[flag])
    store.set_state("domain_replacements", state)
    return {"ok": True, "job": job}

def api_delete_replacement(body):
    job_id = body.get("id")
    if not job_id:
        return {"error": "id required"}
    state = store.get_state("domain_replacements") or {"jobs": []}
    before = len(state["jobs"])
    state["jobs"] = [j for j in state["jobs"] if j["id"] != job_id]
    if len(state["jobs"]) == before:
        return {"error": "Job not found"}
    store.set_state("domain_replacements", state)
    return {"ok": True}







# api_zapmail, api_domains, api_zapmail_sync moved to routes/domains.py

# --- Pipeline API logic ---

def api_pipeline_new_client(body):
    """Start a new client setup pipeline."""
    client_name = body.get("client_name", "")
    domain_count = body.get("domain_count", 0)
    forwarding_url = body.get("forwarding_url", "")
    selected_domains = body.get("domains", [])

    if not client_name or (not domain_count and not selected_domains):
        return {"error": "client_name and domain_count (or domains) required"}

    available = get_available_domains()
    if not available:
        return {"error": "No domains available in inventory"}

    if selected_domains:
        chosen = [d for d in available if d["domain"] in selected_domains]
    else:
        available.sort(key=lambda d: d.get("purchase_date", "9999"))
        chosen = available[:domain_count]

    if len(chosen) < (len(selected_domains) if selected_domains else domain_count):
        return {"error": f"Only {len(chosen)} domains available, need {domain_count}"}

    pipeline = create_pipeline("new_setup", client_name, chosen, forwarding_url)
    threading.Thread(target=run_pipeline_steps, args=(pipeline,), daemon=True).start()

    return {"pipeline_id": pipeline["id"], "status": "started", "domains": list(pipeline["domains"].keys())}


def api_pipeline_replacement(body):
    """1-for-1 replacement disabled — transitioning to A/B group rotation model."""
    return {"error": "1-for-1 replacement is disabled. Replacements now go through A/B group rotation."}


def api_pipeline_new_acquisition(body):
    """Start a new acquisition group pipeline."""
    group_name = body.get("group_name", "").strip()
    daily_volume = body.get("daily_volume", 250)
    sender = body.get("sender", "aidan_hutchinson")

    if not group_name:
        return {"error": "group_name required"}
    if not daily_volume or daily_volume < 1:
        return {"error": "daily_volume must be a positive number"}

    # Check for existing config with this name
    existing_cfg, existing_path = find_existing_config(group_name)
    if existing_cfg:
        if existing_cfg.get("status") == "complete":
            return {"error": f"'{group_name}' already has a completed pipeline. Rename or delete the existing config first."}
        return {"error": f"'{group_name}' already has an in-progress pipeline."}

    infra = calculate_infra(int(daily_volume))

    available = get_available_domains()
    if not available:
        return {"error": "No domains available in inventory"}

    available.sort(key=lambda d: d.get("purchase_date", "9999"))
    chosen = available[:infra["domains_needed"]]

    if len(chosen) < infra["domains_needed"]:
        return {"error": f"Only {len(chosen)} domains available, need {infra['domains_needed']}"}

    pipeline = create_pipeline("acquisition", group_name, chosen, "https://theheadlinetheory.com/")
    pipeline["mode"] = "acquisition"
    pipeline["sender"] = sender
    save_pipeline(pipeline)
    threading.Thread(target=run_pipeline_steps, args=(pipeline,), daemon=True).start()

    return {
        "pipeline_id": pipeline["id"],
        "status": "started",
        "group_name": group_name,
        "domains": list(pipeline["domains"].keys()),
        "infra": infra,
    }


def api_pipeline_active():
    """List all pipelines with per-domain status."""
    try:
        all_p = load_all_pipelines()
    except Exception as e:
        print(f"WARN: Could not load pipelines: {e}")
        all_p = []
    result = []
    for p in all_p:
        # Build per-domain summary
        domain_details = {}
        for domain, info in p.get("domains", {}).items():
            domain_details[domain] = {
                "step": info.get("step", ""),
                "step_status": info.get("step_status", ""),
                "error": info.get("error"),
                "attempt": info.get("attempt", 1),
                "max_attempts": info.get("max_attempts", 3),
                "step_history": info.get("step_history", []),
            }

        result.append({
            "id": p["id"],
            "type": p["type"],
            "client_name": p["client_name"],
            "status": p["status"],
            "current_step": p.get("current_step", ""),
            "steps": p.get("steps", []),
            "domains": list(p["domains"].keys()),
            "domain_details": domain_details,
            "created_at": p.get("created_at", ""),
            "updated_at": p.get("updated_at", ""),
            "errors": p.get("errors", []),
            "pending_removals": p.get("pending_removals", {}),
            "retry_info": p.get("retry_info"),
        })
    result.sort(key=lambda p: p["created_at"], reverse=True)
    return {"pipelines": result}


def api_pipeline_detail(pipeline_id):
    """Get detailed status for a specific pipeline."""
    p = load_pipeline(pipeline_id)
    if not p:
        return {"error": "Pipeline not found"}
    return p


def api_pipeline_retry(body):
    """Retry failed domains on the current step of an errored pipeline."""
    pipeline_id = body.get("pipeline_id", "")
    retry_domains = body.get("domains", [])  # empty = retry all failed

    if not pipeline_id:
        return {"error": "pipeline_id required"}

    p = load_pipeline(pipeline_id)
    if not p:
        return {"error": "Pipeline not found"}
    if p["status"] != "error":
        return {"error": f"Pipeline is '{p['status']}', not 'error' — cannot retry"}

    # Find domains to retry
    retrying = []
    for domain, info in p["domains"].items():
        if info.get("step_status") == "error":
            if retry_domains and domain not in retry_domains:
                continue
            info["step_status"] = "pending"
            info["error"] = None
            info["attempt"] = 1
            retrying.append(domain)

    if not retrying:
        return {"error": "No failed domains to retry"}

    p["status"] = "running"
    p["errors"] = []  # clear stale error list
    p["updated_at"] = datetime.now().isoformat()
    save_pipeline(p)

    threading.Thread(target=run_pipeline_steps, args=(p,), daemon=True).start()

    return {"pipeline_id": p["id"], "status": "running", "retrying_domains": retrying}


def api_pipeline_skip_step(body):
    """Skip the current step and advance to the next one."""
    pipeline_id = body.get("pipeline_id", "")

    if not pipeline_id:
        return {"error": "pipeline_id required"}

    p = load_pipeline(pipeline_id)
    if not p:
        return {"error": "Pipeline not found"}
    if p["status"] != "error":
        return {"error": f"Pipeline is '{p['status']}', not 'error' — cannot skip"}

    current_step = p["current_step"]
    steps = p["steps"]
    current_idx = steps.index(current_step)

    if current_idx >= len(steps) - 1:
        return {"error": "Already on the last step — cannot skip"}

    # Mark all domains as complete for skipped step, log the skip
    for domain, info in p["domains"].items():
        info.setdefault("step_history", []).append({
            "attempt": info.get("attempt", 0),
            "result": "skipped",
            "message": f"Step '{current_step}' manually skipped",
            "at": datetime.now().isoformat(),
        })
        info["step"] = current_step
        info["step_status"] = "complete"
        info["error"] = None

    next_step = steps[current_idx + 1]
    p["current_step"] = next_step
    p["status"] = "running"
    p["errors"] = []
    p["updated_at"] = datetime.now().isoformat()
    save_pipeline(p)

    threading.Thread(target=run_pipeline_steps, args=(p,), daemon=True).start()

    return {
        "pipeline_id": p["id"],
        "skipped_step": current_step,
        "next_step": next_step,
        "warning": "Step skipped — some domains may have incomplete setup",
    }



# api_wallet, _send_inventory_alert, DOMAIN_INVENTORY_THRESHOLD, _inventory_alert_times
# moved to routes/domains.py


# api_domain_inventory, api_domains_list moved to routes/domains.py


# api_aging_pool, api_aging_pool_add, api_aging_pool_activate moved to routes/domains.py


# api_placement_tests, api_subscriptions, api_domain_renewals, sync_domain_renewals
# moved to routes/domains.py


# api_generic_groups, swap_client_group, api_rotation_status, next_generic_name
# moved to routes/groups.py


# --- Reply Rate Trends ---

_campaigns_cache = {"data": None, "time": 0}

def _get_all_campaigns():
    """Fetch all campaigns with 120s cache."""
    now = time.time()
    if _campaigns_cache["data"] is not None and now - _campaigns_cache["time"] < 120:
        return _campaigns_cache["data"]
    try:
        _sl_rate.wait()
        r = requests.get(f"{SMARTLEAD_API}/campaigns?api_key={SMARTLEAD_KEY}", timeout=30)
        campaigns = r.json() if r.status_code == 200 else []
        if not isinstance(campaigns, list):
            campaigns = []
    except Exception as e:
        print(f"TRENDS: campaigns fetch exception: {e}")
        campaigns = []
    _campaigns_cache["data"] = campaigns
    _campaigns_cache["time"] = now
    return campaigns

# debug_client_trends, api_client_trends moved to routes/client_ops.py


# --- Delete Client Infrastructure ---

# delete_client_infra_sse, transition_client_sse, api_clients_list, assign_client_sse
# moved to routes/client_ops.py



def build_pipeline_config(body: dict) -> dict:
    """Build a pipeline config dict from the POST body."""
    pipeline_type = body.get("type", "generic")
    name = body.get("name", "")
    domains = [d.strip() for d in body.get("domains", "").split("\n") if d.strip()]
    sender = body.get("sender", "sean_reynolds")

    # Resolve tags
    existing_tags = sl_get_all_tags()
    zapmail_tag = sl_find_or_create_tag("Zapmail", existing_tags=existing_tags)
    date_str = datetime.now().strftime("%-m/%-d/%y")
    date_tag = sl_find_or_create_tag(date_str, existing_tags=existing_tags)
    group_tag = sl_find_or_create_tag(name, existing_tags=existing_tags)

    tag_ids = {"zapmail": zapmail_tag, "date": date_tag, "group": group_tag}

    # Resolve or create SmartLead client
    sl_client_id = body.get("smartlead_client_id")
    if not sl_client_id:
        try:
            _sl_rate.wait()
            sl_clients = requests.get(
                f"{SMARTLEAD_API}/client", params={"api_key": SMARTLEAD_KEY}, timeout=30
            ).json()
            name_lower = name.lower().strip()
            for c in sl_clients:
                cn = c["name"].lower().strip()
                if cn == name_lower or name_lower in cn or cn in name_lower:
                    sl_client_id = c["id"]
                    break
            if not sl_client_id:
                slug = name.lower().replace("'", "").replace(" ", "").replace("&", "")
                _sl_rate.wait()
                cr = requests.post(
                    f"{SMARTLEAD_API}/client/save",
                    params={"api_key": SMARTLEAD_KEY},
                    json={"name": name, "email": f"tht.{slug}.client@gmail.com",
                          "password": "THTclient2026!"},
                    timeout=30,
                )
                if cr.status_code == 201:
                    sl_client_id = cr.json().get("clientId")
        except Exception as e:
            print(f"[PIPELINE] SmartLead client lookup failed: {e}")

    photo_url = pipeline_engine.PHOTO_URLS.get(sender, pipeline_engine.PROFILE_PHOTO_URL)

    return {
        "domains": domains,
        "sender": sender,
        "group_name": name,
        "smartlead_client_id": sl_client_id,
        "tag_ids": tag_ids,
        "mailbox_ids": [],
        "smartlead_account_ids": {},
        "profile_photo_url": photo_url,
    }


# --- HTTP Server ---

class DashboardHandler(BaseHTTPRequestHandler):
    def _check_auth(self):
        """Simple password check via query param or cookie."""
        if not DASHBOARD_PASSWORD:
            return True
        parsed = urlparse(self.path)
        params = parse_qs(parsed.query)
        if params.get("pw", [None])[0] == DASHBOARD_PASSWORD:
            return True
        cookie = self.headers.get("Cookie", "")
        if f"dashboard_pw={DASHBOARD_PASSWORD}" in cookie:
            return True
        self.send_response(401)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(b"""<!DOCTYPE html><html><body style="background:#1a1a2e;color:#eee;font-family:sans-serif;display:flex;justify-content:center;align-items:center;height:100vh;">
        <form method="GET" style="text-align:center"><h2>THT Dashboard</h2><input name="pw" type="password" placeholder="Password" style="padding:8px;font-size:16px;border-radius:6px;border:1px solid #0f3460;background:#16213e;color:#eee;"><br><br>
        <button type="submit" style="padding:8px 24px;background:#0f3460;color:#eee;border:1px solid #1a5276;border-radius:6px;cursor:pointer;">Login</button></form></body></html>""")
        return False

    def do_GET(self):
        if self.path == "/healthz":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"ok")
            return
        if not self._check_auth():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        # Set auth cookie if password provided in URL
        pw = params.get("pw", [None])[0]

        if path == "/" or path == "/dashboard.html":
            self._serve_file("public/index.html", "text/html", set_cookie=pw)
        elif path.startswith("/css/") or path.startswith("/js/"):
            mime_types = {".css": "text/css", ".js": "application/javascript"}
            ext = os.path.splitext(path)[1]
            self._serve_file(path.lstrip("/"), mime_types.get(ext, "application/octet-stream"))
        elif path == "/headshots/sean_reynolds.png":
            self._serve_file("headshots/sean_reynolds.png", "image/png")
        elif path.startswith("/api/"):
            try:
                if path == "/api/overview":
                    self._json_response(api_overview())
                elif path == "/api/clients":
                    self._json_response(get_clients())
                elif path.startswith("/api/client/") and path.endswith("/accounts"):
                    client_id = path.split("/")[3]
                    self._json_response(api_client_accounts(client_id))
                elif path.startswith("/api/client/") and path.endswith("/trends-debug"):
                    client_id = path.split("/")[3]
                    self._json_response(debug_client_trends(client_id))
                elif path.startswith("/api/client/") and path.endswith("/trends"):
                    client_id = path.split("/")[3]
                    params = parse_qs(parsed.query)
                    days = int(params.get("days", [30])[0])
                    self._json_response(api_client_trends(client_id, days))
                elif path == "/api/unassigned":
                    self._json_response(api_unassigned())
                elif path == "/api/zapmail":
                    self._json_response(api_zapmail())
                elif path == "/api/zapmail/sync":
                    self._json_response(api_zapmail_sync())
                elif path == "/api/domains":
                    self._json_response(api_domains())
                elif path == "/api/domains/inventory":
                    self._json_response(api_domains_list())
                elif path == "/api/pipeline/active":
                    self._json_response(api_pipeline_active())
                elif path.startswith("/api/pipeline/") and len(path.split("/")) == 4:
                    pid = path.split("/")[3]
                    self._json_response(api_pipeline_detail(pid))
                elif path.startswith("/api/inbox/") and path.endswith("/campaigns"):
                    email = path.split("/")[3]
                    self._json_response(api_inbox_campaigns(email))
                elif path == "/api/wallet":
                    self._json_response(api_wallet())
                elif path == "/api/domain-inventory":
                    self._json_response(api_domain_inventory())
                elif path == "/api/placement-tests":
                    self._json_response(api_placement_tests())
                elif path == "/api/subscriptions":
                    self._json_response(api_subscriptions())
                elif path == "/api/domain-renewals":
                    self._json_response(api_domain_renewals())
                elif path == "/api/untagged-count":
                    self._json_response(api_untagged_count())
                elif path == "/api/replacements":
                    self._json_response(api_get_replacements())
                elif path == "/api/acquisition":
                    self._json_response(api_acquisition())
                elif path == "/api/acquisition-campaigns":
                    self._json_response(api_acquisition_campaigns())
                elif path == "/api/acquisition/assignments":
                    self._json_response(api_acquisition_assignments())
                elif path == "/api/generic-groups":
                    self._json_response(api_generic_groups())
                elif path == "/api/clients/list":
                    self._json_response(api_clients_list())
                elif path == "/api/rotation/status":
                    self._json_response(api_rotation_status())
                elif path == "/api/debug/supabase":
                    self._json_response(api_debug_supabase())
                elif path == "/api/inbox-history":
                    self._json_response(inbox_history.query_history(params))
                elif path == "/api/snapshot":
                    self._json_response(marsha.run_snapshot_check(get_all_accounts()))
                elif path == "/api/setup-pipelines":
                    pipelines = store.list_setup_pipelines()
                    self._json_response({"pipelines": pipelines})
                elif path.startswith("/api/setup-pipeline/"):
                    pid = path.split("/")[-1]
                    p = store.get_setup_pipeline(pid)
                    if p:
                        self._json_response(p)
                    else:
                        self._json_response({"error": "not found"}, 404)
                elif path == "/api/next-generic-name":
                    self._json_response({"name": next_generic_name()})
                elif path == "/api/supabase-config":
                    self._json_response({"url": store.SUPABASE_URL, "key": store.SUPABASE_KEY})
                elif path == "/api/generic-groups-status":
                    status_file = os.path.join(os.path.dirname(__file__), "generic_groups_status.json")
                    state_file = os.path.join(os.path.dirname(__file__), "generic_groups_state.json")
                    result = {"running": False, "step": "unknown", "progress": 0, "detail": "", "completed_steps": []}
                    if os.path.exists(state_file):
                        with open(state_file) as f:
                            state = json.load(f)
                        result["completed_steps"] = state.get("completed_steps", [])
                    if os.path.exists(status_file):
                        with open(status_file) as f:
                            status = json.load(f)
                        result.update(status)
                        result["running"] = status.get("step") != "complete"
                    self._json_response(result)
                elif path == "/api/aging-pool":
                    self._json_response(api_aging_pool())
                else:
                    self._error(404, "Not found")
            except Exception as e:
                import traceback
                tb = traceback.format_exc()
                print(f"API ERROR on {path}: {tb}")
                self._json_response({"error": str(e), "traceback": tb}, 500)
        else:
            self._error(404, "Not found")

    def do_POST(self):
        if not self._check_auth():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        content_length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(content_length)) if content_length else {}

        if path == "/api/assign":
            account_ids = body.get("account_ids", [])
            client_id = body.get("client_id")
            if not account_ids or not client_id:
                self._error(400, "account_ids and client_id required")
                return
            result = assign_accounts_to_client(account_ids, client_id)
            self._json_response(result)
        elif path == "/api/zapmail/cancel":
            domain_ids = body.get("domain_ids", [])
            if not domain_ids:
                self._error(400, "domain_ids required")
                return
            result = zm_delete_domains(domain_ids)
            self._json_response(result)
        elif path == "/api/domains/auto-renew":
            domain = body.get("domain", "")
            registrar = body.get("registrar", "").lower()
            enabled = body.get("enabled", False)
            if not domain or not registrar:
                self._error(400, "domain and registrar required")
                return
            if registrar == "porkbun":
                result = porkbun_set_auto_renew(domain, enabled)
            elif registrar == "spaceship":
                result = spaceship_set_auto_renew(domain, enabled)
            else:
                result = {"success": False, "message": f"{registrar} auto-renew toggle not supported via API"}
            self._json_response(result)
        elif path == "/api/domains/bulk-auto-renew":
            domains = body.get("domains", [])
            enabled = body.get("enabled", False)
            if not domains:
                self._error(400, "domains list required")
                return
            def _bulk_toggle():
                results = {"success": 0, "failed": 0, "errors": []}
                for d in domains:
                    name = d.get("domain", "")
                    reg = d.get("registrar", "").lower()
                    try:
                        if reg == "spaceship":
                            r = spaceship_set_auto_renew(name, enabled)
                        elif reg == "porkbun":
                            r = porkbun_set_auto_renew(name, enabled)
                        else:
                            r = {"success": False, "message": "unsupported"}
                        if r["success"]:
                            results["success"] += 1
                        else:
                            results["failed"] += 1
                            if len(results["errors"]) < 5:
                                results["errors"].append(f"{name}: {r.get('message','')}")
                    except Exception as e:
                        results["failed"] += 1
                        if len(results["errors"]) < 5:
                            results["errors"].append(f"{name}: {e}")
                    time.sleep(0.5)
                return results
            result = _bulk_toggle()
            self._json_response(result)
        elif path == "/api/pipeline/new-client":
            result = api_pipeline_new_client(body)
            self._json_response(result, 400 if "error" in result else 200)
        elif path == "/api/pipeline/replacement":
            result = api_pipeline_replacement(body)
            self._json_response(result, 400 if "error" in result else 200)
        elif path == "/api/pipeline/new-acquisition":
            result = api_pipeline_new_acquisition(body)
            self._json_response(result, 400 if "error" in result else 200)
        elif path == "/api/pipeline/retry":
            result = api_pipeline_retry(body)
            self._json_response(result, 400 if "error" in result else 200)
        elif path == "/api/pipeline/skip-step":
            result = api_pipeline_skip_step(body)
            self._json_response(result, 400 if "error" in result else 200)
        elif path == "/api/client/pause-monitor":
            client_name = body.get("client_name", "")
            paused = body.get("paused", True)
            if not client_name:
                self._error(400, "client_name required")
                return
            try:
                state = store.get_state("paused_clients") or {"clients": []}
                clients_list = state.get("clients", [])
                if paused and client_name not in clients_list:
                    clients_list.append(client_name)
                elif not paused and client_name in clients_list:
                    clients_list.remove(client_name)
                store.set_state("paused_clients", {"clients": clients_list})
                self._json_response({"ok": True, "paused_clients": clients_list})
            except Exception as e:
                self._json_response({"error": str(e)}, 500)
        elif path == "/api/client/archive":
            client_name = body.get("client_name", "")
            archived = body.get("archived", True)
            if not client_name:
                self._error(400, "client_name required")
                return
            try:
                state = store.get_state("archived_clients") or {"clients": []}
                clients_list = state.get("clients", [])
                if archived and client_name not in clients_list:
                    clients_list.append(client_name)
                    # Also pause monitor when archiving
                    pause_state = store.get_state("paused_clients") or {"clients": []}
                    pause_list = pause_state.get("clients", [])
                    if client_name not in pause_list:
                        pause_list.append(client_name)
                        store.set_state("paused_clients", {"clients": pause_list})
                elif not archived and client_name in clients_list:
                    clients_list.remove(client_name)
                store.set_state("archived_clients", {"clients": clients_list})
                invalidate_cache()
                self._json_response({"ok": True, "archived_clients": clients_list})
            except Exception as e:
                self._json_response({"error": str(e)}, 500)
        elif path == "/api/client/set-target-volume":
            client_name = body.get("client_name", "")
            volume = body.get("target_volume", 0)
            if not client_name:
                self._error(400, "client_name required")
                return
            try:
                targets = store.get_state("target_volumes") or {}
                targets[client_name] = int(volume)
                store.set_state("target_volumes", targets)
                self._json_response({"ok": True, "client_name": client_name, "target_volume": int(volume)})
            except Exception as e:
                self._json_response({"error": str(e)}, 500)
        elif path == "/api/pipeline/assign-client":
            pipeline_id = body.get("pipeline_id")
            client_name = body.get("client_name", "").strip()
            forwarding_domain = body.get("forwarding_domain", "").strip()
            is_new_client = body.get("is_new_client", False)
            ab_group = body.get("ab_group", "A")
            if not pipeline_id or not client_name or not forwarding_domain:
                self._error(400, "pipeline_id, client_name, and forwarding_domain required")
                return
            # SSE streaming response
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            def write_fn(data):
                self.wfile.write(data.encode() if isinstance(data, str) else data)
                self.wfile.flush()
            try:
                assign_client_sse({
                    "pipeline_id": pipeline_id,
                    "client_name": client_name,
                    "forwarding_domain": forwarding_domain,
                    "is_new_client": is_new_client,
                    "ab_group": ab_group,
                }, write_fn)
            except Exception as e:
                error_data = json.dumps({"step": 0, "status": "error", "message": str(e)})
                self.wfile.write(f"data: {error_data}\n\n".encode())
                self.wfile.flush()
        elif path == "/api/client/delete-infra":
            client_id = body.get("client_id")
            client_name = body.get("client_name", "").strip()
            if not client_id or not client_name:
                self._error(400, "client_id and client_name required")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            def write_fn(data):
                self.wfile.write(data.encode() if isinstance(data, str) else data)
                self.wfile.flush()
            try:
                delete_client_infra_sse({
                    "client_id": client_id,
                    "client_name": client_name,
                }, write_fn)
            except Exception as e:
                error_data = json.dumps({"step": 0, "status": "error", "message": str(e)})
                self.wfile.write(f"data: {error_data}\n\n".encode())
                self.wfile.flush()
        elif path == "/api/client/transition":
            client_id = body.get("client_id")
            client_name = body.get("client_name", "").strip()
            new_client_name = body.get("new_client_name", "").strip()
            forwarding_domain = body.get("forwarding_domain", "").strip()
            is_new_client = body.get("is_new_client", False)
            if not client_id or not client_name or not new_client_name or not forwarding_domain:
                self._error(400, "client_id, client_name, new_client_name, and forwarding_domain required")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            def write_fn(data):
                self.wfile.write(data.encode() if isinstance(data, str) else data)
                self.wfile.flush()
            try:
                transition_client_sse({
                    "client_id": client_id,
                    "client_name": client_name,
                    "new_client_name": new_client_name,
                    "forwarding_domain": forwarding_domain,
                    "is_new_client": is_new_client,
                }, write_fn)
            except Exception as e:
                error_data = json.dumps({"step": 0, "status": "error", "message": str(e)})
                self.wfile.write(f"data: {error_data}\n\n".encode())
                self.wfile.flush()
        elif path == "/api/inbox/remove-from-campaign":
            result = api_remove_from_campaign(body)
            invalidate_cache()
            self._json_response(result)
        elif path == "/api/inbox/remove-from-all-campaigns":
            result = api_remove_from_all_campaigns(body)
            invalidate_cache()
            self._json_response(result)
        elif path == "/api/rotation/swap":
            client_name = body.get("client_name", "")
            if not client_name:
                self._error(400, "client_name required")
                return
            result = swap_client_group(client_name)
            if result.get("ok"):
                store.set_state(f"realloc_reminder_{client_name}", {
                    "client_name": client_name,
                    "new_group": result["new_group"],
                    "swap_date": datetime.now().isoformat(),
                    "dismissed": False,
                })
            self._json_response(result, 400 if "error" in result else 200)
        elif path == "/api/rotation/swap-all":
            rotations = store.get_all_rotations()
            # Skip archived clients
            try:
                arch_state = store.get_state("archived_clients") or {"clients": []}
                arch_set = set(arch_state.get("clients", []))
            except Exception:
                arch_set = set()
            results = []
            for rot in rotations:
                if rot["client_name"] in arch_set:
                    continue
                result = swap_client_group(rot["client_name"])
                results.append(result)
            self._json_response({"results": results})
        elif path == "/api/rotation/dismiss-reminder":
            client_name = body.get("client_name", "")
            store.set_state(f"realloc_reminder_{client_name}", {
                "dismissed": True,
            })
            self._json_response({"ok": True})
        elif path == "/api/setup-pipeline/create":
            if body.get("type") == "generic":
                domain_count = len([d.strip() for d in body.get("domains", "").split("\n") if d.strip()])
                if domain_count != 14:
                    self._json_response({
                        "error": f"Generic groups must have exactly 14 domains (got {domain_count}). Standard: 14 domains / 42 accounts.",
                    }, status=400)
                    return
            try:
                config = build_pipeline_config(body)
                pid = pipeline_engine.create_and_start(
                    body.get("name", ""), body.get("type", "generic"), config
                )
                self._json_response({"id": pid, "status": "running"})
            except Exception as e:
                self._json_response({"error": str(e)}, 500)
        elif path == "/api/setup-pipeline/retry":
            pid = body.get("pipeline_id", "")
            ok = pipeline_engine.retry_failed_step(pid)
            self._json_response({"ok": ok})
        elif path == "/api/acquisition/assign-campaign":
            result = api_assign_group_campaign(body)
            self._json_response(result, 400 if "error" in result else 200)
        elif path == "/api/aging-pool/add":
            result = api_aging_pool_add(body)
            self._json_response(result, 400 if "error" in result else 200)
        elif path == "/api/aging-pool/activate":
            result = api_aging_pool_activate(body)
            self._json_response(result, 400 if "error" in result else 200)
        elif path == "/api/replacements":
            result = api_create_replacement(body)
            self._json_response(result, 400 if "error" in result else 200)
        elif path == "/api/replacements/update":
            result = api_update_replacement(body)
            self._json_response(result, 400 if "error" in result else 200)
        elif path == "/api/replacements/delete":
            result = api_delete_replacement(body)
            self._json_response(result, 400 if "error" in result else 200)
        else:
            self._error(404, "Not found")

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def _json_response(self, data, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def _serve_file(self, filename, content_type, set_cookie=None):
        filepath = SCRIPT_DIR / filename
        if filepath.exists():
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            if set_cookie and DASHBOARD_PASSWORD:
                self.send_header("Set-Cookie", f"dashboard_pw={set_cookie}; Path=/; Max-Age=2592000; SameSite=Strict")
            self.end_headers()
            self.wfile.write(filepath.read_bytes())
        else:
            self._error(404, f"{filename} not found")

    def _error(self, status, message):
        self._json_response({"error": message}, status)

    def log_message(self, format, *args):
        pass


def cleanup_stuck_pipelines():
    """Mark any 'running' pipelines as error on startup (they were abandoned by a previous instance)."""
    try:
        rows = store._request("GET", "/pipelines", params={"select": "id,data,status", "status": "eq.running"})
        for row in rows:
            data = json.loads(row["data"])
            data["status"] = "error"
            data["errors"] = data.get("errors", []) + ["Server restarted — pipeline interrupted"]
            store._request("POST", "/pipelines", json_body={
                "id": row["id"],
                "data": json.dumps(data),
                "status": "error",
                "client_name": data.get("client_name", ""),
                "pipeline_type": data.get("type", ""),
                "updated_at": data.get("updated_at", ""),
            }, headers={"Prefer": "resolution=merge-duplicates"})
        if rows:
            print(f"Cleaned up {len(rows)} stuck pipelines from previous instance")
    except Exception as e:
        print(f"Warning: could not clean up stuck pipelines: {e}")


def _deferred_init():
    """Run expensive initialization after the HTTP server is already listening."""
    try:
        print("Cleaning up stuck pipelines...", flush=True)
        cleanup_stuck_pipelines()
        print("Cleanup done", flush=True)

        is_render = bool(os.environ.get("PORT")) and not os.environ.get("ENABLE_MONITOR")
        if not is_render:
            start_monitor_thread()
            print("Infrastructure monitor started (checking every 4 hours)", flush=True)
        else:
            print("Infrastructure monitor DISABLED (Render free tier)", flush=True)

        configure_sync(
            _compute_overview,
            _compute_acquisition,
            _compute_client_accounts,
            sync_spaceship_to_sheet,
            _check_inbox_group_drift,
        )
        start_sync_thread()
        print("SmartLead + Spaceship background sync started (every 2 minutes)", flush=True)

        pipeline_engine.resume_running_pipelines()
        print("Setup pipeline resume check complete", flush=True)

        try:
            snap = marsha.run_snapshot_check(get_all_accounts())
            print(f"Marsha snapshot: {snap.get('accounts', 0)} accounts, {snap.get('diffs', 0)} diffs", flush=True)
        except Exception as e:
            print(f"Marsha snapshot failed (non-critical): {e}", flush=True)

        print("Deferred initialization complete", flush=True)
    except Exception as e:
        print(f"Deferred init error (non-fatal): {e}", flush=True)


def main():
    port = int(os.environ.get("PORT", sys.argv[1] if len(sys.argv) > 1 else 8099))
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"

    class ThreadedServer(ThreadingMixIn, HTTPServer):
        daemon_threads = True

    server = ThreadedServer((host, port), DashboardHandler)
    print(f"Dashboard running at http://{host}:{port}", flush=True)

    threading.Thread(target=_deferred_init, daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
        server.server_close()


if __name__ == "__main__":
    main()
