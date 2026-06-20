"""Domains routes: subscriptions, renewals, inventory, registrar sync, auto-renew."""

import os
from flask import Blueprint, request, jsonify, make_response
from api.helpers import _check_auth, _cors
from clients.registrars import (
    list_domains as registrar_list_domains,
    set_auto_renew as registrar_set_auto_renew,
)

domains_bp = Blueprint("domains", __name__)


def _porkbun_list():
    return registrar_list_domains("porkbun")


def _spaceship_list():
    return registrar_list_domains("spaceship")


def _porkbun_set_ar(domain, enabled):
    return registrar_set_auto_renew("porkbun", domain, enabled)


def _spaceship_set_ar(domain, enabled):
    return registrar_set_auto_renew("spaceship", domain, enabled)


@domains_bp.route("/api/subscriptions")
def subscriptions():
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    import requests as req
    from datetime import datetime, timezone
    zm_key = os.environ.get("ZAPMAIL_API_KEY", "").strip()
    if not zm_key:
        return _cors(jsonify({"error": "ZAPMAIL_API_KEY not configured"})), 500
    headers = {"Content-Type": "application/json", "x-auth-zapmail": zm_key, "x-service-provider": "GOOGLE"}
    try:
        r = req.get("https://api.zapmail.ai/api/v2/subscriptions", headers=headers, timeout=15)
        raw = r.json()
    except Exception as e:
        return _cors(jsonify({"error": str(e)})), 502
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
    return _cors(jsonify({
        "subscriptions": result,
        "total_monthly": total_monthly,
        "total_mailboxes": total_mailboxes,
        "action_needed_count": action_needed_count,
    }))


@domains_bp.route("/api/domain-renewals")
def domain_renewals():
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    import db as store
    cached, updated_at = store.cache_get("domain_renewals")
    if cached:
        return _cors(jsonify(cached))
    return _cors(jsonify({"domain_renewals": {}}))


@domains_bp.route("/api/domains/inventory")
def domains_inventory():
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import db as store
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
        return _cors(jsonify({"domains": all_domains, "summary": summary}))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@domains_bp.route("/api/domains/sync-registrar", methods=["POST", "OPTIONS"])
def domains_sync_one_registrar():
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import db as store
        body = request.get_json(silent=True) or {}
        registrar = body.get("registrar", "")
        if registrar == "porkbun":
            domains = _porkbun_list()
        elif registrar == "spaceship":
            domains = _spaceship_list()
        else:
            return _cors(jsonify({"error": f"Unknown registrar: {registrar}"})), 400
        updated = 0
        for rd in domains:
            domain_name = rd.get("domain", "").strip().lower()
            if not domain_name:
                continue
            fields = {}
            if rd.get("expires"):
                fields["expires_at"] = rd["expires"]
            fields["auto_renew"] = rd.get("auto_renew", False)
            store.update_domain(domain_name, **fields)
            updated += 1
        return _cors(jsonify({"registrar": registrar, "fetched": len(domains), "updated": updated}))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@domains_bp.route("/api/domains/auto-renew", methods=["POST", "OPTIONS"])
def domains_set_auto_renew():
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import db as store
        body = request.get_json(silent=True) or {}
        domains_list = body.get("domains", [])
        enabled = body.get("enabled", False)
        if not domains_list:
            return _cors(jsonify({"error": "No domains specified"})), 400
        all_db_domains = {d["domain"]: d for d in store.get_all_domains()}
        results = []
        for domain_name in domains_list:
            domain_name = domain_name.strip().lower()
            db_rec = all_db_domains.get(domain_name)
            if not db_rec:
                results.append({"domain": domain_name, "success": False, "message": "Not found in DB"})
                continue
            provider = db_rec.get("provider", "")
            if provider == "porkbun":
                res = _porkbun_set_ar(domain_name, enabled)
            elif provider == "spaceship":
                res = _spaceship_set_ar(domain_name, enabled)
            else:
                results.append({"domain": domain_name, "success": False, "message": f"Unknown provider: {provider}"})
                continue
            if res.get("success"):
                store.update_domain(domain_name, auto_renew=enabled)
            results.append({"domain": domain_name, **res})
        succeeded = sum(1 for r in results if r.get("success"))
        return _cors(jsonify({"results": results, "succeeded": succeeded, "total": len(results)}))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500
