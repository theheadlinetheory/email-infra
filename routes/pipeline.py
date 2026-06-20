"""Pipeline route handlers for the THT dashboard.

Extracted from dashboard.py. Depends on:
- pipeline: create_pipeline, load_pipeline, load_all_pipelines,
  run_pipeline_steps, save_pipeline
- pipeline_engine: create_and_start, retry_failed_step, PHOTO_URLS, PROFILE_PHOTO_URL
- sheets: get_available_domains
- setup: calculate_infra, find_existing_config
- clients.smartlead: sl_get_all_tags, sl_find_or_create_tag, sl_rest_limiter,
  SMARTLEAD_API, SMARTLEAD_KEY
- db (as store): _request
- json, threading, datetime
"""

import json
import threading
from datetime import datetime

import requests

import db as store
import pipeline_engine
from clients.smartlead import (
    sl_get_all_tags,
    sl_find_or_create_tag,
    sl_rest_limiter as _sl_rate,
    SMARTLEAD_API,
    SMARTLEAD_KEY,
)
from pipeline import (
    create_pipeline,
    load_pipeline,
    load_all_pipelines,
    run_pipeline_steps,
    save_pipeline,
)
from setup import calculate_infra, find_existing_config
from sheets import get_available_domains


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
