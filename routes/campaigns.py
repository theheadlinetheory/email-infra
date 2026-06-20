"""Campaign and acquisition route handlers for the THT dashboard.

Extracted from dashboard.py. Depends on:
- dashboard (lazy import): get_all_accounts, group_accounts_by_tag,
  _global_campaign_counts, _global_campaign_details
- routes.groups: _compute_group_stats, _enrich_groups_with_campaigns,
  get_global_campaign_details, _global_campaign_counts, _global_campaign_details
- clients.smartlead: sl_rest_limiter (_sl_rate), SMARTLEAD_API, SMARTLEAD_KEY
- db (as store): cache_get, set_state, get_all_inbox_groups, get_inbox_group_by_tag,
  check_campaign_exclusivity, log_inbox_events, update_inbox_group
- cache: patch_campaign_cache_assign, patch_campaign_cache_unassign
- health: get_health_metrics
- tag_utils: parse_group_tag, get_group_tag_from_account
- pipeline: load_all_pipelines, save_pipeline, run_pipeline_steps
"""

import os
import threading
import time
from datetime import datetime

import requests

import db as store
from cache import patch_campaign_cache_assign, patch_campaign_cache_unassign
from clients.smartlead import (
    sl_rest_limiter as _sl_rate,
    SMARTLEAD_API,
    SMARTLEAD_KEY,
)
from health import get_health_metrics
from tag_utils import parse_group_tag, get_group_tag_from_account
from pipeline import load_all_pipelines, save_pipeline, run_pipeline_steps
from routes.groups import (
    _compute_group_stats, _enrich_groups_with_campaigns,
    get_global_campaign_details,
    _global_campaign_counts, _global_campaign_details,
)


# ---------------------------------------------------------------------------
# Campaign cache (module-level, mirrors the one in dashboard.py)
# ---------------------------------------------------------------------------

_acq_campaigns_cache = {"data": [], "time": 0}


# ---------------------------------------------------------------------------
# Acquisition API handlers
# ---------------------------------------------------------------------------

def api_acquisition():
    """Acquisition inbox groups with health metrics and campaign assignments."""
    try:
        cached, synced_at = store.cache_get("acquisition")
        if cached and cached.get("total_groups", 0) > 0:
            cached["_cached"] = True
            cached["_synced_at"] = synced_at
            return cached
    except Exception:
        pass
    if os.environ.get("VERCEL"):
        return {
            "groups": [],
            "total_groups": 0,
            "total_accounts": 0,
            "_cached": False,
            "message": "Cache empty — run sync locally",
        }
    return _compute_acquisition()


def _compute_acquisition():
    """Compute acquisition data live from SmartLead."""
    import dashboard as _dash

    all_accounts = _dash.get_all_accounts()
    health = get_health_metrics()

    # Group ALL accounts by their tag, then filter for acquisition
    tag_groups = _dash.group_accounts_by_tag(all_accounts)

    groups = []
    group_emails = {}  # group name → list of emails (for campaign cross-ref)
    total_accounts = 0
    for tag_name in sorted(tag_groups.keys()):
        if tag_name == "__untagged__":
            continue
        parsed = parse_group_tag(tag_name)
        if parsed["role"] != "acquisition":
            continue
        accs = tag_groups[tag_name]
        total_accounts += len(accs)
        group_id = accs[0].get("client_id", 0) if accs else 0
        groups.append(_compute_group_stats(tag_name, group_id, accs, health))
        group_emails[tag_name] = [a.get("from_email", "") for a in accs]

    # Enrich groups with campaign assignment data
    conflicts = _enrich_groups_with_campaigns(groups, group_emails)

    # Find active acquisition campaigns with no inboxes assigned
    empty_campaigns = _find_empty_acquisition_campaigns()

    # Find unassigned acquisition inboxes (headlinetheory domains not in any acq group)
    acq_tagged_ids = set()
    for tag_name, accs in tag_groups.items():
        parsed = parse_group_tag(tag_name)
        if parsed["role"] == "acquisition":
            acq_tagged_ids.update(a["id"] for a in accs)

    unassigned_acq = []
    for a in all_accounts:
        email = a.get("from_email", "")
        domain = email.split("@")[-1] if "@" in email else ""
        if "headlinetheory" not in domain:
            continue
        name_lower = (a.get("from_name") or email.split("@")[0]).lower()
        if "aidan" not in name_lower and "lars" not in name_lower:
            continue
        if a["id"] in acq_tagged_ids:
            continue
        wd = a.get("warmup_details") or {}
        unassigned_acq.append({
            "id": a["id"],
            "email": email,
            "domain": domain,
            "from_name": a.get("from_name", ""),
            "client_id": a.get("client_id"),
            "warmup_status": wd.get("status", "UNKNOWN"),
            "warmup_reputation": wd.get("warmup_reputation", "?"),
            "smtp_ok": a.get("is_smtp_success", False),
        })

    # Add drift flags from inbox_groups source of truth
    drift_alerts = []
    try:
        ig_groups = store.get_all_inbox_groups()
        for ig in ig_groups:
            if ig.get("drift_flags"):
                drift_alerts.append({
                    "group_letter": ig["group_letter"],
                    "batch": ig["batch"],
                    "smartlead_client_name": ig["smartlead_client_name"],
                    "assigned_client": ig.get("assigned_client"),
                    "flags": ig["drift_flags"],
                })
    except Exception:
        pass

    return {
        "groups": groups,
        "total_accounts": total_accounts,
        "total_groups": len(groups),
        "campaign_conflicts": conflicts,
        "empty_campaigns": empty_campaigns,
        "unassigned_acq": unassigned_acq,
        "drift_alerts": drift_alerts,
        "generated_at": datetime.now().isoformat(),
    }


