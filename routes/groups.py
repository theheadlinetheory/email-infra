"""Generic group, rotation, and global campaign route handlers for the THT dashboard.

Extracted from dashboard.py. Depends on:
- dashboard (lazy import): get_all_accounts, group_accounts_by_tag
- clients.smartlead: sl_rest_limiter (_sl_rate), SMARTLEAD_API, SMARTLEAD_KEY
- db (as store): get_state, list_setup_pipelines, get_all_inbox_groups,
  get_inbox_group_by_tag, update_inbox_group, log_group_event,
  get_all_rotations, get_rotation, update_rotation_swap
- health: parse_rate, calculate_health_score
- tag_utils: parse_group_tag, build_client_group_tag
- pipeline: load_all_pipelines
"""

import json
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

import db as store
from clients.smartlead import (
    sl_rest_limiter as _sl_rate,
    SMARTLEAD_API,
    SMARTLEAD_KEY,
)
from health import parse_rate, calculate_health_score, get_health_metrics
from tag_utils import parse_group_tag, build_client_group_tag, group_accounts_by_tag
from pipeline import load_all_pipelines

SCRIPT_DIR = Path(__file__).parent.parent


# ---------------------------------------------------------------------------
# Global campaign counts/details cache
# ---------------------------------------------------------------------------

_global_campaign_counts = {"data": {}, "time": 0}
_global_campaign_details = {"data": {}, "time": 0}


def get_global_campaign_counts():
    """Build a global email → campaign count mapping from ALL campaigns.

    SmartLead campaigns often have client_id=null, so filtering by client
    doesn't work. Instead, fetch all campaigns, get their email accounts,
    and build the full mapping. Cached for 120 seconds.
    Also builds email → campaign details mapping for conflict detection.
    """
    now = time.time()
    if _global_campaign_counts["data"] and now - _global_campaign_counts["time"] < 300:
        return _global_campaign_counts["data"]
    counts = {}
    details = {}  # email → list of {id, name, status}
    try:
        _sl_rate.wait()
        r = requests.get(
            f"{SMARTLEAD_API}/campaigns?api_key={SMARTLEAD_KEY}",
            timeout=60,
        )
        if r.status_code == 429:
            print("[campaigns] Rate limited fetching campaign list, using cached data")
            return _global_campaign_counts["data"] or counts
        campaigns = r.json() if r.status_code == 200 else []
        active_camps = [c for c in campaigns if c.get("status") in ("ACTIVE", "PAUSED")]

        # Only fetch ACTIVE campaigns (skip PAUSED to save API calls)
        active_only = [c for c in active_camps if c.get("status") == "ACTIVE"]
        print(f"[campaigns] Fetching accounts for {len(active_only)} active campaigns (skipping {len(active_camps) - len(active_only)} paused)...")

        deadline = time.time() + 60  # max 60 seconds for all campaign fetches
        results = []
        for i, camp in enumerate(active_only):
            if time.time() > deadline:
                print(f"[campaigns] Timeout after {i}/{len(active_only)} campaigns (60s limit)")
                break
            camp_info = {
                "id": camp["id"],
                "name": camp.get("name", ""),
                "status": camp.get("status", ""),
            }
            try:
                _sl_rate.wait()
                cr = requests.get(
                    f"{SMARTLEAD_API}/campaigns/{camp['id']}/email-accounts?api_key={SMARTLEAD_KEY}",
                    timeout=8,
                )
                if cr.status_code == 200:
                    camp_accounts = cr.json()
                    if isinstance(camp_accounts, list):
                        results.append([(ca.get("from_email", ""), camp_info) for ca in camp_accounts if ca.get("from_email")])
                        continue
                if cr.status_code == 429:
                    print(f"[campaigns] Rate limited after {i}/{len(active_only)} campaigns")
                    break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError, ValueError):
                pass
            results.append([])
            time.sleep(0.3)
        print(f"[campaigns] Fetched {len(results)}/{len(active_only)} campaigns")

        for pairs in results:
            for email, camp_info in pairs:
                counts[email] = counts.get(email, 0) + 1
                details.setdefault(email, []).append(camp_info)
        _global_campaign_counts["data"] = counts
        _global_campaign_counts["time"] = now
        _global_campaign_details["data"] = details
        _global_campaign_details["time"] = now
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
        print(f"[campaigns] Timeout fetching campaign list: {e}")
    return _global_campaign_counts["data"] or counts


