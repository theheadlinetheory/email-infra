#!/usr/bin/env python3
"""Health scoring and metrics for email accounts."""

import os
import time
import requests
from datetime import datetime, timedelta
import db as store
from clients.smartlead import (
    RateLimiter, sl_rest_limiter as _sl_rate,
    sl_internal_headers,
    SMARTLEAD_INTERNAL_API,
)


# Module-level caches
_health_cache = {"data": None, "time": 0}
_warmup_dates_cache = {"data": None, "time": 0}


def get_health_metrics(days=7):
    """Get per-inbox health metrics with 120-second cache."""
    now = time.time()
    if _health_cache["data"] is not None and now - _health_cache["time"] < 120:
        return _health_cache["data"]
    end = datetime.now().strftime("%Y-%m-%d")
    start = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    try:
        _sl_rate.wait()
        r = requests.get(
            f"{SMARTLEAD_INTERNAL_API}/analytics/mailbox/name-wise-health-metrics",
            headers=sl_internal_headers(),
            params={"start_date": start, "end_date": end, "timezone": "America/New_York", "full_data": "true"},
            timeout=30,
        )
        if r.status_code != 200:
            return _health_cache["data"] or {}
        data = r.json()
        metrics = data.get("data", {}).get("email_health_metrics", [])
        result = {m["from_email"]: m for m in metrics}
        _health_cache["data"] = result
        _health_cache["time"] = now
        return result
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
        print(f"[health] Timeout/connection error fetching health metrics: {e}")
        return _health_cache["data"] or {}


def get_warmup_start_dates():
    """Read warmup start dates from client configs in Supabase."""
    now = time.time()
    if _warmup_dates_cache["data"] is not None and now - _warmup_dates_cache["time"] < 120:
        return _warmup_dates_cache["data"]
    dates = {}
    try:
        for c in store.load_all_client_configs():
            name = c.get("client_name", "")
            ws = c.get("infrastructure", {}).get("warmup_start_date", "")
            if name and ws:
                dates[name.lower()] = ws
    except Exception as e:
        print(f"WARN: Could not load client configs: {e}")
    _warmup_dates_cache["data"] = dates
    _warmup_dates_cache["time"] = now
    return dates


def parse_rate(value):
    """Parse a rate value that may be a string like '0.00%' or a float."""
    if value is None:
        return None
    s = str(value).strip().rstrip("%")
    try:
        return float(s)
    except (ValueError, TypeError):
        return None


def calculate_health_score(account, health_data, in_warmup_period=False):
    """Calculate health score (0-100) for an inbox.

    During warmup (first 14 days): score = reputation only.
    After warmup: reputation (60%) + bounce rate (20%) + reply rate (20%).
    No-data defaults to 100 (new/unused accounts are healthy).
    Returns dict with score and list of flag reasons.
    """
    email = account.get("from_email", "")
    h = health_data.get(email, {})
    wd = account.get("warmup_details") or {}
    flags = []

    # Warmup reputation — primary replacement signal
    # 100pts at ≥99%, linear 0-100 across 95-99%, 0pts at ≤95%
    rep_raw = wd.get("warmup_reputation", "?")
    try:
        rep = float(rep_raw)
        if rep >= 99:
            rep_score = 100
        elif rep <= 95:
            rep_score = 0
            flags.append("reputation")
        else:
            rep_score = ((rep - 95) / 4) * 100
            flags.append("reputation")
    except (ValueError, TypeError):
        rep_score = 100  # no data = healthy

    total_sent = h.get("sent", 0) or 0
    if in_warmup_period or total_sent < 100:
        score = round(rep_score)
        return {"score": score, "flags": flags}

    # Bounce rate: ≤1% = 100, 1-3% = linear, ≥3% = 0 + flag
    br = parse_rate(h.get("bounce_rate"))
    if br is not None:
        if br <= 1:
            bounce_score = 100
        elif br >= 3:
            bounce_score = 0
            flags.append("bounce")
        else:
            bounce_score = ((3 - br) / 2) * 100
    else:
        bounce_score = 100

    # Reply rate: ≥2% = 100, 0.5-2% = linear, ≤0.5% = 0 + flag
    rr = parse_rate(h.get("reply_rate"))
    if rr is not None:
        if rr >= 2:
            reply_score = 100
        elif rr <= 0.5:
            reply_score = 0
            flags.append("reply")
        else:
            reply_score = ((rr - 0.5) / 1.5) * 100
    else:
        reply_score = 100

    score = round(rep_score * 0.60 + bounce_score * 0.20 + reply_score * 0.20)

    return {"score": score, "flags": flags}


def group_accounts_by_domain(accounts_with_scores):
    """Group accounts by domain. If ANY account on a domain is flagged,
    mark ALL accounts on that domain as flagged (domain-level rollup)."""
    by_domain = {}
    for acc in accounts_with_scores:
        domain = acc["email"].split("@")[-1] if "@" in acc["email"] else ""
        if domain not in by_domain:
            by_domain[domain] = []
        by_domain[domain].append(acc)

    for domain, accs in by_domain.items():
        domain_has_flags = any(a["health_flags"] for a in accs)
        for a in accs:
            a["domain_flagged"] = domain_has_flags

    return by_domain
