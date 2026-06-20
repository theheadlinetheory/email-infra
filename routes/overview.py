"""Overview and client-level route handlers for the THT dashboard.

Extracted from dashboard.py. Depends on:
- dashboard (lazy import): get_clients, get_all_accounts, get_accounts_by_client,
  get_global_campaign_counts, get_global_campaign_details, CRM_SUPABASE_URL,
  CRM_SUPABASE_KEY
- health: parse_rate, calculate_health_score, group_accounts_by_domain,
  get_health_metrics, get_warmup_start_dates
- db (as store): cache_get, get_state, get_all_inbox_groups, update_inbox_group,
  log_group_event, SUPABASE_KEY, SUPABASE_URL
- tag_utils: parse_group_tag, get_group_tag_from_account
"""

import base64
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import requests

import db as store
from health import (
    parse_rate,
    calculate_health_score,
    group_accounts_by_domain,
    get_health_metrics,
    get_warmup_start_dates,
)
from tag_utils import parse_group_tag, get_group_tag_from_account


# ---------------------------------------------------------------------------
# CRM client name helpers
# ---------------------------------------------------------------------------

_crm_client_cache = {"names": [], "fetched_at": 0}

_CLIENT_NAME_ALIASES = {
    "tropical landscaping": "tropical landscape",
    "rockpave": "rock pave",
    "gm landscaping": "gm landscaping & design",
}


def _normalize_client_name(name):
    """Strip common suffixes for fuzzy matching."""
    n = re.sub(
        r'\s+(llc|inc\.?|construction|landscaping\s+inc\.?|a|b)\s*$',
        '',
        name.lower().strip(),
        flags=re.IGNORECASE,
    )
    n = re.sub(r'[,.]', '', n)
    n = re.sub(r'\s+', ' ', n).strip()
    return _CLIENT_NAME_ALIASES.get(n, n)


def get_crm_client_names():
    """Fetch active client names from CRM Supabase. Cached 10 minutes. Fails silently."""
    if time.time() - _crm_client_cache["fetched_at"] < 600 and _crm_client_cache["names"]:
        return _crm_client_cache["names"]
    # Import lazily to avoid circular dependency with dashboard.py
    import dashboard as _dash
    crm_url = _dash.CRM_SUPABASE_URL
    crm_key = _dash.CRM_SUPABASE_KEY
    if not crm_url or not crm_key:
        return []
    try:
        r = requests.get(
            f"{crm_url}/rest/v1/clients?select=name",
            headers={"apikey": crm_key, "Authorization": f"Bearer {crm_key}"},
            timeout=10,
        )
        if r.status_code == 200:
            names = [c["name"].strip() for c in r.json() if c.get("name")]
            _crm_client_cache["names"] = names
            _crm_client_cache["fetched_at"] = time.time()
            print(f"[CRM sync] Got {len(names)} active clients: {names}")
            return names
    except Exception as e:
        print(f"[CRM sync] Failed to fetch client names: {e}")
    return _crm_client_cache["names"] or []


def is_crm_client(smartlead_name, crm_names):
    """Check if a SmartLead client name matches any CRM client via fuzzy matching."""
    if not crm_names:
        return True
    sl_norm = _normalize_client_name(smartlead_name)
    for crm_name in crm_names:
        crm_norm = _normalize_client_name(crm_name)
        if sl_norm == crm_norm or sl_norm.startswith(crm_norm) or crm_norm.startswith(sl_norm):
            return True
    return False


# ---------------------------------------------------------------------------
# Compute functions (called by cache sync loop)
# ---------------------------------------------------------------------------

