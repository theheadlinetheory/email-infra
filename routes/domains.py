"""Domain management route handlers for the THT dashboard.

Extracted from dashboard.py. Depends on:
- dashboard (lazy import): get_all_accounts
- clients.registrars: list_domains, set_auto_renew, Spaceship, SPACESHIP_API
- clients.zapmail: zm_list_domains
- zapmail_ops: zm_get_wallet_balance, zm_get_subscriptions, zm_get_placement_results
- sheets: get_all_master_domains, get_sheets_service, SHEET_ID, MASTER_TAB
- db (as store): get_available_domains, get_all_domains, cache_get, cache_patch
- tag_utils: get_group_tag_from_account
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import db as store
from clients.registrars import (
    list_domains as registrar_list_domains,
    set_auto_renew as registrar_set_auto_renew,
    Spaceship,
    SPACESHIP_API,
)
from clients.zapmail import zm_list_domains
from tag_utils import get_group_tag_from_account
from zapmail_ops import (
    zm_get_wallet_balance,
    zm_get_subscriptions,
    zm_get_placement_results,
)
from sheets import (
    get_all_master_domains,
    get_service as get_sheets_service,
    SHEET_ID,
    MASTER_TAB,
)


# ---------------------------------------------------------------------------
# Spaceship → Sheet sync state
# ---------------------------------------------------------------------------

_SPACESHIP_MIN_INTERVAL = 60  # seconds between syncs
_last_spaceship_sync = 0.0


# ---------------------------------------------------------------------------
# Domain inventory alert state
# ---------------------------------------------------------------------------

DOMAIN_INVENTORY_THRESHOLD = 20
_inventory_alert_times: dict = {}  # {"Client": datetime, "Acquisition": datetime}


# ---------------------------------------------------------------------------
# Registrar helpers (thin wrappers)
# ---------------------------------------------------------------------------

def porkbun_list_domains():
    return registrar_list_domains("porkbun")


def spaceship_list_domains():
    return registrar_list_domains("spaceship")


# ---------------------------------------------------------------------------
# Spaceship → Sheet sync
# ---------------------------------------------------------------------------

def sync_spaceship_to_sheet():
    """Add any Spaceship domains missing from the Google Sheet.

    Runs on every dashboard sync/load. Debounced to once per minute minimum.
    """
    global _last_spaceship_sync
    now = time.time()
    if now - _last_spaceship_sync < _SPACESHIP_MIN_INTERVAL:
        return
    _last_spaceship_sync = now

    try:
        if not Spaceship.is_configured():
            return

        # Get all Spaceship domains
        all_ss = []
        skip = 0
        ss_headers = Spaceship._headers()
        while True:
            r = requests.get(f"{SPACESHIP_API}/domains",
                             headers=ss_headers, params={"take": 100, "skip": skip}, timeout=30)
            items = r.json().get("items", [])
            if not items:
                break
            all_ss.extend(items)
            skip += 100
            if len(items) < 100:
                break

        ss_map = {d["name"]: d for d in all_ss}

        # Get sheet domains
        _, sheet_domains = get_all_master_domains()
        sheet_names = set(d["domain"].lower().strip() for d in sheet_domains)

        # Find missing
        missing = sorted(set(ss_map.keys()) - sheet_names)
        if not missing:
            return

        # Check Zapmail for status
        try:
            zm_domains = zm_list_domains()
            zm_names = set(d.get("domain", "") for d in zm_domains)
        except Exception:
            zm_names = set()

        # Build rows: Domain | Status | Provider | Client | Pool
        rows = []
        for domain in missing:
            in_zapmail = domain in zm_names
            is_branded = "headlinetheory" in domain

            status = "In use" if in_zapmail else "Available"
            pool = "Acquisition" if is_branded else "Client"

            rows.append([domain, status, "Spaceship", "", pool])

        # Append to sheet
        service = get_sheets_service()
        service.spreadsheets().values().append(
            spreadsheetId=SHEET_ID,
            range=f"{MASTER_TAB}!A1",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": rows},
        ).execute()

        print(f"[spaceship-sync] Added {len(rows)} domains to sheet "
              f"({sum(1 for r in rows if r[1] == 'Available')} available, "
              f"{sum(1 for r in rows if r[1] == 'In use')} in use)")

    except Exception as e:
        print(f"[spaceship-sync] Error: {e}")


# ---------------------------------------------------------------------------
# ZapMail domain routes
# ---------------------------------------------------------------------------

def api_zapmail():
    """ZapMail domains grouped by tag (client), with renewal alerts."""
    domains = zm_list_domains()
    now = datetime.now()

    # Group by tag (client name)
    by_client = {}
    for d in domains:
        tags = [t.get("name", "") for t in d.get("tags", [])]
        client = tags[0] if tags else "Untagged"
        if client not in by_client:
            by_client[client] = []

        # Calculate next renewal: createdAt + N months
        created = d.get("createdAt", "")
        next_renewal = None
        days_until_renewal = None
        if created:
            try:
                created_dt = datetime.fromisoformat(created.replace("Z", "+00:00")).replace(tzinfo=None)
                # Monthly renewal on same day of month as creation
                renewal = created_dt
                while renewal <= now:
                    month = renewal.month + 1
                    year = renewal.year
                    if month > 12:
                        month = 1
                        year += 1
                    renewal = renewal.replace(year=year, month=month)
                next_renewal = renewal.strftime("%Y-%m-%d")
                days_until_renewal = (renewal - now).days
            except Exception:
                pass

        mailboxes = d.get("mailboxes", [])
        by_client[client].append({
            "id": d["id"],
            "domain": d["domain"],
            "status": d.get("status", "UNKNOWN"),
            "mailbox_count": int(d.get("assignedMailboxesCount", 0) or len(mailboxes)),
            "mailboxes": [m.get("username", "") + "@" + d["domain"] for m in mailboxes],
            "auto_renew": d.get("autoRenew", False),
            "created": created[:10] if created else "",
            "next_renewal": next_renewal,
            "days_until_renewal": days_until_renewal,
            "tags": tags,
        })

    # Build summary per client
    clients = []
    for client_name, client_domains in sorted(by_client.items()):
        total_mailboxes = sum(d["mailbox_count"] for d in client_domains)
        renewing_soon = [d for d in client_domains if d["days_until_renewal"] is not None and d["days_until_renewal"] <= 3]
        clients.append({
            "name": client_name,
            "domains": len(client_domains),
            "mailboxes": total_mailboxes,
            "renewing_soon": len(renewing_soon),
            "domain_list": client_domains,
        })

    # Sort: renewal alerts first
    clients.sort(key=lambda c: (0 if c["renewing_soon"] > 0 else 1, c["name"].lower()))

    return {
        "total_domains": len(domains),
        "total_mailboxes": sum(c["mailboxes"] for c in clients),
        "clients": clients,
        "generated_at": now.isoformat(),
    }


def api_domains():
    """All registered domains from Porkbun + Spaceship with expiry alerts."""
    now = datetime.now()
    all_domains = porkbun_list_domains() + spaceship_list_domains()

    for d in all_domains:
        if d["expires"]:
            try:
                exp = datetime.strptime(d["expires"], "%Y-%m-%d")
                d["days_until_expiry"] = (exp - now).days
            except Exception:
                d["days_until_expiry"] = None
        else:
            d["days_until_expiry"] = None

    # Sort by expiry (soonest first)
    all_domains.sort(key=lambda d: d.get("days_until_expiry") or 9999)

    expiring_soon = [d for d in all_domains if d["days_until_expiry"] is not None and d["days_until_expiry"] <= 14]
    no_auto_renew = [d for d in all_domains if not d["auto_renew"] and d["days_until_expiry"] is not None and d["days_until_expiry"] <= 30]

    # Group by registrar
    by_registrar = {}
    for d in all_domains:
        reg = d["registrar"]
        if reg not in by_registrar:
            by_registrar[reg] = []
        by_registrar[reg].append(d)

    return {
        "total_domains": len(all_domains),
        "expiring_soon": len(expiring_soon),
        "no_auto_renew_30d": len(no_auto_renew),
        "by_registrar": by_registrar,
        "alerts": [d for d in no_auto_renew if d["days_until_expiry"] <= 14],
        "generated_at": now.isoformat(),
    }


def api_zapmail_sync():
    """Check ZapMail domain tags vs SmartLead group tags for mismatches."""
    import dashboard as _dash
    zm_domains = zm_list_domains()
    sl_accounts = _dash.get_all_accounts()

    # Build domain -> ZapMail tag
    zm_tag_by_domain = {}
    for d in zm_domains:
        tags = [t.get("name", "") for t in d.get("tags", [])]
        if tags:
            zm_tag_by_domain[d["domain"]] = tags[0]

    # Build domain -> SmartLead group tag (from account tags, not client_id)
    sl_tag_by_domain = {}
    for a in sl_accounts:
        email = a.get("from_email", "")
        domain = email.split("@")[-1] if "@" in email else ""
        group_tag = get_group_tag_from_account(a)
        if domain and group_tag:
            sl_tag_by_domain[domain] = group_tag

    # Find mismatches
    mismatches = []
    all_domains = set(zm_tag_by_domain.keys()) | set(sl_tag_by_domain.keys())
    for domain in sorted(all_domains):
        zm_tag = zm_tag_by_domain.get(domain)
        sl_tag = sl_tag_by_domain.get(domain)
        if zm_tag and sl_tag:
            zm_lower = zm_tag.lower().strip()
            sl_lower = sl_tag.lower().strip()
            if zm_lower != sl_lower and zm_lower not in sl_lower and sl_lower not in zm_lower:
                mismatches.append({
                    "domain": domain,
                    "zapmail_tag": zm_tag,
                    "smartlead_tag": sl_tag,
                })

    zm_only = [d for d in zm_tag_by_domain if d not in sl_tag_by_domain]
    sl_only = [d for d in sl_tag_by_domain if d not in zm_tag_by_domain]

    return {
        "mismatches": mismatches,
        "zapmail_only_count": len(zm_only),
        "smartlead_only_count": len(sl_only),
        "zapmail_only": sorted(zm_only)[:20],
        "smartlead_only": sorted(sl_only)[:20],
        "total_checked": len(all_domains),
    }


# ---------------------------------------------------------------------------
# Wallet
# ---------------------------------------------------------------------------

def api_wallet():
    """Get ZapMail wallet balance."""
    return zm_get_wallet_balance()


# ---------------------------------------------------------------------------
# Domain inventory
# ---------------------------------------------------------------------------

def _send_inventory_alert(pool_name, count):
    """Send Slack alert for low domain inventory, max once per pool per 24h."""
    webhook_url = os.environ.get("SLACK_WEBHOOK_URL", "")
    if not webhook_url:
        return

    now = datetime.now(timezone.utc)
    last_sent = _inventory_alert_times.get(pool_name)
    if last_sent and (now - last_sent) < timedelta(hours=24):
        return  # Already alerted recently

    try:
        resp = requests.post(
            webhook_url,
            json={"text": f"⚠️ Domain inventory low: {pool_name} pool has {count} available (threshold: {DOMAIN_INVENTORY_THRESHOLD})"},
            timeout=10,
        )
        resp.raise_for_status()
        _inventory_alert_times[pool_name] = now
    except Exception as e:
        print(f"[SLACK] Failed to send inventory alert: {e}")


def api_domain_inventory():
    """Get available domain inventory split by client and acquisition pools."""
    client_domains = store.get_available_domains(pool="client")
    acquisition_domains = store.get_available_domains(pool="acquisition")
    client_count = len(client_domains)
    acq_count = len(acquisition_domains)
    client_low = client_count < DOMAIN_INVENTORY_THRESHOLD
    acq_low = acq_count < DOMAIN_INVENTORY_THRESHOLD

    if client_low:
        _send_inventory_alert("Client", client_count)
    if acq_low:
        _send_inventory_alert("Acquisition", acq_count)

    return {
        "client_available": client_count,
        "acquisition_available": acq_count,
        "client_threshold": DOMAIN_INVENTORY_THRESHOLD,
        "acquisition_threshold": DOMAIN_INVENTORY_THRESHOLD,
        "client_low": client_low,
        "acquisition_low": acq_low,
    }


def api_domains_list():
    """Full domain inventory from Supabase for the Domains tab."""
    all_domains = store.get_all_domains()
    summary = {"total": 0, "available": 0, "in_use": 0, "cancelled": 0, "do_not_use": 0,
               "by_provider": {}, "by_pool": {}}
    for d in all_domains:
        summary["total"] += 1
        s = d.get("status", "")
        if s in summary:
            summary[s] += 1
        p = d.get("provider", "")
        if p:
            summary["by_provider"][p] = summary["by_provider"].get(p, 0) + 1
        pool = d.get("pool", "")
        if pool:
            summary["by_pool"][pool] = summary["by_pool"].get(pool, 0) + 1
    return {"domains": all_domains, "summary": summary}


# ---------------------------------------------------------------------------
# Aging pool
# ---------------------------------------------------------------------------

def api_aging_pool():
    """Aging domain pool — batches of domains waiting to build reputation."""
    pool_path = Path(__file__).parent.parent / "state" / "aging_pool.json"
    old_path = Path(__file__).parent.parent / "state" / "generic_aging_domains.json"

    if not pool_path.exists() and old_path.exists():
        with open(old_path) as f:
            old = json.load(f)
        pool = {
            "threshold_days": 30,
            "batches": [{
                "id": f"{old.get('purchased', '2026-05-08')}-info-{len(old.get('domains', []))}",
                "name": old.get("description", "Imported batch"),
                "purchased": old.get("purchased", "2026-05-08"),
                "cost": 231.70,
                "ns_provider": "CloudNS",
                "status": "aging",
                "domains": old.get("domains", []),
            }],
        }
        with open(pool_path, "w") as f:
            json.dump(pool, f, indent=2)

    if not pool_path.exists():
        return {"threshold_days": 30, "total_domains": 0, "total_ready": 0, "total_b_groups_possible": 0, "batches": []}

    with open(pool_path) as f:
        pool = json.load(f)

    threshold = pool.get("threshold_days", 30)
    now = datetime.now()
    total_domains = 0
    total_ready = 0

    for batch in pool.get("batches", []):
        if batch.get("status") == "activated":
            batch["domain_count"] = 0
            batch["days_aged"] = 0
            batch["days_remaining"] = 0
            batch["progress_pct"] = 100
            batch["ready"] = True
            batch["b_groups_possible"] = 0
            continue

        count = len(batch.get("domains", []))
        batch["domain_count"] = count
        total_domains += count

        try:
            purchased = datetime.strptime(batch["purchased"], "%Y-%m-%d")
            days_aged = (now - purchased).days
        except (KeyError, ValueError):
            days_aged = 0

        batch["days_aged"] = days_aged
        batch["days_remaining"] = max(0, threshold - days_aged)
        batch["progress_pct"] = min(100, round(days_aged / threshold * 100)) if threshold > 0 else 100
        batch["ready"] = days_aged >= threshold
        batch["b_groups_possible"] = count // 14

        if batch["ready"]:
            total_ready += count

    return {
        "threshold_days": threshold,
        "total_domains": total_domains,
        "total_ready": total_ready,
        "total_b_groups_possible": total_domains // 14,
        "batches": pool.get("batches", []),
    }


def api_aging_pool_add(body):
    """Add a new batch of aging domains."""
    domains = body.get("domains", [])
    name = body.get("name", "").strip()
    purchased = body.get("purchased", "")
    if not domains or not name or not purchased:
        return {"error": "name, purchased, and domains required"}

    pool_path = Path(__file__).parent.parent / "state" / "aging_pool.json"
    if pool_path.exists():
        with open(pool_path) as f:
            pool = json.load(f)
    else:
        pool = {"threshold_days": 30, "batches": []}

    batch_id = f"{purchased}-{len(domains)}"
    batch = {
        "id": batch_id,
        "name": name,
        "purchased": purchased,
        "cost": body.get("cost", 0),
        "ns_provider": body.get("ns_provider", "CloudNS"),
        "status": "aging",
        "domains": [d.strip() for d in domains if d.strip()],
    }
    pool["batches"].append(batch)

    with open(pool_path, "w") as f:
        json.dump(pool, f, indent=2)

    return {"ok": True, "batch_id": batch_id, "domain_count": len(batch["domains"])}


def api_aging_pool_activate(body):
    """Remove domains from an aging batch for activation."""
    batch_id = body.get("batch_id", "")
    count = body.get("count", 14)
    if not batch_id:
        return {"error": "batch_id required"}

    pool_path = Path(__file__).parent.parent / "state" / "aging_pool.json"
    if not pool_path.exists():
        return {"error": "no aging pool found"}

    with open(pool_path) as f:
        pool = json.load(f)

    batch = None
    for b in pool.get("batches", []):
        if b["id"] == batch_id:
            batch = b
            break
    if not batch:
        return {"error": f"batch {batch_id} not found"}
    if batch.get("status") == "activated":
        return {"error": "batch already fully activated"}

    available = batch.get("domains", [])
    to_activate = available[:count]
    batch["domains"] = available[count:]
    if not batch["domains"]:
        batch["status"] = "activated"

    with open(pool_path, "w") as f:
        json.dump(pool, f, indent=2)

    return {"ok": True, "activated_domains": to_activate, "remaining": len(batch["domains"]), "batch_status": batch["status"]}


# ---------------------------------------------------------------------------
# Placement tests
# ---------------------------------------------------------------------------

def api_placement_tests():
    """Get placement test results."""
    return zm_get_placement_results()


# ---------------------------------------------------------------------------
# Subscriptions
# ---------------------------------------------------------------------------

def api_subscriptions():
    """Get ZapMail subscription/billing data with renewal warnings."""
    raw = zm_get_subscriptions()
    subs = raw if isinstance(raw, list) else raw.get("data", [])
    now = datetime.now(timezone.utc)
    result = []
    total_monthly = 0
    total_mailboxes = 0
    action_needed_count = 0
    for s in subs:
        if s.get("subscriptionStatus") != "ACTIVE":
            continue
        period_end = s.get("periodEnd", "")
        try:
            renews = datetime.fromisoformat(period_end.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        days_until = (renews - now).days
        price = s.get("price", 0)
        mailboxes = s.get("totalMailboxQuantity", 0)
        total_monthly += price
        total_mailboxes += mailboxes
        action_needed = days_until <= 16
        if action_needed:
            action_needed_count += 1
        result.append({
            "id": s.get("id"),
            "subscription_id": s.get("subscriptionId"),
            "price": price,
            "mailboxes": mailboxes,
            "renews": renews.strftime("%Y-%m-%d"),
            "days_until_renewal": days_until,
            "action_needed": action_needed,
            "created": s.get("subscriptionCreationDate", "")[:10],
        })
    result.sort(key=lambda x: x["renews"])
    return {
        "subscriptions": result,
        "total_monthly": total_monthly,
        "total_mailboxes": total_mailboxes,
        "action_needed_count": action_needed_count,
    }


# ---------------------------------------------------------------------------
# Domain renewals
# ---------------------------------------------------------------------------

def api_domain_renewals():
    """Return cached domain→renewal mapping. Built by sync_domain_renewals()."""
    cached, _ = store.cache_get("domain_renewals")
    if cached:
        return cached
    return {"domain_renewals": {}}


def sync_domain_renewals():
    """Build domain→subscription renewal mapping and cache it."""
    raw = zm_get_subscriptions()
    subs = raw if isinstance(raw, list) else raw.get("data", [])
    now = datetime.now(timezone.utc)
    sub_by_date = {}
    for s in subs:
        if s.get("subscriptionStatus") != "ACTIVE":
            continue
        period_end = s.get("periodEnd", "")
        try:
            renews = datetime.fromisoformat(period_end.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        cd = s.get("subscriptionCreationDate", "")[:10]
        if cd:
            entry = {"renews": renews.strftime("%Y-%m-%d"), "days_until": (renews - now).days}
            if cd not in sub_by_date or entry["days_until"] < sub_by_date[cd]["days_until"]:
                sub_by_date[cd] = entry
    all_domains = zm_list_domains()
    if not isinstance(all_domains, list):
        all_domains = []
    domain_map = {}
    for d in all_domains:
        mboxes = d.get("mailboxes", [])
        if not mboxes:
            continue
        mb_date = mboxes[0].get("createdAt", "")[:10]
        domain_name = d.get("domain", "")
        if mb_date in sub_by_date and domain_name:
            domain_map[domain_name] = sub_by_date[mb_date]
    result = {"domain_renewals": domain_map}
    store.cache_patch("domain_renewals", result)
    print(f"[sync_domain_renewals] Cached {len(domain_map)} domain renewal mappings")
    return result
