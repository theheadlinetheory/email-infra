"""Overview routes: dashboard data, sync, health history."""

import os
from flask import Blueprint, request, jsonify, make_response
from api.helpers import _check_auth, _get_cache, _cors

overview_bp = Blueprint("overview", __name__)


@overview_bp.route("/api/crm-clients")
def crm_clients():
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import requests as _req
        crm_url = os.environ.get("CRM_SUPABASE_URL", "").strip()
        crm_key = os.environ.get("CRM_SUPABASE_KEY", "").strip()
        if not crm_url or not crm_key:
            return _cors(jsonify({"clients": []}))
        r = _req.get(f"{crm_url}/rest/v1/clients?select=name,client_standing",
                      headers={"apikey": crm_key, "Authorization": f"Bearer {crm_key}"}, timeout=10)
        names = sorted(set(c["name"].strip() for c in r.json() if c.get("name"))) if r.status_code == 200 else []
        return _cors(jsonify({"clients": names}))
    except Exception:
        return _cors(jsonify({"clients": []}))


@overview_bp.route("/api/overview")
def overview():
    if not _check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data, ts = _get_cache("overview_v2")
    if data and data.get("clients"):
        data["_cached"] = True
        data["_synced_at"] = ts
        try:
            import re
            import requests as _req
            crm_url = os.environ.get("CRM_SUPABASE_URL", "").strip()
            crm_key = os.environ.get("CRM_SUPABASE_KEY", "").strip()
            if crm_url and crm_key:
                r = _req.get(f"{crm_url}/rest/v1/clients?select=name,client_standing",
                              headers={"apikey": crm_key, "Authorization": f"Bearer {crm_key}"}, timeout=5)
                if r.status_code == 200:
                    crm_names = [c["name"].strip() for c in r.json() if c.get("name")]
                    def _norm(name):
                        n = name.lower().strip()
                        prev = ''
                        while prev != n:
                            prev = n
                            n = re.sub(r'\s+(group|llc|inc\.?|construction|landscaping|lawn\s*care|hvac|'
                                       r'land\s*care|scapes|landscape|heating\s*&?\s*air.*|'
                                       r'lawn\s*solutions|land\s*solutions|&\s*design|conditioning)\s*$',
                                       '', n, flags=re.IGNORECASE)
                            n = re.sub(r'[,.\s&]+$', '', n).strip()
                        return re.sub(r'\s+', ' ', n)
                    crm_by_norm = {_norm(cn): cn for cn in crm_names}
                    matched_norms = set()
                    for c in data["clients"]:
                        normed = _norm(c["name"])
                        if normed in crm_by_norm:
                            c["name"] = crm_by_norm[normed]
                            matched_norms.add(normed)
                    for cn in crm_names:
                        if _norm(cn) not in matched_norms:
                            data["clients"].append({
                                "name": cn, "accounts": 0, "group_a_count": 0, "group_b_count": 0,
                                "group_a": None, "group_b": None, "in_campaign": 0, "smtp_failures": 0,
                                "total_domains": 0, "avg_bounce_rate": None, "avg_reply_rate": None,
                                "daily_capacity": 0, "total_sent": 0, "daily_sent": 0,
                                "campaigns": [], "account_details": [], "crm_only": True,
                            })
                    data["crm_clients"] = crm_names
        except Exception:
            pass
        return _cors(jsonify(data))
    return _cors(jsonify({"loading": True, "clients": [], "total_accounts": 0}))


@overview_bp.route("/api/health-history")
def health_history():
    if not _check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    history, _ = _get_cache("health_history")
    return _cors(jsonify(history or []))


