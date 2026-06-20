"""Client operations route handlers for the THT dashboard.

Extracted from dashboard.py. Depends on:
- dashboard (lazy import): get_clients, get_accounts_by_client, _get_all_campaigns,
  get_all_master_domains, write_range, setup_client_tab
- clients.smartlead: sl_rest_limiter (_sl_rate), SMARTLEAD_API, SMARTLEAD_KEY,
  SMARTLEAD_INTERNAL_API, sl_internal_headers, sl_get_all_tags, sl_find_or_create_tag,
  sl_tag_account
- clients.zapmail: zm_list_domains, zm_list_domain_tags, zm_create_domain_tag,
  zm_assign_domain_tag, zm_set_forwarding
- db (as store): log_inbox_events, load_pipeline, save_pipeline, get_all_inbox_groups,
  get_inbox_group_by_tag, update_inbox_group, log_group_event
- cache: invalidate_cache
- tag_utils: parse_group_tag, get_group_tag_from_account, build_client_group_tag
"""

import json
import re
from datetime import datetime, timedelta

import requests

import db as store
from cache import invalidate_cache
from clients.smartlead import (
    sl_rest_limiter as _sl_rate,
    SMARTLEAD_API,
    SMARTLEAD_KEY,
    SMARTLEAD_INTERNAL_API,
    sl_internal_headers,
    sl_get_all_tags,
    sl_find_or_create_tag,
    sl_tag_account,
)
from clients.zapmail import (
    zm_list_domains,
    zm_list_domain_tags,
    zm_create_domain_tag,
    zm_assign_domain_tag,
    zm_set_forwarding,
)
from sheets import get_all_master_domains, write_range, setup_client_tab
from tag_utils import (
    parse_group_tag,
    get_group_tag_from_account,
    build_client_group_tag,
)


def _dash():
    """Lazy import of dashboard to avoid circular imports."""
    import dashboard
    return dashboard


# ---------------------------------------------------------------------------
# Client trends
# ---------------------------------------------------------------------------

def debug_client_trends(client_id):
    """Debug endpoint: show raw API responses for trends troubleshooting."""
    clients = _dash().get_clients()
    client_name = ""
    for c in clients:
        if c["id"] == int(client_id):
            client_name = c["name"]
            break

    # Raw campaign list via public API
    try:
        _sl_rate.wait()
        camp_resp = requests.get(
            f"{SMARTLEAD_API}/campaigns?api_key={SMARTLEAD_KEY}",
            timeout=30,
        )
        camp_status = camp_resp.status_code
        camp_raw = camp_resp.text[:500]
    except Exception as e:
        camp_status = -1
        camp_raw = str(e)

    # Match campaigns
    client_lower = client_name.lower().strip()
    core_name = re.sub(r'\b(inc\.?|llc\.?|co\.?|ltd\.?|corp\.?|services?)\b', '', client_lower).strip().rstrip('.')
    core_name = re.sub(r'\s+', ' ', core_name).strip()
    first_word = core_name.split()[0] if core_name.split() else ""
    match_candidates = [client_lower, core_name]
    if len(first_word) >= 4 and first_word != core_name:
        match_candidates.append(first_word)

    matched = []
    if camp_status == 200:
        try:
            all_campaigns = json.loads(camp_resp.text)
            if not isinstance(all_campaigns, list):
                all_campaigns = []
            for camp in all_campaigns:
                camp_name = (camp.get("name") or "").lower()
                if "acquisition" not in camp_name and any(c in camp_name for c in match_candidates):
                    matched.append({"id": camp["id"], "name": camp.get("name")})
        except Exception as e:
            matched = [{"error": str(e)}]

    # Raw day-wise stats
    matched_ids = [str(m["id"]) for m in matched if "id" in m]
    start_date = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    end_date = datetime.now().strftime("%Y-%m-%d")
    try:
        _sl_rate.wait()
        stats_resp = requests.get(
            f"{SMARTLEAD_INTERNAL_API}/analytics/day-wise-overall-stats",
            headers=sl_internal_headers(),
            params={
                "campaign_ids": ",".join(matched_ids[:3]),
                "start_date": start_date,
                "end_date": end_date,
                "timezone": "America/New_York",
            },
            timeout=30,
        )
        stats_status = stats_resp.status_code
        stats_raw = stats_resp.text[:1000]
    except Exception as e:
        stats_status = -1
        stats_raw = str(e)

    return {
        "client_id": client_id,
        "client_name": client_name,
        "match_candidates": match_candidates,
        "campaign_list_status": camp_status,
        "campaign_list_raw": camp_raw,
        "matched_campaigns": matched[:10],
        "stats_params": {
            "campaign_ids": ",".join(matched_ids[:3]),
            "start_date": start_date,
            "end_date": end_date,
        },
        "stats_status": stats_status,
        "stats_raw": stats_raw,
    }