def get_global_campaign_details():
    """Return email → campaign details mapping. Calls get_global_campaign_counts to populate cache."""
    now = time.time()
    if not _global_campaign_details["data"] or now - _global_campaign_details["time"] >= 300:
        get_global_campaign_counts()
    return _global_campaign_details["data"]


# ---------------------------------------------------------------------------
# SR groups helper
# ---------------------------------------------------------------------------

def _load_sr_groups():
    """Load SR group domain mapping from clients/sr_groups.json."""
    sr_path = SCRIPT_DIR / "clients" / "sr_groups.json"
    if sr_path.exists():
        try:
            return json.loads(sr_path.read_text())
        except Exception:
            pass
    return None


# ---------------------------------------------------------------------------
# Group stats helpers
# ---------------------------------------------------------------------------

def _warmup_days(account, now_dt):
    """Return number of days since warmup started for an account."""
    wc = (account.get("warmup_details") or {}).get("warmup_created_at", "")
    if not wc:
        return 999
    try:
        d = datetime.strptime(wc[:10], "%Y-%m-%d")
        return (now_dt - d).days
    except (ValueError, TypeError):
        return 999


def _compute_group_stats(group_name, group_id, accounts, health):
    """Compute health/performance stats for a list of accounts."""
    cl_scores = []
    warming = 0
    in_campaign = 0
    smtp_fail = 0
    blocked = 0
    cl_sent = 0
    cl_bounced = 0
    cl_replied = 0
    cl_bounce_rates = []
    cl_reply_rates = []
    flagged_domains = set()
    all_domains = set()

    for acc in accounts:
        email = acc.get("from_email", "")
        domain = email.split("@")[-1] if "@" in email else ""
        all_domains.add(domain)

        hs = calculate_health_score(acc, health)
        cl_scores.append(hs["score"])
        if hs["flags"]:
            flagged_domains.add(domain)

        h = health.get(email, {})
        sent = h.get("sent", 0) or 0
        bounced = h.get("bounced", 0) or 0
        replied = h.get("replied", 0) or 0
        cl_sent += sent
        cl_bounced += bounced
        cl_replied += replied
        br_val = parse_rate(h.get("bounce_rate"))
        if br_val is not None:
            cl_bounce_rates.append(br_val)
        rr_val = parse_rate(h.get("reply_rate"))
        if rr_val is not None:
            cl_reply_rates.append(rr_val)

        if (acc.get("warmup_details") or {}).get("status") == "ACTIVE":
            warming += 1
        if (acc.get("campaign_count", 0) or 0) > 0:
            in_campaign += 1
        if not acc.get("is_smtp_success"):
            smtp_fail += 1
        warmup_status = (acc.get("warmup_details") or {}).get("status")
        if warmup_status is not None and warmup_status != "ACTIVE":
            blocked += 1

    now_dt = datetime.now()

    # Batch warmup computation — group accounts by warmup start date (3-day buckets)
    _batch_buckets = {}
    for a in accounts:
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

    # Daily capacity — production-ready accounts minus failures
    production = sum(1 for a in accounts
                     if (a.get("campaign_count", 0) or 0) > 0
                     or _warmup_days(a, now_dt) >= 14)
    healthy = max(0, production - min(smtp_fail, production) - min(blocked, production))
    daily_capacity = healthy * 15

    # Projected capacity — all accounts with working SMTP once warmup finishes
    total_healthy = max(0, len(accounts) - smtp_fail - blocked)
    projected_capacity = total_healthy * 15

    avg_health = round(sum(cl_scores) / len(cl_scores)) if cl_scores else 100
    avg_bounce = round(sum(cl_bounce_rates) / len(cl_bounce_rates), 2) if cl_bounce_rates else 0
    avg_reply = round(sum(cl_reply_rates) / len(cl_reply_rates), 2) if cl_reply_rates else 0
    total_domains = len(all_domains)

    # Warmup completion date — latest batch's estimated finish (warmup_start + 14 days)
    warmup_done_date = None
    still_warming = any(b["status"] == "warming" for b in batches)
    if still_warming:
        latest_warming = max(
            (b for b in batches if b["status"] == "warming"),
            key=lambda b: b["warmup_start"],
        )
        try:
            ws = datetime.strptime(latest_warming["warmup_start"], "%Y-%m-%d")
            warmup_done_date = (ws + timedelta(days=14)).strftime("%m/%d")
        except (ValueError, TypeError):
            pass

    return {
        "id": group_id,
        "name": group_name,
        "accounts": len(accounts),
        "warming": warming,
        "in_campaign": in_campaign,
        "smtp_failures": smtp_fail,
        "total_sent": cl_sent,
        "total_bounced": cl_bounced,
        "total_replied": cl_replied,
        "avg_bounce_rate": avg_bounce,
        "avg_reply_rate": avg_reply,
        "health_score": avg_health,
        "total_domains": total_domains,
        "flagged_domains": len(flagged_domains),
        "flagged_pct": round(len(flagged_domains) / total_domains * 100) if total_domains else 0,
        "needs_attention": len(flagged_domains) / total_domains >= 0.15 if total_domains else False,
        "blocked": blocked,
        "daily_capacity": daily_capacity,
        "projected_capacity": projected_capacity,
        "still_warming": still_warming,
        "warmup_done_date": warmup_done_date,
        "batches": batches,
    }