@overview_bp.route("/api/sync", methods=["POST", "OPTIONS"])
def trigger_sync():
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    import db as store
    import time as _time
    store._CACHE_WRITE_ENABLED = True

    def progress_cb(pct, msg):
        try:
            store.cache_set("sync_progress", {
                "pct": pct, "msg": msg, "ts": _time.time(), "status": "running"
            })
        except Exception:
            pass

    store.cache_set("sync_progress", {"pct": 0, "msg": "Starting sync...", "ts": _time.time(), "status": "running"})
    try:
        import sync
        sync.store._CACHE_WRITE_ENABLED = True
        ok = sync.sync(progress_cb=progress_cb)
        status = "done" if ok else "error"
        msg = "Sync complete" if ok else "Sync aborted (insufficient data)"
        store.cache_set("sync_progress", {"pct": 100 if ok else 0, "msg": msg, "ts": _time.time(), "status": status})
        if ok:
            return _cors(jsonify({"ok": True, "message": msg}))
        return _cors(jsonify({"ok": False, "message": msg})), 500
    except Exception as e:
        store.cache_set("sync_progress", {"pct": 0, "msg": str(e), "ts": _time.time(), "status": "error"})
        return _cors(jsonify({"error": str(e)})), 500


@overview_bp.route("/api/refresh-stats", methods=["POST", "OPTIONS"])
def refresh_stats():
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    import db as store
    store._CACHE_WRITE_ENABLED = True
    try:
        import sync
        import time as _time
        import requests as req
        from datetime import date
        today_str = date.today().isoformat()
        health_today = sync.fetch_health_metrics(start_date=today_str, end_date=today_str)
        data, _ = store.cache_get("overview_v2")
        if data and health_today:
            for group_list_key in ("clients", "acquisition_groups", "generic_groups", "aging_groups"):
                for g in data.get(group_list_key, []):
                    emails = [a["email"] for a in g.get("account_details", []) if a.get("email")]
                    ds = sum(health_today.get(e, {}).get("sent", 0) for e in emails)
                    g["daily_sent"] = ds
                    if g.get("group_a") and g["group_a"].get("account_details"):
                        ea = [a["email"] for a in g["group_a"]["account_details"] if a.get("email")]
                        g["group_a"]["daily_sent"] = sum(health_today.get(e, {}).get("sent", 0) for e in ea)
                    if g.get("group_b") and g["group_b"].get("account_details"):
                        eb = [a["email"] for a in g["group_b"]["account_details"] if a.get("email")]
                        g["group_b"]["daily_sent"] = sum(health_today.get(e, {}).get("sent", 0) for e in eb)

            # --- Refresh campaign stats + group assignments ---
            _refresh_campaigns(data, req, _time)

            # --- Recalculate warmup days for generic groups ---
            _refresh_warmup_days(data)

            store.cache_patch("overview_v2", data)
        return _cors(jsonify({"ok": True, "accounts": len(health_today)}))
    except Exception as e:
        return _cors(jsonify({"error": str(e)})), 500


@overview_bp.route("/api/sync-progress")
def sync_progress():
    if not _check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data, _ = _get_cache("sync_progress")
    return _cors(jsonify(data or {"status": "idle", "pct": 0, "msg": ""}))


def _refresh_warmup_days(data):
    """Recalculate warmup_days for all generic groups that have a warmup_start date."""
    from datetime import date
    today = date.today()
    for g in (data.get("generic_groups") or []):
        ws = g.get("warmup_start")
        if ws:
            try:
                start = date.fromisoformat(ws)
                g["warmup_days"] = (today - start).days
            except Exception:
                pass