def _compute_overview():
    """Compute the full overview payload from live SmartLead data."""
    import gc
    import dashboard as _dash
    gc.collect()
    print("[overview] Starting computation...")
    # Sequential to avoid burning SmartLead rate limit (200 req/min)
    clients = _dash.get_clients()
    print(f"[overview] Got {len(clients)} clients")
    all_accounts = _dash.get_all_accounts()
    print(f"[overview] Got {len(all_accounts)} accounts")
    print("[overview] Fetching warmup dates...")
    warmup_dates = get_warmup_start_dates()
    print(f"[overview] Got {len(warmup_dates)} warmup dates")
    print("[overview] Fetching health metrics...", flush=True)
    health = get_health_metrics()
    print(f"[overview] Got {len(health)} health records", flush=True)
    print("[overview] Fetching campaign counts...")
    campaign_counts = _dash.get_global_campaign_counts()
    print(f"[overview] Got {len(campaign_counts)} campaign counts")

    # Enrich accounts with accurate campaign counts
    for a in all_accounts:
        email = a.get("from_email", "")
        a["campaign_count"] = campaign_counts.get(email, 0)

    # Classify accounts by parsing their group tag
    client_accounts = []
    acq_accounts = []
    generic_accounts = []
    untagged_accounts = []
    for a in all_accounts:
        group_tag = get_group_tag_from_account(a)
        a["_group_tag"] = group_tag  # cache for later use
        if not group_tag:
            untagged_accounts.append(a)
        else:
            parsed = parse_group_tag(group_tag)
            a["_parsed_tag"] = parsed
            if parsed["role"] == "acquisition":
                acq_accounts.append(a)
            elif parsed["role"] == "generic":
                generic_accounts.append(a)
            else:
                client_accounts.append(a)

    total = len(all_accounts)
    client_total = len(client_accounts)
    client_in_campaign = int(sum(1 for a in client_accounts if (a.get("campaign_count") or 0) > 0))
    acq_total = len(acq_accounts)
    acq_in_campaign = int(sum(1 for a in acq_accounts if (a.get("campaign_count") or 0) > 0))
    in_campaign = client_in_campaign + acq_in_campaign
    smtp_fail = sum(1 for a in all_accounts if not a.get("is_smtp_success"))
    imap_fail = sum(1 for a in all_accounts if not a.get("is_imap_success"))
    unassigned = len(untagged_accounts)
    blocked = [
        {
            "email": a["from_email"],
            "reason": (a.get("warmup_details") or {}).get("blocked_reason", "Unknown"),
        }
        for a in all_accounts
        if (a.get("warmup_details") or {}).get("status") not in ("ACTIVE", None)
        and (a.get("warmup_details") or {}).get("blocked_reason")
    ]

    crm_names = get_crm_client_names()

    # Group client accounts by normalized client name (derived from tag)
    client_groups = {}
    _norm_to_display = {}
    for a in client_accounts:
        parsed = a.get("_parsed_tag", {})
        cl_name = parsed.get("client_name", "")
        if cl_name:
            norm = _normalize_client_name(cl_name)
            if norm not in _norm_to_display or len(cl_name) > len(_norm_to_display[norm]):
                _norm_to_display[norm] = cl_name
            client_groups.setdefault(norm, []).append(a)

    client_summaries = []
    for norm_name, cl_accounts in client_groups.items():
        cl_name = _norm_to_display.get(norm_name, norm_name)
        if not is_crm_client(cl_name, crm_names):
            continue
        ws_date = warmup_dates.get(norm_name, "")
        ready_date = ""
        days_left = None
        if ws_date:
            try:
                ws = datetime.strptime(ws_date, "%Y-%m-%d")
                ready = ws + timedelta(days=14)
                ready_date = ready.strftime("%Y-%m-%d")
                days_left = (ready - datetime.now()).days
            except Exception:
                pass

        rotation_date = ""
        rotation_days = None
        if ws_date:
            try:
                ws = datetime.strptime(ws_date, "%Y-%m-%d")
                rot = ws + timedelta(weeks=6)
                rotation_date = rot.strftime("%Y-%m-%d")
                rotation_days = (rot - datetime.now()).days
            except Exception:
                pass

        # Per-account warmup classification
        # An account is "production-ready" if it has completed its 14-day warmup
        # OR is already in a campaign. Only these count toward daily capacity.
        now_dt = datetime.now()
        cl_production = 0
        cl_still_warming = 0
        cl_idle = 0
        for a in cl_accounts:
            wd = a.get("warmup_details") or {}
            warmup_created = wd.get("warmup_created_at", "")
            acct_in_campaign = a.get("campaign_count", 0) > 0

            # Determine if this individual account has completed warmup
            account_warmup_done = False
            if acct_in_campaign:
                account_warmup_done = True
            elif warmup_created:
                try:
                    created = datetime.strptime(warmup_created[:10], "%Y-%m-%d")
                    account_warmup_done = (now_dt - created).days >= 14
                except (ValueError, TypeError):
                    account_warmup_done = False

            if account_warmup_done:
                cl_production += 1
                if not acct_in_campaign:
                    cl_idle += 1
            else:
                cl_still_warming += 1

        cl_campaigns = sum(1 for a in cl_accounts if a.get("campaign_count", 0) > 0)
        cl_smtp_fail = sum(1 for a in cl_accounts if not a.get("is_smtp_success"))
        cl_blocked = sum(
            1 for a in cl_accounts
            if (a.get("warmup_details") or {}).get("status") not in ("ACTIVE", None)
        )

        # Group accounts into batches by warmup start date (within 3 days = same batch)
        _batch_buckets = {}
        for a in cl_accounts:
            wd = a.get("warmup_details") or {}
            wc = wd.get("warmup_created_at", "")
            if not wc:
                continue
            try:
                d = datetime.strptime(wc[:10], "%Y-%m-%d")
                bucket = (d - datetime(2020, 1, 1)).days // 3
                if bucket not in _batch_buckets:
                    _batch_buckets[bucket] = {"date": d, "total": 0, "ready": 0, "warming": 0}
                _batch_buckets[bucket]["total"] += 1
                if (now_dt - d).days >= 14 or a.get("campaign_count", 0) > 0:
                    _batch_buckets[bucket]["ready"] += 1
                else:
                    _batch_buckets[bucket]["warming"] += 1
            except (ValueError, TypeError):
                pass

        batches = []
        for bucket in sorted(_batch_buckets.keys()):
            b = _batch_buckets[bucket]
            days_since = (now_dt - b["date"]).days
            batches.append({
                "warmup_start": b["date"].strftime("%Y-%m-%d"),
                "total": b["total"],
                "ready": b["ready"],
                "warming": b["warming"],
                "days_done": min(14, days_since),
                "status": "ready" if days_since >= 14 else "warming",
            })

        # Aggregate health metrics for this client
        cl_sent = 0
        cl_bounced = 0
        cl_replied = 0
        cl_health_count = 0
        cl_bounce_rates = []
        cl_reply_rates = []
        for a in cl_accounts:
            email = a.get("from_email", "")
            h = health.get(email)
            if h:
                cl_health_count += 1
                cl_sent += h.get("sent", 0)
                cl_bounced += h.get("bounced", 0)
                cl_replied += h.get("replied", 0)
                br_val = parse_rate(h.get("bounce_rate"))
                if br_val is not None:
                    cl_bounce_rates.append(br_val)
                rr_val = parse_rate(h.get("reply_rate"))
                if rr_val is not None:
                    cl_reply_rates.append(rr_val)

        avg_bounce = round(sum(cl_bounce_rates) / len(cl_bounce_rates), 1) if cl_bounce_rates else None
        avg_reply = round(sum(cl_reply_rates) / len(cl_reply_rates), 1) if cl_reply_rates else None

        # Health scores and domain flagging
        cl_in_warmup = days_left is not None and days_left > 0
        cl_scores = []
        flagged_domains = set()
        for a in cl_accounts:
            hs = calculate_health_score(a, health, in_warmup_period=cl_in_warmup)
            cl_scores.append(hs["score"])
            if hs["flags"]:
                domain = a.get("from_email", "").split("@")[-1]
                flagged_domains.add(domain)

        all_cl_domains = set(
            a.get("from_email", "").split("@")[-1] for a in cl_accounts
        )
        total_domains = len(all_cl_domains)
        flagged_pct = (len(flagged_domains) / total_domains * 100) if total_domains > 0 else 0
        avg_health = round(sum(cl_scores) / len(cl_scores)) if cl_scores else 0

        # Warmup progress — date-based (14-day warmup period)
        if days_left is not None and days_left > 0:
            warmup_days_done = 14 - days_left
            warmup_progress = f"Day {warmup_days_done}/14"
        elif ws_date:
            warmup_days_done = 14
            warmup_progress = "Complete"
        else:
            warmup_days_done = None
            warmup_progress = "—"

        # Split into A and B groups by tag
        a_group = [a for a in cl_accounts if a.get("_parsed_tag", {}).get("group_letter") == "A"]
        b_group = [a for a in cl_accounts if a.get("_parsed_tag", {}).get("group_letter") == "B"]

        client_summaries.append({
            "id": cl_accounts[0].get("client_id", 0) if cl_accounts else 0,
            "name": cl_name,
            "accounts": len(cl_accounts),
            "production_ready": cl_production,
            "warming": cl_still_warming,
            "in_campaign": cl_campaigns,
            "smtp_failures": cl_smtp_fail,
            "blocked": cl_blocked,
            "warmup_start": ws_date,
            "ready_date": ready_date,
            "days_until_ready": days_left,
            "rotation_date": rotation_date,
            "days_until_rotation": rotation_days,
            "health_accounts": cl_health_count,
            "total_sent": cl_sent,
            "total_bounced": cl_bounced,
            "total_replied": cl_replied,
            "avg_bounce_rate": avg_bounce,
            "avg_reply_rate": avg_reply,
            "health_score": avg_health,
            "total_domains": total_domains,
            "flagged_domains": len(flagged_domains),
            "flagged_pct": round(flagged_pct, 1),
            "needs_attention": flagged_pct >= 15,
            "warmup_progress": warmup_progress,
            "warmup_days_done": warmup_days_done,
            "idle_inboxes": cl_idle,
            "batches": batches,
            "group_a_count": len(a_group),
            "group_b_count": len(b_group),
            "group_a_tag": f"{cl_name} A" if a_group else None,
            "group_b_tag": f"{cl_name} B" if b_group else None,
        })

    client_summaries.sort(
        key=lambda c: (
            0 if c["needs_attention"] else 1,
            0 if c["blocked"] > 0 or c["smtp_failures"] > 0 else 1,
            c["name"].lower(),
        )
    )

    attention_count = sum(1 for c in client_summaries if c["needs_attention"])

    # Global "warming up" = sum of accounts across clients still in 14-day warmup period
    total_warming = sum(c["warming"] for c in client_summaries)

    # Global idle inboxes: warmed but not in any campaign
    total_idle = sum(c["idle_inboxes"] for c in client_summaries)
    idle_clients = sum(1 for c in client_summaries if c["idle_inboxes"] > 0)

    # Load paused clients list
    try:
        paused_state = store.get_state("paused_clients") or {"clients": []}
        paused_clients = paused_state.get("clients", [])
    except Exception:
        paused_clients = []

    # Load archived clients list
    try:
        archived_state = store.get_state("archived_clients") or {"clients": []}
        archived_clients = archived_state.get("clients", [])
    except Exception:
        archived_clients = []

    # Load target volumes per client
    try:
        target_volumes = store.get_state("target_volumes") or {}
    except Exception:
        target_volumes = {}

    # Add capacity info to each client summary
    # Only production-ready accounts (warmup complete or in campaign) count toward capacity
    for cs in client_summaries:
        production = cs["production_ready"]
        # Subtract SMTP failures and blocked from production accounts only
        prod_smtp_fail = min(cs["smtp_failures"], production)
        prod_blocked = min(cs["blocked"], production)
        healthy = max(0, production - prod_smtp_fail - prod_blocked)
        capacity = healthy * 15
        target = target_volumes.get(cs["name"], 0)
        cs["healthy_inboxes"] = healthy
        cs["daily_capacity"] = capacity
        cs["warming_capacity"] = cs["warming"] * 15  # future capacity once warmup completes
        cs["target_volume"] = target
        if target > 0:
            shortfall = target - capacity
            cs["inboxes_needed"] = max(0, -(-shortfall // 15))  # ceiling division
            cs["capacity_status"] = "on_track" if capacity >= target else "need_more"
        else:
            cs["inboxes_needed"] = 0
            cs["capacity_status"] = "no_target"

    # Fetch undismissed reallocation reminders
    realloc_reminders = {}
    for cl_name in client_groups:
        reminder = store.get_state(f"realloc_reminder_{cl_name}")
        if reminder and not reminder.get("dismissed"):
            realloc_reminders[cl_name] = reminder

    return {
        "total_accounts": total,
        "client_total": client_total,
        "client_in_campaign": client_in_campaign,
        "acq_total": acq_total,
        "acq_in_campaign": acq_in_campaign,
        "warming": total_warming,
        "in_campaign": in_campaign,
        "unassigned": unassigned,
        "smtp_failures": smtp_fail,
        "imap_failures": imap_fail,
        "blocked_accounts": blocked[:20],
        "clients": client_summaries,
        "attention_count": attention_count,
        "paused_clients": paused_clients,
        "archived_clients": archived_clients,
        "idle_inboxes": total_idle,
        "idle_clients": idle_clients,
        "realloc_reminders": realloc_reminders,
        "generated_at": datetime.now().isoformat(),
    }


def _compute_client_accounts(client_id):
    """Compute client accounts payload from live SmartLead data."""
    import dashboard as _dash
    cid = int(client_id)
    with ThreadPoolExecutor(max_workers=5) as ex:
        f_accounts = ex.submit(_dash.get_accounts_by_client, cid)
        f_health = ex.submit(get_health_metrics)
        f_campaigns = ex.submit(_dash.get_global_campaign_counts)
        f_clients = ex.submit(_dash.get_clients)
        f_warmup = ex.submit(get_warmup_start_dates)
    accounts = f_accounts.result()
    health = f_health.result()
    campaign_counts = f_campaigns.result()
    clients = f_clients.result()
    client_name = ""
    for c in clients:
        if c["id"] == cid:
            client_name = c["name"]
            break
    warmup_dates = f_warmup.result()
    ws_date = warmup_dates.get(client_name.lower(), "")
    in_warmup = False
    if ws_date:
        try:
            ready = datetime.strptime(ws_date, "%Y-%m-%d") + timedelta(days=14)
            in_warmup = ready > datetime.now()
        except Exception:
            pass
    warmup_days_elapsed = None
    if ws_date:
        try:
            ws = datetime.strptime(ws_date, "%Y-%m-%d")
            warmup_days_elapsed = (datetime.now() - ws).days
        except Exception:
            pass
    result = []
    for a in accounts:
        wd = a.get("warmup_details") or {}
        email = a.get("from_email", "")
        h = health.get(email, {})
        hs = calculate_health_score(a, health, in_warmup_period=in_warmup)
        result.append({
            "id": a["id"],
            "email": email,
            "domain": email.split("@")[-1],
            "warmup_status": wd.get("status", "UNKNOWN"),
            "warmup_sent": wd.get("total_sent_count", 0),
            "warmup_spam": wd.get("total_spam_count", 0),
            "warmup_reputation": wd.get("warmup_reputation", "?"),
            "blocked_reason": wd.get("blocked_reason"),
            "campaign_count": campaign_counts.get(email, 0),
            "daily_sent": a.get("daily_sent_count", 0),
            "smtp_ok": a.get("is_smtp_success", False),
            "imap_ok": a.get("is_imap_success", False),
            "bounce_rate": h.get("bounce_rate"),
            "reply_rate": h.get("reply_rate"),
            "health_sent": h.get("sent", 0),
            "health_bounced": h.get("bounced", 0),
            "health_replied": h.get("replied", 0),
            "health_score": hs["score"],
            "health_flags": hs["flags"],
            "warmup_days": warmup_days_elapsed,
        })
    by_domain = group_accounts_by_domain(result)
    flagged_domains = [d for d, accs in by_domain.items() if any(a["health_flags"] for a in accs)]
    flagged_inbox_count = sum(len(by_domain[d]) for d in flagged_domains)

    bounce_rates = [parse_rate(a["bounce_rate"]) for a in result if parse_rate(a["bounce_rate"]) is not None]
    reply_rates = [parse_rate(a["reply_rate"]) for a in result if parse_rate(a["reply_rate"]) is not None]
    total_sent = sum(a.get("health_sent", 0) or 0 for a in result)
    total_bounced = sum(a.get("health_bounced", 0) or 0 for a in result)
    total_replied = sum(a.get("health_replied", 0) or 0 for a in result)
    smtp_ok = sum(1 for a in result if a.get("smtp_ok"))
    active_warmup = sum(1 for a in result if a.get("warmup_status") == "ACTIVE")
    in_campaign = sum(1 for a in result if (a.get("campaign_count") or 0) > 0)

    return {
        "client_id": int(client_id),
        "client_name": client_name,
        "accounts": result,
        "flagged_domains": flagged_domains,
        "flagged_inbox_count": flagged_inbox_count,
        "replacement_domains_needed": len(flagged_domains),
        "replacement_inboxes": len(flagged_domains) * 3,
        "avg_bounce_rate": round(sum(bounce_rates) / len(bounce_rates), 1) if bounce_rates else None,
        "avg_reply_rate": round(sum(reply_rates) / len(reply_rates), 1) if reply_rates else None,
        "total_sent": total_sent,
        "total_bounced": total_bounced,
        "total_replied": total_replied,
        "smtp_ok_count": smtp_ok,
        "active_warmup_count": active_warmup,
        "in_campaign_count": in_campaign,
        "daily_capacity": sum(1 for a in result if a.get("smtp_ok") and a.get("warmup_status") == "ACTIVE") * 15,
    }


def _check_inbox_group_drift(overview: dict):
    """Compare Supabase inbox_groups against live SmartLead state from overview.

    Runs after each sync cycle. Uses already-fetched data — no extra API calls.
    Populates drift_flags on mismatched groups and logs events to history.
    """
    import dashboard as _dash
    try:
        groups = store.get_all_inbox_groups()
    except Exception as e:
        print(f"[drift] Could not load inbox_groups: {e}")
        return

    if not groups:
        return

    all_accounts = _dash._accounts_cache.get("data") or []
    if not all_accounts:
        return

    live_by_client = {}
    for a in all_accounts:
        cid = a.get("client_id")
        if cid:
            live_by_client.setdefault(cid, []).append(a["id"])

    drift_count = 0
    for g in groups:
        if g["status"] == "retired":
            continue

        sl_cid = g["smartlead_client_id"]
        expected_ids = set(g.get("account_ids") or [])
        live_ids = set(live_by_client.get(sl_cid, []))

        flags = []
        missing = expected_ids - live_ids
        extra = live_ids - expected_ids

        if missing:
            flags.append(f"{len(missing)} accounts missing from SmartLead (expected but not found)")
        if extra:
            flags.append(f"{len(extra)} unexpected accounts in SmartLead (not in Supabase)")
        if len(expected_ids) > 0 and len(live_ids) == 0:
            flags.append("SmartLead client has 0 accounts — group may have been emptied")
        if len(expected_ids) == 0 and len(live_ids) > 0:
            flags.append(f"Supabase shows 0 accounts but SmartLead has {len(live_ids)}")

        old_flags = g.get("drift_flags") or []
        if flags != old_flags:
            store.update_inbox_group(g["id"], drift_flags=flags)
            if flags and not old_flags:
                store.log_group_event(g["id"], "drift_detected", {
                    "flags": flags,
                    "expected_count": len(expected_ids),
                    "live_count": len(live_ids),
                })
                drift_count += 1
            elif not flags and old_flags:
                store.log_group_event(g["id"], "drift_resolved", {
                    "previous_flags": old_flags,
                })

    if drift_count:
        print(f"[drift] Detected drift in {drift_count} group(s)")


# ---------------------------------------------------------------------------
# API endpoint handlers (cache-first)
# ---------------------------------------------------------------------------

def api_overview():
    """Return overview from Supabase cache only. Cache is populated by sync.py."""
    try:
        cached, synced_at = store.cache_get("overview_v2")
        if cached and (cached.get("clients") or cached.get("acquisition_groups")):
            cached["_cached"] = True
            cached["_synced_at"] = synced_at
            return cached
    except Exception as e:
        print(f"[api_overview] Cache read failed: {e}")
    return {
        "loading": True,
        "message": "Cache empty — run sync.py locally",
        "clients": [],
        "total_accounts": 0,
        "in_campaign": 0,
        "smtp_failures": 0,
        "imap_failures": 0,
        "unassigned": 0,
        "blocked": [],
        "acquisition_groups": [],
        "generic_groups": [],
    }


def api_client_accounts(client_id):
    """Return client accounts from Supabase cache, falling back to live computation."""
    try:
        cached, synced_at = store.cache_get(f"client_accounts_{client_id}")
        if cached:
            cached["_cached"] = True
            cached["_synced_at"] = synced_at
            return cached
    except Exception:
        pass
    try:
        return _compute_client_accounts(client_id)
    except Exception as e:
        print(f"[api_client_accounts] Live computation failed for {client_id}: {e}")
        return {
            "error": "Data is still loading — please refresh in ~30 seconds.",
            "client_id": int(client_id),
            "client_name": "",
            "accounts": [],
            "flagged_domains": [],
            "flagged_inbox_count": 0,
            "replacement_domains_needed": 0,
            "replacement_inboxes": 0,
        }


def api_unassigned():
    import dashboard as _dash
    all_accounts = _dash.get_all_accounts()
    unassigned = [a for a in all_accounts if not a.get("client_id")]
    result = []
    for a in unassigned:
        wd = a.get("warmup_details") or {}
        result.append({
            "id": a["id"],
            "email": a.get("from_email", ""),
            "domain": a.get("from_email", "").split("@")[-1],
            "warmup_status": wd.get("status", "UNKNOWN"),
            "warmup_reputation": wd.get("warmup_reputation", "?"),
            "campaign_count": a.get("campaign_count", 0),
            "smtp_ok": a.get("is_smtp_success", False),
        })
    return {"accounts": result, "count": len(result)}


def api_debug_supabase():
    """Debug Supabase connection — shows key diagnostics and test result."""
    key = store.SUPABASE_KEY
    url = store.SUPABASE_URL
    info = {
        "url": url,
        "key_length": len(key),
        "key_first10": key[:10] if key else "",
        "key_last10": key[-10:] if key else "",
        "key_has_newline": "\n" in key,
        "key_has_space": " " in key,
    }
    try:
        payload = key.split(".")[1]
        payload += "=" * (4 - len(payload) % 4)
        decoded = json.loads(base64.b64decode(payload))
        info["jwt_role"] = decoded.get("role", "unknown")
        info["jwt_ref"] = decoded.get("ref", "unknown")
    except Exception as e:
        info["jwt_decode_error"] = str(e)
    try:
        result = store.get_state("paused_clients")
        info["test_query"] = "SUCCESS"
        info["test_result"] = result
    except Exception as e:
        info["test_query"] = "FAILED"
        info["test_error"] = str(e)
    return info


def api_untagged_count():
    """Count accounts with no client assignment (proxy for untagged)."""
    import dashboard as _dash
    all_accounts = _dash.get_all_accounts()
    no_client = [a for a in all_accounts if not a.get("client_id")]
    return {
        "untagged_count": len(no_client),
        "accounts": [{"id": a["id"], "email": a.get("from_email", "")} for a in no_client[:20]],
    }