def api_inbox_groups():
    """Return all inbox groups from Supabase — the source of truth.

    No SmartLead API calls. Fast, reliable, always available.
    """
    groups = store.get_all_inbox_groups()

    client_groups = [g for g in groups if g.get("assigned_client")]
    generic_groups = [g for g in groups if not g.get("assigned_client") and g["group_letter"].startswith("GEN")]
    acq_groups = [g for g in groups if g["group_letter"].startswith("ACQ")]
    other_groups = [g for g in groups if not g.get("assigned_client")
                    and not g["group_letter"].startswith(("GEN", "ACQ"))
                    and g["group_letter"] not in ("KAY", "GM", "TROPICAL", "DENAIR")]

    drift_count = sum(1 for g in groups if g.get("drift_flags"))

    return {
        "client_groups": client_groups,
        "generic_groups": generic_groups + other_groups,
        "acquisition_groups": acq_groups,
        "total_groups": len(groups),
        "total_accounts": sum(len(g.get("account_ids") or []) for g in groups),
        "drift_count": drift_count,
        "generated_at": datetime.now().isoformat(),
    }


def api_acquisition_assignments():
    """Return the group→campaign assignment table for the Acquisition tab.

    Reads live data from SmartLead and merges with Supabase-persisted state.
    Returns a flat list suitable for a simple 3-column UI table.
    """
    acq_data = api_acquisition()
    groups = acq_data.get("groups", [])

    # Build the flat table
    rows = []
    total_volume = 0
    for g in groups:
        active = g.get("active_campaigns") or []
        paused = g.get("paused_campaigns") or []
        campaign = active[0] if len(active) == 1 else None
        status = "ACTIVE" if campaign else ("CONFLICT" if len(active) > 1 else "Available")
        if status == "Available" and paused:
            status = "PAUSED"
            campaign = paused[0]

        row = {
            "group": g["name"],
            "group_id": g["id"],
            "accounts": g["accounts"],
            "daily_capacity": g["daily_capacity"],
            "campaign_id": campaign["id"] if campaign else None,
            "campaign_name": campaign["name"] if campaign else None,
            "status": status,
            "conflict_campaigns": [c["name"] for c in active] if len(active) > 1 else [],
            "avg_bounce_rate": g.get("avg_bounce_rate"),
            "avg_reply_rate": g.get("avg_reply_rate"),
            "health_score": g.get("health_score"),
        }
        if status == "ACTIVE":
            total_volume += g["daily_capacity"]
        rows.append(row)

    # Sort: ACTIVE first, then CONFLICT, then PAUSED, then Available
    order = {"ACTIVE": 0, "CONFLICT": 1, "PAUSED": 2, "Available": 3}
    rows.sort(key=lambda r: (order.get(r["status"], 9), r["group"]))

    # Persist current state to Supabase
    state = {
        r["group"]: {
            "campaign_id": r["campaign_id"],
            "campaign_name": r["campaign_name"],
            "status": r["status"],
        }
        for r in rows
    }
    try:
        store.set_state("acquisition_assignments", state)
    except Exception:
        pass

    return {
        "rows": rows,
        "total_volume": total_volume,
        "total_groups": len(rows),
        "active_groups": sum(1 for r in rows if r["status"] == "ACTIVE"),
        "available_groups": sum(1 for r in rows if r["status"] == "Available"),
        "conflicts": sum(1 for r in rows if r["status"] == "CONFLICT"),
    }