def _enrich_groups_with_campaigns(groups, group_emails):
    """Add campaign assignment data to each group for conflict detection.

    Args:
        groups: list of group stat dicts (mutated in place)
        group_emails: dict mapping group name → list of email addresses
    """
    campaign_details = get_global_campaign_details()
    conflicts = []

    for g in groups:
        emails = group_emails.get(g["name"], [])
        # Collect only acquisition campaigns (skip client fulfillment campaigns)
        seen = {}  # campaign_id → campaign info
        for email in emails:
            for camp in campaign_details.get(email, []):
                # Client campaigns (e.g. "Borja... - DM Matches - client") are legitimate
                # generic group assignments, not acquisition conflicts
                if "acquisition" in camp.get("name", "").lower():
                    seen[camp["id"]] = camp

        active = [c for c in seen.values() if c["status"] == "ACTIVE"]
        paused = [c for c in seen.values() if c["status"] == "PAUSED"]

        g["active_campaigns"] = [{"id": c["id"], "name": c["name"]} for c in active]
        g["paused_campaigns"] = [{"id": c["id"], "name": c["name"]} for c in paused]
        g["campaign_conflict"] = len(active) > 1

        if g["campaign_conflict"]:
            conflicts.append({
                "group": g["name"],
                "campaigns": [c["name"] for c in active],
            })

    return conflicts


# ---------------------------------------------------------------------------
# Generic groups API
# ---------------------------------------------------------------------------