def _refresh_campaigns(data, req, _time):
    """Refresh campaign stats and group-campaign assignments in the overview cache."""
    SMARTLEAD_API = "https://server.smartlead.ai/api/v1"
    SMARTLEAD_KEY = os.environ.get("SMARTLEAD_API_KEY", "")

    try:
        r = req.get(f"{SMARTLEAD_API}/campaigns?api_key={SMARTLEAD_KEY}", timeout=30)
        if r.status_code == 429:
            _time.sleep(10)
            r = req.get(f"{SMARTLEAD_API}/campaigns?api_key={SMARTLEAD_KEY}", timeout=30)
        if r.status_code != 200:
            return
        all_campaigns = r.json() if r.text.strip() else []
        active_acq = [c for c in all_campaigns if c.get("status") == "ACTIVE"
                      and "acquisition" in c.get("name", "").lower()
                      and "subsequence" not in c.get("name", "").lower()]
    except Exception:
        return

    # Build email → campaign list mapping from active campaigns
    email_to_camps = {}
    stats_updates = {}

    for camp in active_acq:
        cid = camp["id"]
        try:
            # Fetch campaign email accounts
            ar = req.get(f"{SMARTLEAD_API}/campaigns/{cid}/email-accounts?api_key={SMARTLEAD_KEY}", timeout=10)
            acct_emails = []
            if ar.status_code == 200:
                acct_emails = [a.get("from_email", "") for a in ar.json() if a.get("from_email")]
            elif ar.status_code == 429:
                _time.sleep(5)
                ar = req.get(f"{SMARTLEAD_API}/campaigns/{cid}/email-accounts?api_key={SMARTLEAD_KEY}", timeout=10)
                if ar.status_code == 200:
                    acct_emails = [a.get("from_email", "") for a in ar.json() if a.get("from_email")]

            camp_info = {"id": cid, "name": camp["name"], "status": "ACTIVE", "accounts": len(acct_emails)}
            for em in acct_emails:
                email_to_camps.setdefault(em, []).append(camp_info)

            # Fetch campaign analytics — matches SmartLead's own completion: sent / total
            cr = req.get(f"{SMARTLEAD_API}/campaigns/{cid}/analytics?api_key={SMARTLEAD_KEY}", timeout=10)
            if cr.status_code == 200:
                ad = cr.json()
                sent_count = int(ad.get("sent_count", 0))
                total_count = int(ad.get("total_count", 0))
                unique_sent = int(ad.get("unique_sent_count", 0))
                stat = {
                    "id": cid, "name": camp["name"], "status": "ACTIVE",
                    "accounts": len(acct_emails),
                    "total_sent": sent_count,
                    "total_opened": int(ad.get("unique_open_count", 0)),
                    "total_replied": int(ad.get("reply_count", 0)),
                    "total_bounced": int(ad.get("bounce_count", 0)),
                    "total_leads": total_count,
                    "completed": unique_sent,
                    "remaining": total_count - unique_sent,
                }
                stats_updates[cid] = stat
        except Exception:
            pass
        _time.sleep(0.2)

    # Update acq_campaign_stats with fresh data for active campaigns
    existing_stats = data.get("acq_campaign_stats") or []
    for i, s in enumerate(existing_stats):
        if s["id"] in stats_updates:
            existing_stats[i] = stats_updates[s["id"]]
    # Add any new campaigns not in the existing list
    existing_ids = {s["id"] for s in existing_stats}
    for cid, stat in stats_updates.items():
        if cid not in existing_ids:
            existing_stats.append(stat)
    data["acq_campaign_stats"] = existing_stats

    # Auto-pause campaigns that are done (>=95% and <=5 leads remaining)
    for cid, stat in stats_updates.items():
        total_emails = stat.get("total_leads", 0)
        sent = stat.get("completed", 0)
        remaining = stat.get("remaining", 0)
        if total_emails > 0 and remaining <= 5 and sent / total_emails >= 0.95:
            try:
                pr = req.post(f"{SMARTLEAD_API}/campaigns/{cid}/status?api_key={SMARTLEAD_KEY}",
                              json={"status": "PAUSED"}, timeout=10)
                if pr.status_code == 200:
                    stat["status"] = "PAUSED"
                    stat["_auto_paused"] = True
            except Exception:
                pass

    # Update group campaigns from live email→campaign mapping
    for section in ("acquisition_groups", "generic_groups"):
        for g in (data.get(section) or []):
            group_emails = [a["email"] for a in g.get("account_details", []) if a.get("email")]
            seen = {}
            for em in group_emails:
                for camp_info in email_to_camps.get(em, []):
                    seen[camp_info["id"]] = camp_info
            g["campaigns"] = sorted(seen.values(), key=lambda c: c["name"])