def _find_empty_acquisition_campaigns():
    """Find ACTIVE acquisition campaigns that have zero email accounts assigned."""
    campaign_details = get_global_campaign_details()

    # Invert: campaign_id → set of emails
    campaign_accounts = {}
    for email, camps in campaign_details.items():
        for c in camps:
            campaign_accounts.setdefault(c["id"], set()).add(email)

    # Get all campaigns to find acquisition ones
    try:
        _sl_rate.wait()
        r = requests.get(
            f"{SMARTLEAD_API}/campaigns?api_key={SMARTLEAD_KEY}",
            timeout=60,
        )
        campaigns = r.json() if r.status_code == 200 else []
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
        return []

    empty = []
    for c in campaigns:
        if c.get("status") != "ACTIVE":
            continue
        if "acquisition" not in c.get("name", "").lower():
            continue
        account_count = len(campaign_accounts.get(c["id"], set()))
        if account_count == 0:
            empty.append({"id": c["id"], "name": c.get("name", "")})
    return empty


def api_acquisition_campaigns():
    """Return campaigns with 'acquisition' in the name, for dropdown assignment."""
    now = time.time()
    if _acq_campaigns_cache["data"] and now - _acq_campaigns_cache["time"] < 300:
        return {"campaigns": _acq_campaigns_cache["data"]}
    try:
        _sl_rate.wait()
        r = requests.get(
            f"{SMARTLEAD_API}/campaigns?api_key={SMARTLEAD_KEY}",
            timeout=60,
        )
        if r.status_code == 429:
            # Return cached data if rate limited
            if _acq_campaigns_cache["data"]:
                return {"campaigns": _acq_campaigns_cache["data"], "error": "rate_limited_using_cache"}
            return {"campaigns": [], "error": "rate_limited"}
        campaigns = r.json() if r.status_code == 200 else []
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
        if _acq_campaigns_cache["data"]:
            return {"campaigns": _acq_campaigns_cache["data"], "error": "timeout_using_cache"}
        return {"campaigns": [], "error": "timeout"}

    acq_campaigns = []
    for c in campaigns:
        name = c.get("name", "")
        if "acquisition" not in name.lower():
            continue
        acq_campaigns.append({
            "id": c["id"],
            "name": name,
            "status": c.get("status", ""),
        })

    # Sort: ACTIVE first, then PAUSED, then others, alphabetically within each
    status_order = {"ACTIVE": 0, "PAUSED": 1}
    acq_campaigns.sort(key=lambda c: (status_order.get(c["status"], 9), c["name"]))
    _acq_campaigns_cache["data"] = acq_campaigns
    _acq_campaigns_cache["time"] = now
    return {"campaigns": acq_campaigns}


def api_assign_group_campaign(body):
    """Assign a group's accounts to a campaign (or unassign from one).

    Body: {group_client_id, group_name, campaign_id, campaign_name, action: "assign"|"unassign"}
    """
    import dashboard as _dash

    group_client_id = body.get("group_client_id")
    group_name = body.get("group_name", "")
    campaign_id = body.get("campaign_id")
    campaign_name = body.get("campaign_name", "")
    action = body.get("action", "assign")

    if not group_client_id or not campaign_id:
        return {"error": "group_client_id and campaign_id required"}

    # Get accounts for this group by tag
    all_accounts = _dash.get_all_accounts()
    tag_groups = _dash.group_accounts_by_tag(all_accounts)
    group_accounts = tag_groups.get(group_name, [])

    if not group_accounts:
        return {"error": f"No accounts found for group {group_name or group_client_id}"}

    account_ids = [a["id"] for a in group_accounts]

    group_tag = get_group_tag_from_account(group_accounts[0]) if group_accounts else None
    ig = store.get_inbox_group_by_tag(group_tag) if group_tag else None

    if action == "assign":
        # Exclusivity check: use Supabase inbox_groups as source of truth
        if ig:
            conflict = store.check_campaign_exclusivity(ig["id"], campaign_id)
            if conflict:
                return {
                    "error": f"Group is already active in campaign {conflict['conflicting_campaign_id']}. Remove it first.",
                }

        # Add accounts to campaign (with retry on rate limit)
        for attempt in range(3):
            _sl_rate.wait()
            r = requests.post(
                f"{SMARTLEAD_API}/campaigns/{campaign_id}/email-accounts?api_key={SMARTLEAD_KEY}",
                json={"email_account_ids": account_ids},
                timeout=60,
            )
            if r.status_code == 200:
                # Optimistically patch campaign caches instead of invalidating
                # (avoids slow re-fetch that often hits rate limits)
                patch_campaign_cache_assign(
                    campaign_id,
                    campaign_name or "",
                    group_accounts,
                    _global_campaign_counts["data"],
                    _global_campaign_details["data"],
                )
                store.log_inbox_events([{
                    "account_id": a["id"], "email": a.get("from_email", ""),
                    "event_type": "campaign_assign",
                    "old_value": None,
                    "new_value": {"campaign_id": campaign_id, "group": group_name},
                } for a in group_accounts])
                if ig:
                    store.update_inbox_group(ig["id"], campaign_ids=[campaign_id], status="active")
                return {"ok": True, "action": "assigned", "accounts": len(account_ids)}
            if r.status_code == 429 and attempt < 2:
                time.sleep(30)
                continue
            return {"error": f"SmartLead error: {r.status_code} {r.text[:200]}"}

    elif action == "unassign":
        # Remove accounts from campaign (with retry on rate limit)
        for attempt in range(3):
            _sl_rate.wait()
            r = requests.delete(
                f"{SMARTLEAD_API}/campaigns/{campaign_id}/email-accounts?api_key={SMARTLEAD_KEY}",
                json={"email_account_ids": account_ids},
                timeout=60,
            )
            if r.status_code == 429 and attempt < 2:
                time.sleep(30)
                continue
            break
        if r.status_code == 200:
            patch_campaign_cache_unassign(
                campaign_id,
                group_accounts,
                _global_campaign_counts["data"],
                _global_campaign_details["data"],
            )
            store.log_inbox_events([{
                "account_id": a["id"], "email": a.get("from_email", ""),
                "event_type": "campaign_unassign",
                "old_value": {"campaign_id": campaign_id, "group": group_name},
                "new_value": None,
            } for a in group_accounts])
            if ig:
                store.update_inbox_group(ig["id"], campaign_ids=[], status="ready")
            return {"ok": True, "action": "unassigned", "accounts": len(account_ids)}
        return {"error": f"SmartLead error: {r.status_code} {r.text[:200]}"}

    return {"error": f"Unknown action: {action}"}