def api_generic_groups():
    """Generic group status with warmup progress for the dashboard."""
    import dashboard as _dash
    all_accounts = _dash.get_all_accounts()
    health = get_health_metrics()

    # Group accounts by tag, filter for generic
    tag_groups = group_accounts_by_tag(all_accounts)
    generic_tags = {}
    for tag_name, accs in tag_groups.items():
        if tag_name == "__untagged__":
            continue
        parsed = parse_group_tag(tag_name)
        if parsed["role"] == "generic":
            generic_tags[tag_name] = accs

    # Try to load pipeline data for pipeline IDs
    try:
        all_pipelines = load_all_pipelines()
    except Exception:
        all_pipelines = []

    groups = []
    total_accounts = 0
    total_capacity = 0
    for cl_name in sorted(generic_tags.keys()):
        cl_accounts = generic_tags[cl_name]
        if not cl_accounts:
            continue

        total_accounts += len(cl_accounts)
        domains = set()
        smtp_fail = 0
        daily_cap = 0
        warmup_dates = []
        health_scores = []

        bounce_rates = []
        reply_rates = []
        for acc in cl_accounts:
            email = acc.get("from_email", "")
            domain = email.split("@")[-1] if "@" in email else ""
            if domain:
                domains.add(domain)
            daily_cap += acc.get("message_per_day", 0) or 0
            if not acc.get("is_smtp_success"):
                smtp_fail += 1
            # Warmup start date
            wd = (acc.get("warmup_details") or {}).get("warmup_created_at", "")
            if wd:
                warmup_dates.append(wd[:10])
            # Health score
            hs = calculate_health_score(acc, health)
            health_scores.append(hs["score"])
            # Bounce/reply rates
            h = health.get(email)
            if h:
                br = parse_rate(h.get("bounce_rate"))
                if br is not None:
                    bounce_rates.append(br)
                rr = parse_rate(h.get("reply_rate"))
                if rr is not None:
                    reply_rates.append(rr)

        total_capacity += daily_cap
        avg_health = round(sum(health_scores) / len(health_scores)) if health_scores else 100
        avg_bounce = round(sum(bounce_rates) / len(bounce_rates), 1) if bounce_rates else None
        avg_reply = round(sum(reply_rates) / len(reply_rates), 1) if reply_rates else None

        # Calculate warmup progress
        earliest_warmup = min(warmup_dates) if warmup_dates else None
        days_warming = 0
        days_left = 0
        ready_date_str = ""
        warmup_start_str = ""
        status = "warming"

        if earliest_warmup:
            try:
                ws = datetime.strptime(earliest_warmup, "%Y-%m-%d")
                warmup_start_str = ws.strftime("%-m/%-d")
                days_warming = (datetime.now() - ws).days
                ready = ws + timedelta(days=14)
                ready_date_str = ready.strftime("%-m/%-d")
                days_left = max(0, (ready - datetime.now()).days)
                if days_left <= 0:
                    status = "ready"
            except Exception:
                pass

        # Find matching pipeline ID
        pipeline_id = ""
        cl_name_lower = cl_name.lower().strip()
        for p in all_pipelines:
            if p.get("client_name", "").lower().strip() == cl_name_lower:
                pipeline_id = p.get("id", "")
                break

        groups.append({
            "name": cl_name,
            "client_id": cl_accounts[0].get("client_id", 0) if cl_accounts else 0,
            "pipeline_id": pipeline_id,
            "accounts": len(cl_accounts),
            "domains": len(domains),
            "daily_capacity": daily_cap,
            "smtp_failures": smtp_fail,
            "health_score": avg_health,
            "avg_bounce_rate": avg_bounce,
            "avg_reply_rate": avg_reply,
            "warmup_start": warmup_start_str,
            "ready_date": ready_date_str,
            "days_warming": days_warming,
            "days_left": days_left,
            "status": status,
        })

    return {
        "groups": groups,
        "total_accounts": total_accounts,
        "total_daily_capacity": total_capacity,
        "generated_at": datetime.now().isoformat(),
    }


# ---------------------------------------------------------------------------
# A/B Rotation
# ---------------------------------------------------------------------------