def api_client_trends(client_id, days):
    """Get day-wise reply rate trend for a client's infrastructure across all campaigns."""
    # Find client name
    clients = _dash().get_clients()
    client_name = ""
    for c in clients:
        if c["id"] == int(client_id):
            client_name = c["name"]
            break
    if not client_name:
        return {"error": "Client not found", "data": [], "summary": {}}

    # Get all campaigns via public API (cached)
    all_campaigns = _dash()._get_all_campaigns()

    # Fuzzy match: campaign name contains client name (or shortened variants), exclude acquisition
    # Build match candidates: full name, name without suffixes, and progressively shorter prefixes
    client_lower = client_name.lower().strip()
    core_name = re.sub(r'\b(inc\.?|llc\.?|co\.?|ltd\.?|corp\.?|services?)\b', '', client_lower).strip().rstrip('.')
    core_name = re.sub(r'\s+', ' ', core_name).strip()
    # Also try just the first word(s) — e.g. "Timesavers" from "Timesavers Landscaping Inc."
    # Use first word only if it's 4+ chars to avoid overly broad matches
    first_word = core_name.split()[0] if core_name.split() else ""
    match_candidates = [client_lower, core_name]
    if len(first_word) >= 4 and first_word != core_name:
        match_candidates.append(first_word)

    matched_ids = []
    earliest_date = None
    for camp in all_campaigns:
        camp_name = (camp.get("name") or "").lower()
        if "acquisition" in camp_name:
            continue
        # Match if any candidate appears in campaign name
        if any(candidate in camp_name for candidate in match_candidates):
            matched_ids.append(str(camp["id"]))
            created = camp.get("created_at", "")[:10]
            if created and (earliest_date is None or created < earliest_date):
                earliest_date = created

    if not matched_ids:
        return {"client_name": client_name, "days": days, "data": [], "summary": {
            "total_sent": 0, "total_replied": 0, "avg_reply_rate": 0,
            "recent_7d_rate": 0, "prior_7d_rate": 0, "trend": "flat",
        }}

    # Determine date range
    end_date = datetime.now().strftime("%Y-%m-%d")
    if days == 0:
        start_date = earliest_date or (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
    else:
        start_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")

    # Fetch day-wise stats from SmartLead
    try:
        _sl_rate.wait()
        stats_resp = requests.get(
            f"{SMARTLEAD_INTERNAL_API}/analytics/day-wise-overall-stats",
            headers=sl_internal_headers(),
            params={
                "campaign_ids": ",".join(matched_ids),
                "start_date": start_date,
                "end_date": end_date,
                "timezone": "America/New_York",
            },
            timeout=30,
        )
        stats_data = stats_resp.json() if stats_resp.status_code == 200 else {}
        if stats_resp.status_code != 200:
            print(f"TRENDS: day-wise-overall-stats returned {stats_resp.status_code}: {stats_resp.text[:200]}")
    except Exception as e:
        print(f"TRENDS: day-wise-overall-stats exception: {e}")
        stats_data = {}

    day_stats = []
    if isinstance(stats_data, dict):
        day_stats = stats_data.get("data", {}).get("day_wise_stats", [])
    print(f"TRENDS: client={client_name}, campaigns={len(matched_ids)}, days_returned={len(day_stats)}")

    # Build raw daily data
    raw_days = []
    total_sent = 0
    total_replied = 0
    total_bounced = 0
    for day in day_stats:
        metrics = day.get("email_engagement_metrics", {})
        sent = metrics.get("sent", 0)
        replied = metrics.get("replied", 0)
        bounced = metrics.get("bounced", 0)
        raw_days.append({
            "date": day.get("date", ""),
            "sent": sent,
            "replied": replied,
            "bounced": bounced,
        })
        total_sent += sent
        total_replied += replied
        total_bounced += bounced

    # Compute rolling 7-day rates (sum of last 7 sending days / sum of sends)
    # This prevents spikes from low-send days getting inflated by delayed replies
    data_points = []
    for i, day in enumerate(raw_days):
        if day["sent"] == 0:
            data_points.append({**day, "reply_rate": None, "bounce_rate": None})
            continue
        # Look back up to 7 sending days (including current)
        window_sent = 0
        window_replied = 0
        window_bounced = 0
        sending_count = 0
        for j in range(i, -1, -1):
            if raw_days[j]["sent"] > 0:
                window_sent += raw_days[j]["sent"]
                window_replied += raw_days[j]["replied"]
                window_bounced += raw_days[j]["bounced"]
                sending_count += 1
                if sending_count >= 7:
                    break
        reply_rate = round(window_replied / window_sent * 100, 2) if window_sent > 0 else None
        bounce_rate = round(window_bounced / window_sent * 100, 2) if window_sent > 0 else None
        data_points.append({**day, "reply_rate": reply_rate, "bounce_rate": bounce_rate})

    # Compute summary
    avg_reply_rate = round(total_replied / total_sent * 100, 2) if total_sent > 0 else 0
    avg_bounce_rate = round(total_bounced / total_sent * 100, 2) if total_sent > 0 else 0

    # Trend: last 7 sending days vs prior 7 sending days
    sending_days = [d for d in data_points if d["sent"] > 0]
    recent_7 = sending_days[-7:] if len(sending_days) >= 7 else sending_days
    prior_7 = sending_days[-14:-7] if len(sending_days) >= 14 else []

    recent_sent = sum(d["sent"] for d in recent_7)
    recent_replied = sum(d["replied"] for d in recent_7)
    recent_rate = round(recent_replied / recent_sent * 100, 2) if recent_sent > 0 else 0

    prior_sent = sum(d["sent"] for d in prior_7)
    prior_replied = sum(d["replied"] for d in prior_7)
    prior_rate = round(prior_replied / prior_sent * 100, 2) if prior_sent > 0 else 0

    if prior_rate == 0:
        trend = "flat"
    elif recent_rate >= prior_rate:
        trend = "up"
    else:
        trend = "down"

    return {
        "client_name": client_name,
        "days": days,
        "campaigns_matched": len(matched_ids),
        "data": data_points,
        "summary": {
            "total_sent": total_sent,
            "total_replied": total_replied,
            "total_bounced": total_bounced,
            "avg_reply_rate": avg_reply_rate,
            "avg_bounce_rate": avg_bounce_rate,
            "recent_7d_rate": recent_rate,
            "prior_7d_rate": prior_rate,
            "trend": trend,
        },
    }


# ---------------------------------------------------------------------------
# Delete client infrastructure (SSE)
# ---------------------------------------------------------------------------

def delete_client_infra_sse(params, write_fn):
    """Stream SSE events for each step of infrastructure deletion.

    write_fn(str) writes a chunk to the HTTP response.
    params: dict with keys client_id, client_name.
    """
    import traceback

    client_id = params["client_id"]
    client_name = params["client_name"]

    def event(step, status, message=""):
        data = json.dumps({"step": step, "status": status, "message": message})
        return f"data: {data}\n\n"

    # Get all accounts for this client
    accounts = _dash().get_accounts_by_client(int(client_id))
    if not accounts:
        write_fn(event(0, "error", "No accounts found for this client"))
        return

    domains = set()
    account_ids = []
    for acc in accounts:
        account_ids.append(acc["id"])
        email = acc.get("from_email", "")
        domain = email.split("@")[-1] if "@" in email else ""
        if domain:
            domains.add(domain)

    # ── Step 1: Remove from campaigns ──
    write_fn(event(1, "running"))
    try:
        campaign_removals = 0
        for acc in accounts:
            email = acc.get("from_email", "")
            if (acc.get("campaign_count", 0) or 0) > 0:
                from routes.campaigns import api_inbox_campaigns, api_remove_from_campaign
                campaigns_data = api_inbox_campaigns(email)
                for camp in campaigns_data.get("campaigns", []):
                    api_remove_from_campaign({"email": email, "campaign_id": camp["campaign_id"]})
                    campaign_removals += 1
        write_fn(event(1, "done", f"Removed from {campaign_removals} campaign(s)"))
    except Exception as e:
        write_fn(event(1, "error", str(e)))
        return

    # ── Step 2: Delete SmartLead accounts ──
    write_fn(event(2, "running"))
    try:
        # Log deletion history before deleting
        store.log_inbox_events([{
            "account_id": acc["id"], "email": acc.get("from_email", ""),
            "event_type": "delete",
            "old_value": {"client_id": client_id, "client_name": client_name},
            "new_value": None,
        } for acc in accounts])
        # Bulk delete via API
        for acc_id in account_ids:
            _sl_rate.wait()
            r = requests.delete(
                f"{SMARTLEAD_API}/email-accounts/{acc_id}?api_key={SMARTLEAD_KEY}",
                timeout=30,
            )
            if r.status_code not in (200, 204):
                write_fn(event(2, "error", f"Failed to delete account {acc_id}: {r.status_code}"))
                return
        write_fn(event(2, "done", f"Deleted {len(account_ids)} account(s)"))
    except Exception as e:
        write_fn(event(2, "error", str(e)))
        return

    # ── Step 3: Cancel Zapmail domains ──
    write_fn(event(3, "running"))
    try:
        zm_domains = zm_list_domains()
        zm_domain_ids = [d["id"] for d in zm_domains if d.get("domain") in domains]
        if zm_domain_ids:
            zm_delete = _dash().zm_delete_domains
            # Delete one at a time as fallback if bulk fails
            result = zm_delete(zm_domain_ids)
            if isinstance(result, dict) and result.get("error"):
                # Try one-by-one
                cancelled = 0
                for did in zm_domain_ids:
                    r2 = zm_delete([did])
                    if not (isinstance(r2, dict) and r2.get("error")):
                        cancelled += 1
                write_fn(event(3, "done", f"Cancelled {cancelled}/{len(zm_domain_ids)} domain(s)"))
            else:
                write_fn(event(3, "done", f"Cancelled {len(zm_domain_ids)} domain(s)"))
        else:
            write_fn(event(3, "done", "No Zapmail domains found (already removed or not connected)"))
    except Exception as e:
        # Don't block deletion on Zapmail errors — continue with remaining steps
        write_fn(event(3, "done", f"Zapmail step skipped ({e})"))

    # ── Step 4: Update Google Sheet ──
    write_fn(event(4, "running"))
    try:
        _, all_sheet_domains = get_all_master_domains()
        updated = 0
        for sd in all_sheet_domains:
            if sd["domain"] in domains:
                write_range("THT Domains ", f"B{sd['row_number']}", [["Cancelled"]])
                write_range("THT Domains ", f"D{sd['row_number']}", [[f"{client_name} (deleted)"]])
                updated += 1
        write_fn(event(4, "done", f"Updated {updated} domain(s)"))
    except Exception as e:
        write_fn(event(4, "error", str(e)))
        return

    # ── Step 5: Delete SmartLead client ──
    write_fn(event(5, "running"))
    try:
        _sl_rate.wait()
        r = requests.post(
            f"{SMARTLEAD_INTERNAL_API}/client/delete",
            headers=sl_internal_headers(),
            json={"id": int(client_id)},
            timeout=30,
        )
        if r.status_code == 200:
            write_fn(event(5, "done"))
        else:
            write_fn(event(5, "done", "Client kept (may have other accounts)"))
    except Exception as e:
        write_fn(event(5, "error", str(e)))
        return

    invalidate_cache()
    write_fn(event(0, "complete"))


# ---------------------------------------------------------------------------
# Transition client infrastructure (SSE)
# ---------------------------------------------------------------------------

def transition_client_sse(params, write_fn):
    """Stream SSE events for transitioning infrastructure from one client to another.

    write_fn(str) writes a chunk to the HTTP response.
    params: dict with keys client_id, client_name, new_client_name,
            forwarding_domain, is_new_client.
    """
    import traceback

    client_id = params["client_id"]
    client_name = params["client_name"]
    new_client_name = params["new_client_name"]
    forwarding_domain = params["forwarding_domain"]
    is_new_client = params["is_new_client"]

    def event(step, status, message=""):
        data = json.dumps({"step": step, "status": status, "message": message})
        return f"data: {data}\n\n"

    # Get all accounts for the source client
    accounts = _dash().get_accounts_by_client(int(client_id))
    if not accounts:
        write_fn(event(0, "error", "No accounts found for this client"))
        return

    domains = set()
    for acc in accounts:
        email = acc.get("from_email", "")
        domain = email.split("@")[-1] if "@" in email else ""
        if domain:
            domains.add(domain)

    # ── Step 1: SmartLead client (find or create new) ──
    write_fn(event(1, "running"))
    sl_client_id = None
    try:
        _sl_rate.wait()
        sl_clients = requests.get(
            f"{SMARTLEAD_API}/client?api_key={SMARTLEAD_KEY}", timeout=30
        ).json()
        client_lower = new_client_name.lower().strip()
        for c in sl_clients:
            if c["name"].lower().strip() == client_lower:
                sl_client_id = c["id"]
                break
        if not sl_client_id and not is_new_client:
            for c in sl_clients:
                cn = c["name"].lower().strip()
                if client_lower in cn or cn in client_lower:
                    sl_client_id = c["id"]
                    break
        if not sl_client_id:
            slug = new_client_name.lower().replace("'", "").replace(" ", "").replace("&", "")
            cl_email = f"tht.{slug}.client@gmail.com"
            _sl_rate.wait()
            cr = requests.post(
                f"{SMARTLEAD_API}/client/save?api_key={SMARTLEAD_KEY}",
                json={"name": new_client_name, "email": cl_email, "password": "THTclient2026!"},
                timeout=30,
            )
            if cr.status_code == 201:
                sl_client_id = cr.json().get("clientId")
            else:
                write_fn(event(1, "error", f"Failed to create client: {cr.status_code} {cr.text[:200]}"))
                return
        write_fn(event(1, "done"))
    except Exception as e:
        write_fn(event(1, "error", str(e)))
        return

    # ── Step 2: SmartLead tags (replace old client tag with new) ──
    write_fn(event(2, "running"))
    try:
        all_tags = sl_get_all_tags()

        for acc in accounts:
            acc_id = acc["id"]
            # Get current group tag to determine A/B designation
            old_group_tag = get_group_tag_from_account(acc)
            parsed = parse_group_tag(old_group_tag or "")
            ab = parsed["group_letter"] if parsed["role"] == "client" else "A"

            new_group_tag_name = build_client_group_tag(new_client_name, ab)
            new_group_tag_id = sl_find_or_create_tag(new_group_tag_name, existing_tags=all_tags)

            # Rebuild: [Zapmail, new group tag, warmup date]
            new_tags = []
            for t in acc.get("tags", []):
                if t.get("name", "").lower() == "zapmail":
                    new_tags.append(t["id"])
                elif re.match(r'^\d{1,2}/\d{1,2}/\d{2}$', t.get("name", "")):
                    new_tags.append(t["id"])
            if new_group_tag_id not in new_tags:
                new_tags.append(new_group_tag_id)
            sl_tag_account(acc_id, new_tags, client_id=sl_client_id)

        write_fn(event(2, "done"))
    except Exception as e:
        write_fn(event(2, "error", f"{e}\n{traceback.format_exc()}"))
        return

    # ── Step 3: Verify client assignment ──
    write_fn(event(3, "running"))
    try:
        if accounts:
            _sl_rate.wait()
            sample = requests.get(
                f"{SMARTLEAD_API}/email-accounts/{accounts[0]['id']}/?api_key={SMARTLEAD_KEY}",
                timeout=30,
            ).json()
            assigned_client = sample.get("client_id") or sample.get("clientId")
            if assigned_client != sl_client_id:
                write_fn(event(3, "error", f"Client assignment mismatch: expected {sl_client_id}, got {assigned_client}"))
                return
        write_fn(event(3, "done"))
    except Exception as e:
        write_fn(event(3, "error", str(e)))
        return

    # ── Step 4: Zapmail domain tags ──
    write_fn(event(4, "running"))
    try:
        zm_domains = zm_list_domains()
        zm_domain_ids = [d["id"] for d in zm_domains if d.get("domain") in domains]
        if zm_domain_ids:
            existing_tags = zm_list_domain_tags()
            tag_list = existing_tags.get("data", []) if isinstance(existing_tags, dict) else []
            client_zm_tag_id = None
            for t in tag_list:
                if t.get("name", "").lower().strip() == new_client_name.lower().strip():
                    client_zm_tag_id = t["id"]
                    break
            if not client_zm_tag_id:
                result = zm_create_domain_tag(new_client_name)
                if isinstance(result, dict) and "data" in result:
                    created_tags = result["data"]
                    if isinstance(created_tags, list) and created_tags:
                        client_zm_tag_id = created_tags[0].get("id")
                    elif isinstance(created_tags, dict):
                        client_zm_tag_id = created_tags.get("id")
            if client_zm_tag_id:
                zm_assign_domain_tag(zm_domain_ids, [client_zm_tag_id])
        write_fn(event(4, "done"))
    except Exception as e:
        write_fn(event(4, "error", str(e)))
        return

    # ── Step 5: Zapmail forwarding ──
    write_fn(event(5, "running"))
    try:
        zm_domains = zm_list_domains()
        zm_domain_ids = [d["id"] for d in zm_domains if d.get("domain") in domains]
        if zm_domain_ids and forwarding_domain:
            fwd = forwarding_domain if forwarding_domain.startswith("http") else f"https://{forwarding_domain}"
            zm_set_forwarding(zm_domain_ids, fwd)
        write_fn(event(5, "done"))
    except Exception as e:
        write_fn(event(5, "error", str(e)))
        return

    # ── Step 6: Google Sheet ──
    write_fn(event(6, "running"))
    try:
        _, all_sheet_domains = get_all_master_domains()
        for sd in all_sheet_domains:
            if sd["domain"] in domains:
                write_range("THT Domains ", f"D{sd['row_number']}", [[new_client_name]])
        setup_client_tab(new_client_name, list(domains))
        write_fn(event(6, "done"))
    except Exception as e:
        write_fn(event(6, "error", str(e)))
        return

    # Update inbox_group records with new group tag
    try:
        all_ig = store.get_all_inbox_groups()
        for ig in all_ig:
            if ig.get("assigned_client") == client_name:
                parsed = parse_group_tag(ig.get("group_tag", ""))
                ab = parsed.get("group_letter", "A")
                new_tag = build_client_group_tag(new_client_name, ab)
                store.update_inbox_group(ig["id"],
                    group_tag=new_tag,
                    assigned_client=new_client_name,
                )
    except Exception:
        pass

    invalidate_cache()
    write_fn(event(0, "complete"))


# ---------------------------------------------------------------------------
# Client list
# ---------------------------------------------------------------------------

def api_clients_list():
    """Deduplicated client list from SmartLead + Google Sheet for the dropdown."""
    names = set()
    # SmartLead clients
    try:
        _sl_rate.wait()
        sl_clients = requests.get(
            f"{SMARTLEAD_API}/client?api_key={SMARTLEAD_KEY}", timeout=30
        ).json()
        for c in sl_clients:
            if c.get("name"):
                names.add(c["name"].strip())
    except Exception:
        pass
    # Google Sheet notes column (column D = client names for in-use domains)
    try:
        _, all_domains = get_all_master_domains()
        for d in all_domains:
            note = d.get("notes", "").strip()
            if note and d.get("status", "").lower().strip() == "in use":
                names.add(note)
    except Exception:
        pass
    # Remove generic names
    return {"clients": sorted(n for n in names if n and not n.lower().startswith("generic"))}


# ---------------------------------------------------------------------------
# Assign client to pipeline (SSE)
# ---------------------------------------------------------------------------

def assign_client_sse(params, write_fn):
    """Stream SSE events for each step of the reassignment process.

    write_fn(str) writes a chunk to the HTTP response.
    params: dict with keys pipeline_id, client_name, forwarding_domain,
            is_new_client, ab_group (default "A").
    """
    import traceback

    pipeline_id = params["pipeline_id"]
    client_name = params["client_name"]
    forwarding_domain = params["forwarding_domain"]
    is_new_client = params["is_new_client"]
    ab_group = params.get("ab_group", "A")

    def event(step, status, message=""):
        data = json.dumps({"step": step, "status": status, "message": message})
        return f"data: {data}\n\n"

    # Load the pipeline
    pipeline = store.load_pipeline(pipeline_id)
    if not pipeline:
        write_fn(event(0, "error", "Pipeline not found"))
        return

    domains = [d["domain"] for d in pipeline.get("purchased_domains", [])]
    # Also support newer pipeline format where domains is a dict keyed by domain name
    if not domains and isinstance(pipeline.get("domains"), dict):
        domains = list(pipeline["domains"].keys())
    if not domains:
        write_fn(event(0, "error", "No domains in pipeline"))
        return

    original_name = pipeline.get("client_name", "")

    # ── Step 1: SmartLead client ──
    write_fn(event(1, "running"))
    sl_client_id = None
    try:
        _sl_rate.wait()
        sl_clients = requests.get(
            f"{SMARTLEAD_API}/client?api_key={SMARTLEAD_KEY}", timeout=30
        ).json()
        client_lower = client_name.lower().strip()
        for c in sl_clients:
            if c["name"].lower().strip() == client_lower:
                sl_client_id = c["id"]
                break
        if not sl_client_id and not is_new_client:
            # Fuzzy match
            for c in sl_clients:
                cn = c["name"].lower().strip()
                if client_lower in cn or cn in client_lower:
                    sl_client_id = c["id"]
                    break
        if not sl_client_id:
            slug = client_name.lower().replace("'", "").replace(" ", "").replace("&", "")
            cl_email = f"tht.{slug}.client@gmail.com"
            _sl_rate.wait()
            cr = requests.post(
                f"{SMARTLEAD_API}/client/save?api_key={SMARTLEAD_KEY}",
                json={"name": client_name, "email": cl_email, "password": "THTclient2026!"},
                timeout=30,
            )
            if cr.status_code == 201:
                sl_client_id = cr.json().get("clientId")
            else:
                write_fn(event(1, "error", f"Failed to create client: {cr.status_code} {cr.text[:200]}"))
                return
        write_fn(event(1, "done"))
    except Exception as e:
        write_fn(event(1, "error", str(e)))
        return

    # ── Step 2: SmartLead tags ──
    # Required format: [Zapmail, ClientName, WarmupStartDate] — always all 3
    write_fn(event(2, "running"))
    try:
        all_tags = sl_get_all_tags()

        # 1. Find/create client tag
        # Group tag replaces the old client-name-only tag

        # 2. Find Zapmail tag (ID 262254)
        zapmail_tag_id = None
        for tag_name, tag_data in all_tags.items():
            if tag_name.lower().strip() == "zapmail":
                zapmail_tag_id = tag_data["id"]
                break

        # 3. Find warmup start date tag from pipeline config
        warmup_date = pipeline.get("infrastructure", {}).get("warmup_start_date", "")
        date_tag_id = None
        if warmup_date:
            # Convert "2026-03-28" to "3/28/26" format for tag lookup
            from datetime import datetime as dt
            try:
                d = dt.strptime(warmup_date, "%Y-%m-%d")
                date_tag_name = f"{d.month}/{d.day}/{d.strftime('%y')}"
            except ValueError:
                date_tag_name = warmup_date
            date_tag_id = sl_find_or_create_tag(date_tag_name, existing_tags=all_tags)

        # Get all SmartLead accounts for these domains
        our_domains = set(domains)
        our_accounts = []
        offset = 0
        while True:
            _sl_rate.wait()
            batch = requests.get(
                f"{SMARTLEAD_API}/email-accounts/?api_key={SMARTLEAD_KEY}&offset={offset}&limit=100",
                timeout=30,
            ).json()
            if isinstance(batch, list):
                for acc in batch:
                    email = acc.get("from_email", acc.get("email", ""))
                    domain = email.split("@")[-1] if "@" in email else ""
                    if domain in our_domains:
                        our_accounts.append(acc)
                if len(batch) < 100:
                    break
                offset += 100
            else:
                break

        if not our_accounts:
            write_fn(event(2, "error", "No SmartLead accounts found for these domains"))
            return

        # Fallback: derive warmup date from accounts if pipeline doesn't have it
        if not date_tag_id and our_accounts:
            from datetime import datetime as dt
            warmup_dates = []
            for acc in our_accounts:
                wd = (acc.get("warmup_details") or {}).get("warmup_created_at", "")
                if wd:
                    warmup_dates.append(wd[:10])
            if warmup_dates:
                earliest = min(warmup_dates)
                try:
                    d = dt.strptime(earliest, "%Y-%m-%d")
                    date_tag_name = f"{d.month}/{d.day}/{d.strftime('%y')}"
                    date_tag_id = sl_find_or_create_tag(date_tag_name, existing_tags=all_tags)
                except ValueError:
                    pass

        # Build the required 3-tag list: [Zapmail, GroupTag, WarmupDate]
        group_tag_name = build_client_group_tag(client_name, ab_group)
        group_tag_id = sl_find_or_create_tag(group_tag_name, existing_tags=all_tags)

        required_tags = []
        if zapmail_tag_id:
            required_tags.append(zapmail_tag_id)
        if group_tag_id:
            required_tags.append(group_tag_id)
        if date_tag_id:
            required_tags.append(date_tag_id)

        # Set all accounts to exactly the 3 required tags
        for acc in our_accounts:
            sl_tag_account(acc["id"], required_tags, client_id=sl_client_id)

        write_fn(event(2, "done"))
    except Exception as e:
        write_fn(event(2, "error", f"{e}\n{traceback.format_exc()}"))
        return

    # ── Step 3: SmartLead client assignment verification ──
    write_fn(event(3, "running"))
    try:
        # Already handled in step 2 via client_id param in sl_tag_account
        # Verify a sample account
        if our_accounts:
            _sl_rate.wait()
            sample = requests.get(
                f"{SMARTLEAD_API}/email-accounts/{our_accounts[0]['id']}/?api_key={SMARTLEAD_KEY}",
                timeout=30,
            ).json()
            assigned_client = sample.get("client_id") or sample.get("clientId")
            if assigned_client != sl_client_id:
                write_fn(event(3, "error", f"Client assignment mismatch: expected {sl_client_id}, got {assigned_client}"))
                return
        write_fn(event(3, "done"))
    except Exception as e:
        write_fn(event(3, "error", str(e)))
        return

    # ── Step 4: Zapmail domain tags ──
    write_fn(event(4, "running"))
    try:
        # Get all Zapmail domains and find ours
        zm_domains = zm_list_domains()
        zm_domain_ids = []
        for d in zm_domains:
            if d.get("domain") in our_domains:
                zm_domain_ids.append(d["id"])

        if zm_domain_ids:
            # Check if client tag already exists
            existing_tags = zm_list_domain_tags()
            tag_list = existing_tags.get("data", []) if isinstance(existing_tags, dict) else []
            client_zm_tag_id = None
            for t in tag_list:
                if t.get("name", "").lower().strip() == client_name.lower().strip():
                    client_zm_tag_id = t["id"]
                    break
            if not client_zm_tag_id:
                result = zm_create_domain_tag(client_name)
                if isinstance(result, dict) and "data" in result:
                    created_tags = result["data"]
                    if isinstance(created_tags, list) and created_tags:
                        client_zm_tag_id = created_tags[0].get("id")
                    elif isinstance(created_tags, dict):
                        client_zm_tag_id = created_tags.get("id")
            if client_zm_tag_id:
                zm_assign_domain_tag(zm_domain_ids, [client_zm_tag_id])
        write_fn(event(4, "done"))
    except Exception as e:
        write_fn(event(4, "error", str(e)))
        return

    # ── Step 5: Zapmail forwarding ──
    write_fn(event(5, "running"))
    try:
        if zm_domain_ids and forwarding_domain:
            fwd = forwarding_domain if forwarding_domain.startswith("http") else f"https://{forwarding_domain}"
            zm_set_forwarding(zm_domain_ids, fwd)
        write_fn(event(5, "done"))
    except Exception as e:
        write_fn(event(5, "error", str(e)))
        return

    # ── Step 6: Google Sheet ──
    write_fn(event(6, "running"))
    try:
        _, all_sheet_domains = get_all_master_domains()
        for sd in all_sheet_domains:
            if sd["domain"] in our_domains:
                write_range("THT Domains ", f"D{sd['row_number']}", [[client_name]])
        # Set up client tab
        setup_client_tab(client_name, list(our_domains))
        write_fn(event(6, "done"))
    except Exception as e:
        write_fn(event(6, "error", str(e)))
        return

    # ── Step 7: Pipeline record ──
    write_fn(event(7, "running"))
    try:
        pipeline["client_name"] = client_name
        pipeline["original_group"] = original_name
        pipeline["updated_at"] = datetime.now().isoformat()
        store.save_pipeline(pipeline)

        # Update inbox_group record with new group_tag
        ig = store.get_inbox_group_by_tag(original_name)
        if ig:
            store.update_inbox_group(ig["id"],
                group_tag=group_tag_name,
                assigned_client=client_name,
                role="client",
                status="active",
            )
            store.log_group_event(ig["id"], "assigned_to_client", {
                "client_name": client_name,
                "ab_group": ab_group,
                "old_tag": original_name,
                "new_tag": group_tag_name,
            })

        write_fn(event(7, "done"))
    except Exception as e:
        write_fn(event(7, "error", str(e)))
        return

    invalidate_cache()
    write_fn(event(0, "complete"))