def api_inbox_campaigns(email):
    """List active campaigns containing this inbox."""
    _sl_rate.wait()
    r = requests.get(f"{SMARTLEAD_API}/campaign?api_key={SMARTLEAD_KEY}", timeout=30)
    campaigns = r.json() if r.status_code == 200 else []
    active = [c for c in campaigns if c.get("status") == "ACTIVE"]

    found = []
    for camp in active:
        _sl_rate.wait()
        cr = requests.get(
            f"{SMARTLEAD_API}/campaigns/{camp['id']}/email-accounts?api_key={SMARTLEAD_KEY}",
            timeout=30,
        )
        if cr.status_code == 200:
            accs = cr.json() if isinstance(cr.json(), list) else []
            for a in accs:
                if a.get("from_email") == email:
                    found.append({"campaign_id": camp["id"], "campaign_name": camp["name"]})
                    break

    return {"email": email, "campaigns": found}


def api_remove_from_campaign(body):
    """Remove an email account from a specific campaign."""
    email = body.get("email", "")
    campaign_id = body.get("campaign_id")
    if not email or not campaign_id:
        return {"error": "email and campaign_id required"}

    _sl_rate.wait()
    cr = requests.get(
        f"{SMARTLEAD_API}/campaigns/{campaign_id}/email-accounts?api_key={SMARTLEAD_KEY}",
        timeout=30,
    )
    if cr.status_code != 200:
        return {"error": "Failed to get campaign accounts"}

    accs = cr.json() if isinstance(cr.json(), list) else []
    acc_id = None
    for a in accs:
        if a.get("from_email") == email:
            acc_id = a.get("id")
            break

    if not acc_id:
        return {"error": f"{email} not found in campaign {campaign_id}"}

    _sl_rate.wait()
    dr = requests.delete(
        f"{SMARTLEAD_API}/campaigns/{campaign_id}/email-accounts?api_key={SMARTLEAD_KEY}",
        json={"email_account_ids": [acc_id]},
        timeout=30,
    )
    return {"success": dr.status_code == 200, "email": email, "campaign_id": campaign_id}


def api_remove_from_all_campaigns(body):
    """Remove an email account from all active campaigns."""
    email = body.get("email", "")
    if not email:
        return {"error": "email required"}

    campaigns_data = api_inbox_campaigns(email)
    results = []
    for camp in campaigns_data["campaigns"]:
        result = api_remove_from_campaign({"email": email, "campaign_id": camp["campaign_id"]})
        results.append(result)

    # If this inbox is in a pipeline awaiting removal, resume the pipeline
    all_p = load_all_pipelines()
    for p in all_p:
        if p.get("status") == "awaiting_removal" and p.get("pending_removals"):
            if email in p["pending_removals"]:
                del p["pending_removals"][email]
                if not p["pending_removals"]:
                    p["status"] = "running"
                    next_idx = p["steps"].index("check_campaigns") + 1
                    if next_idx < len(p["steps"]):
                        p["current_step"] = p["steps"][next_idx]
                    save_pipeline(p)
                    threading.Thread(target=run_pipeline_steps, args=(p,), daemon=True).start()
                else:
                    save_pipeline(p)

    return {"email": email, "removed_from": len(results), "results": results}