def swap_client_group(client_name):
    """Swap a client's active group in all their campaigns.

    Uses group tags to find A/B groups. Updates Supabase first, then SmartLead.
    Returns dict with results including reallocation reminder.
    """
    tag_a = build_client_group_tag(client_name, "A")
    tag_b = build_client_group_tag(client_name, "B")

    group_a = store.get_inbox_group_by_tag(tag_a)
    group_b = store.get_inbox_group_by_tag(tag_b)

    if not group_a and not group_b:
        return {"error": f"No A/B groups found for '{client_name}'"}

    # Determine which is active by checking status
    if group_a and group_a.get("status") == "active":
        outgoing, incoming = group_a, group_b
        new_active = "B"
    elif group_b and group_b.get("status") == "active":
        outgoing, incoming = group_b, group_a
        new_active = "A"
    else:
        # Fallback to rotation table
        rotation = store.get_rotation(client_name)
        if rotation and rotation["active_group"] == "A":
            outgoing, incoming = group_a, group_b
            new_active = "B"
        else:
            outgoing, incoming = group_b, group_a
            new_active = "A"

    if not incoming:
        return {"error": f"Group {new_active} not found for '{client_name}' — cannot swap"}

    outgoing_ids = set(outgoing.get("account_ids") or [])
    incoming_ids = incoming.get("account_ids") or []

    if not incoming_ids:
        return {"error": f"Group {new_active} has no accounts — cannot swap"}

    # Update Supabase FIRST (intent)
    today = datetime.now().strftime("%Y-%m-%d")
    store.update_inbox_group(outgoing["id"], status="resting", campaign_ids=[])
    store.update_inbox_group(incoming["id"], status="active")

    # Find campaigns containing outgoing accounts
    _sl_rate.wait()
    r = requests.get(f"{SMARTLEAD_API}/campaigns?api_key={SMARTLEAD_KEY}", timeout=30)
    all_campaigns = r.json() if r.status_code == 200 and isinstance(r.json(), list) else []
    active_campaigns = [c for c in all_campaigns if c.get("status") in ("ACTIVE", "PAUSED")]

    campaigns_updated = []
    for camp in active_campaigns:
        _sl_rate.wait()
        cr = requests.get(
            f"{SMARTLEAD_API}/campaigns/{camp['id']}/email-accounts?api_key={SMARTLEAD_KEY}",
            timeout=30,
        )
        if cr.status_code != 200:
            continue
        camp_accounts = cr.json() if isinstance(cr.json(), list) else []
        camp_account_ids = {ca["id"] for ca in camp_accounts}
        if camp_account_ids & outgoing_ids:
            campaigns_updated.append({"id": camp["id"], "name": camp.get("name", "")})
        time.sleep(0.2)

    if not campaigns_updated:
        return {"error": f"No campaigns found with outgoing accounts for {client_name}"}

    # Add incoming, remove outgoing
    for camp in campaigns_updated:
        _sl_rate.wait()
        requests.post(
            f"{SMARTLEAD_API}/campaigns/{camp['id']}/email-accounts?api_key={SMARTLEAD_KEY}",
            json={"email_account_ids": incoming_ids},
            timeout=30,
        )
        time.sleep(0.3)

    for camp in campaigns_updated:
        _sl_rate.wait()
        requests.delete(
            f"{SMARTLEAD_API}/campaigns/{camp['id']}/email-accounts?api_key={SMARTLEAD_KEY}",
            json={"email_account_ids": list(outgoing_ids)},
            timeout=30,
        )
        time.sleep(0.3)

    # Update Supabase with campaign IDs for incoming group
    campaign_ids = [c["id"] for c in campaigns_updated]
    store.update_inbox_group(incoming["id"], campaign_ids=campaign_ids)

    # Update rotation record
    store.update_rotation_swap(client_name, new_active, today)

    # Log event
    if outgoing.get("id"):
        store.log_group_event(outgoing["id"], "swapped_out", {"new_active": new_active})
    if incoming.get("id"):
        store.log_group_event(incoming["id"], "swapped_in", {"campaigns": campaign_ids})

    return {
        "ok": True,
        "client_name": client_name,
        "previous_group": "A" if new_active == "B" else "B",
        "new_group": new_active,
        "campaigns_updated": len(campaigns_updated),
        "campaign_names": [c["name"] for c in campaigns_updated],
        "accounts_added": len(incoming_ids),
        "accounts_removed": len(outgoing_ids),
        "reallocation_required": True,
    }


def api_rotation_status():
    """GET /api/rotation/status — return all rotation records with B group labels."""
    rotations = store.get_all_rotations()

    # B group labels from tags
    b_labels = {}
    all_groups = store.get_all_inbox_groups()
    for g in all_groups:
        tag = g.get("group_tag", "")
        if tag:
            parsed = parse_group_tag(tag)
            if parsed["role"] == "client" and parsed["group_letter"] == "B":
                b_labels[parsed["client_name"]] = tag

    for r in rotations:
        if isinstance(r.get("group_a_ids"), str):
            r["group_a_ids"] = json.loads(r["group_a_ids"])
        if isinstance(r.get("group_b_ids"), str):
            r["group_b_ids"] = json.loads(r["group_b_ids"])
        r["b_group_label"] = b_labels.get(r["client_name"], "")
    return {"rotations": rotations}


# ---------------------------------------------------------------------------
# Generic name helper
# ---------------------------------------------------------------------------

def next_generic_name() -> str:
    """Return the next available 'Generic X' name."""
    # Check existing SmartLead clients
    try:
        _sl_rate.wait()
        sl_clients = requests.get(
            f"{SMARTLEAD_API}/client", params={"api_key": SMARTLEAD_KEY}, timeout=30
        ).json()
    except Exception:
        sl_clients = []
    used = set()
    for c in sl_clients:
        n = c.get("name", "")
        if n.lower().startswith("generic ") and len(n) > 8:
            used.add(n.split(" ")[-1].upper())

    # Also check active pipelines
    active = store.list_setup_pipelines()
    for p in active:
        n = p.get("name", "")
        if n.lower().startswith("generic ") and len(n) > 8:
            used.add(n.split(" ")[-1].upper())

    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        if letter not in used:
            return f"Generic {letter}"
    return "Generic Z2"
