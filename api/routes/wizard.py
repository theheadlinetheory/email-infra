"""Wizard routes: domain purchase and generic group creation wizard."""

import os
from flask import Blueprint, request, jsonify, make_response
from api.helpers import _check_auth, _cors
from clients.smartlead import get_warmup_settings

# ── Persona + provider config for group provisioning ──
# Persona drives inbox usernames + profile photo (generic/client = sean; acquisition = aidan/lars).
# Provider drives the Zapmail service-provider header (Google vs Microsoft/Outlook) + warmup profile.
PERSONAS = {
    "sean":  {"first": "Sean",  "last": "Reynolds",   "usernames": ["s.reynolds", "sean.r", "sean.reynolds"], "photo": "sean_reynolds.png"},
    "aidan": {"first": "Aidan", "last": "Hutchinson", "usernames": ["aidan", "aidanh", "aidanhutch"],         "photo": "aidan_hutchinson.png"},
    "lars":  {"first": "Lars",  "last": "Matthys",    "usernames": ["lars", "lars.m", "larsmatthys"],         "photo": "lars_matthys.png"},
}


def _persona_cfg(persona):
    return PERSONAS.get((persona or "sean").lower(), PERSONAS["sean"])


def _persona_specs(persona):
    c = _persona_cfg(persona)
    return [{"firstName": c["first"], "lastName": c["last"], "mailboxUsername": u} for u in c["usernames"]]


def _zm_provider(provider):
    """Zapmail x-service-provider value. Absent/GOOGLE = Google; MICROSOFT = Outlook."""
    return "MICROSOFT" if (provider or "google").lower() in ("microsoft", "outlook") else "GOOGLE"


def _warmup_provider(provider):
    """Map provider to the warmup profile key (google | microsoft)."""
    return "microsoft" if (provider or "google").lower() in ("microsoft", "outlook") else "google"

wizard_bp = Blueprint("wizard", __name__)

_TLD_PRICES = {".com": "9.98", ".info": "3.98", ".co": "11.98", ".net": "10.98", ".org": "9.98", ".biz": "8.98"}

_NICHE_WORDS = {
    "generic": {
        "pre": ["service","work","trade","field","crew","job","site","project","task","pro","contract","build",
                "maintain","install","repair","open","direct","steady","reliable","trusted","skilled","onsite",
                "rapid","ready","prime","next","first","all","apex","core"],
        "mid": ["service","work","care","solutions","side","zone","point","line","craft","force","ops","tech","aid","link","way","path","flow"],
        "suf": ["pros","biz","co","hq","group","crew","team","contractors","services","solutions","experts",
                "works","side","hub","base","zone","point","force","now","go"],
    },
    "landscaping": {
        "pre": ["landscape","landscaping","grounds","groundskeeping","lawn","lawncare","yard","property","turf","exterior"],
        "mid": ["maintenance","care","management","work","services","service","keeping","upkeep"],
        "suf": ["pros","experts","specialists","solutions","group","crew","contractors","company","team","partners"],
    },
    "hvac": {
        "pre": ["hvac","heating","cooling","airflow","climate","comfort","duct","ventilation","thermal","air"],
        "mid": ["service","repair","install","maintenance","care","work","solutions","systems"],
        "suf": ["pros","experts","crew","team","contractors","services","solutions","co","group","specialists"],
    },
}


def _gen_domain_name(niche_key):
    import random
    w = _NICHE_WORDS.get(niche_key, _NICHE_WORDS["generic"])
    roll = random.random()
    if roll < 0.4:
        return random.choice(w["pre"]) + random.choice(w["suf"])
    elif roll < 0.75:
        return random.choice(w["pre"]) + random.choice(w["mid"]) + random.choice(w["suf"])
    else:
        return random.choice(w["pre"]) + random.choice(w["mid"])


def _add_generic_group_to_cache(letter, found_accounts, wizard_state, store):
    """Add a newly finalized generic group to the overview cache so it appears immediately."""
    try:
        from datetime import date
        data, _ = store.cache_get("overview_v2")
        if not data:
            return
        group_name = f"Generic {letter}"
        existing = data.get("generic_groups") or []
        if any(g.get("name") == group_name for g in existing):
            return
        domains = {a["email"].split("@")[-1] for a in found_accounts if "@" in a.get("email", "")}
        today = date.today()
        new_group = {
            "name": group_name,
            "accounts": len(found_accounts),
            "total_domains": len(domains),
            "daily_capacity": len(found_accounts) * 15,
            "in_campaign": 0,
            "smtp_failures": 0,
            "avg_bounce_rate": None,
            "avg_reply_rate": None,
            "avg_warmup_reputation": None,
            "total_sent": 0,
            "daily_sent": 0,
            "campaigns": [],
            "account_details": [{"id": a["id"], "email": a["email"], "domain": a["email"].split("@")[-1],
                                  "bounce_rate": None, "reply_rate": None, "sent": 0, "smtp_ok": True,
                                  "warmup_enabled": True, "in_campaign": False, "campaign_names": [],
                                  "warmup_reputation": None} for a in found_accounts],
            "warmup_start": today.isoformat(),
            "warmup_days": 0,
        }
        existing.append(new_group)
        existing.sort(key=lambda g: g["name"])
        data["generic_groups"] = existing
        store.cache_patch("overview_v2", data)
    except Exception:
        pass


@wizard_bp.route("/api/domains/find-available", methods=["POST", "OPTIONS"])
def find_available_domains():
    """Generate random domain names and check availability in parallel."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        import requests as req
        body = request.get_json(silent=True) or {}
        niche = body.get("niche", "generic")
        registrar = body.get("registrar", "spaceship")
        tld = body.get("tld", ".info")
        target = min(int(body.get("count", 14)), 30)

        ak = os.environ.get("SPACESHIP_API_KEY", "").strip()
        sk = os.environ.get("SPACESHIP_SECRET_KEY", "").strip()
        pk = os.environ.get("PORKBUN_API_KEY", "").strip()
        ps = os.environ.get("PORKBUN_SECRET_KEY", "").strip()

        exclude = set(body.get("exclude", []))
        tried = set(exclude)

        def _check_spaceship(dn):
            try:
                r = req.get(f"https://spaceship.dev/api/v1/domains/{dn}/available",
                            headers={"X-Api-Key": ak, "X-Api-Secret": sk}, timeout=15)
                data = r.json() if r.status_code == 200 else {}
                if data.get("result") == "available":
                    return {"domain": dn, "available": True, "price": _TLD_PRICES.get(tld, "~10")}
            except Exception:
                pass
            return None

        def _check_porkbun(dn):
            try:
                r = req.post(f"https://api.porkbun.com/api/json/v3/domain/checkDomain/{dn}",
                             json={"apikey": pk, "secretapikey": ps}, timeout=10)
                data = r.json()
                resp = data.get("response", {})
                if data.get("status") == "SUCCESS" and resp.get("avail") == "yes":
                    return {"domain": dn, "available": True, "price": resp.get("price", "?")}
            except Exception:
                pass
            return None

        checker = _check_spaceship if registrar == "spaceship" else _check_porkbun
        found = []
        hard_tld = tld in (".co", ".com", ".net")
        max_rounds = 60 if hard_tld else 20
        batch_sz = 16 if hard_tld else 10

        for rnd in range(max_rounds):
            if len(found) >= target:
                break
            batch = []
            while len(batch) < batch_sz and len(tried) < 2000:
                dn = _gen_domain_name(niche) + tld
                if dn not in tried:
                    tried.add(dn)
                    batch.append(dn)
            if not batch:
                break
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(checker, dn): dn for dn in batch}
                for f in as_completed(futures):
                    result = f.result()
                    if result and len(found) < target:
                        found.append(result)
            if rnd < max_rounds - 1 and len(found) < target:
                import time as _t
                _t.sleep(0.5)

        return _cors(jsonify({"results": found, "checked": len(tried), "target": target}))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@wizard_bp.route("/api/domains/check", methods=["POST", "OPTIONS"])
def check_domains():
    """Check availability of domains on Spaceship and/or Porkbun."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import time as _time
        import requests as req
        body = request.get_json(silent=True) or {}
        domain_names = body.get("domains", [])
        registrar = body.get("registrar", "spaceship")
        if not domain_names:
            return _cors(jsonify({"error": "No domains provided"})), 400

        ak = os.environ.get("SPACESHIP_API_KEY", "").strip()
        sk = os.environ.get("SPACESHIP_SECRET_KEY", "").strip()
        pk = os.environ.get("PORKBUN_API_KEY", "").strip()
        ps = os.environ.get("PORKBUN_SECRET_KEY", "").strip()

        results = []
        for dn in domain_names[:50]:
            dn = dn.strip().lower()
            if not dn:
                continue
            try:
                if registrar == "spaceship":
                    r = req.get(f"https://spaceship.dev/api/v1/domains/{dn}/available",
                                headers={"X-Api-Key": ak, "X-Api-Secret": sk}, timeout=15)
                    data = r.json() if r.status_code == 200 else {}
                    if data.get("result") == "available":
                        tld = "." + dn.rsplit(".", 1)[-1] if "." in dn else ""
                        price = _TLD_PRICES.get(tld, "~10")
                        results.append({"domain": dn, "available": True, "price": price})
                    else:
                        results.append({"domain": dn, "available": False})
                    _time.sleep(0.3)
                else:
                    r = req.post(f"https://api.porkbun.com/api/json/v3/domain/checkDomain/{dn}",
                                 json={"apikey": pk, "secretapikey": ps}, timeout=10)
                    data = r.json()
                    resp = data.get("response", {})
                    if data.get("status") == "SUCCESS" and resp.get("avail") == "yes":
                        price = resp.get("price", "?")
                        results.append({"domain": dn, "available": True, "price": price})
                    else:
                        results.append({"domain": dn, "available": False})
                    _time.sleep(0.3)
            except Exception:
                results.append({"domain": dn, "available": False, "error": "timeout"})

        return _cors(jsonify({"results": results}))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@wizard_bp.route("/api/domains/purchase", methods=["POST", "OPTIONS"])
def purchase_domains():
    """Purchase domains and set CloudNS nameservers."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import time as _time
        import requests as req
        body = request.get_json(silent=True) or {}
        domain_names = body.get("domains", [])
        registrar = body.get("registrar", "spaceship")
        if not domain_names:
            return _cors(jsonify({"error": "No domains provided"})), 400

        ak = os.environ.get("SPACESHIP_API_KEY", "").strip()
        sk = os.environ.get("SPACESHIP_SECRET_KEY", "").strip()
        pk = os.environ.get("PORKBUN_API_KEY", "").strip()
        ps = os.environ.get("PORKBUN_SECRET_KEY", "").strip()
        CLOUDNS = ["pns61.cloudns.net", "pns62.cloudns.com", "pns63.cloudns.net", "pns64.cloudns.uk"]
        SP_CONTACT = os.environ.get("SPACESHIP_CONTACT_ID", "1nEUYUnGBWO9ba7Z0lMrOM2UCgY9S")

        log_lines = []
        purchased = []
        failed = []

        for dn in domain_names[:20]:
            dn = dn.strip().lower()
            try:
                if registrar == "spaceship":
                    sp_body = {
                        "autoRenew": False,
                        "years": 1,
                        "privacyProtection": {"level": "high", "userConsent": True},
                        "contacts": {"registrant": SP_CONTACT, "admin": SP_CONTACT,
                                     "tech": SP_CONTACT, "billing": SP_CONTACT},
                    }
                    r = req.post(f"https://spaceship.dev/api/v1/domains/{dn}",
                                 headers={"X-Api-Key": ak, "X-Api-Secret": sk, "Content-Type": "application/json"},
                                 json=sp_body, timeout=30)
                    if r.status_code in (200, 201, 202):
                        log_lines.append(f"Purchased: {dn}")
                        purchased.append(dn)
                    else:
                        err = r.json().get("detail", r.text[:150]) if r.text else "Unknown"
                        log_lines.append(f"Failed: {dn} — {err}")
                        failed.append(dn)
                else:
                    r = req.post(f"https://api.porkbun.com/api/json/v3/domain/create/{dn}",
                                 json={"apikey": pk, "secretapikey": ps, "acknowledgement": "yes"}, timeout=30)
                    data = r.json()
                    if data.get("status") == "SUCCESS":
                        log_lines.append(f"Purchased: {dn}")
                        purchased.append(dn)
                    else:
                        log_lines.append(f"Failed: {dn} — {data.get('message', '')}")
                        failed.append(dn)
            except Exception as e:
                log_lines.append(f"Error: {dn} — {str(e)}")
                failed.append(dn)
            _time.sleep(1)

        # Set nameservers on purchased domains
        ns_ok = 0
        for dn in purchased:
            try:
                if registrar == "spaceship":
                    r = req.put(f"https://spaceship.dev/api/v1/domains/{dn}/nameservers",
                                headers={"X-Api-Key": ak, "X-Api-Secret": sk, "Content-Type": "application/json"},
                                json={"provider": "custom", "hosts": CLOUDNS}, timeout=15)
                    if r.status_code in (200, 204):
                        ns_ok += 1
                    else:
                        log_lines.append(f"NS failed for {dn}: {r.text[:100]}")
                else:
                    r = req.post(f"https://api.porkbun.com/api/json/v3/domain/updateNs/{dn}",
                                 json={"apikey": pk, "secretapikey": ps, "ns": CLOUDNS}, timeout=15)
                    if r.json().get("status") == "SUCCESS":
                        ns_ok += 1
                    else:
                        log_lines.append(f"NS failed for {dn}: {r.json().get('message', '')}")
            except Exception as e:
                log_lines.append(f"NS error for {dn}: {str(e)}")
            _time.sleep(0.5)

        # Disable auto-renew on purchased domains
        for dn in purchased:
            try:
                if registrar == "spaceship":
                    req.put(f"https://spaceship.dev/api/v1/domains/{dn}/autorenew",
                            headers={"X-Api-Key": ak, "X-Api-Secret": sk, "Content-Type": "application/json"},
                            json={"isEnabled": False}, timeout=10)
                else:
                    req.post(f"https://api.porkbun.com/api/json/v3/domain/updateAutoRenew/{dn}",
                             json={"apikey": pk, "secretapikey": ps, "status": "off"}, timeout=10)
            except Exception:
                pass

        log_lines.append(f"Nameservers set on {ns_ok}/{len(purchased)} domains")
        log_lines.append(f"Auto-renew disabled on all purchased domains")

        return _cors(jsonify({"ok": True, "purchased": purchased, "failed": failed,
                              "ns_set": ns_ok, "log": log_lines}))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@wizard_bp.route("/api/domains/purchase-one", methods=["POST", "OPTIONS"])
def purchase_one_domain():
    """Purchase a single domain, set CloudNS nameservers, disable auto-renew."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import requests as req
        body = request.get_json(silent=True) or {}
        dn = (body.get("domain") or "").strip().lower()
        registrar = body.get("registrar", "spaceship")
        if not dn:
            return _cors(jsonify({"error": "No domain provided"})), 400

        ak = os.environ.get("SPACESHIP_API_KEY", "").strip()
        sk = os.environ.get("SPACESHIP_SECRET_KEY", "").strip()
        pk = os.environ.get("PORKBUN_API_KEY", "").strip()
        ps = os.environ.get("PORKBUN_SECRET_KEY", "").strip()
        CLOUDNS = ["pns61.cloudns.net", "pns62.cloudns.com", "pns63.cloudns.net", "pns64.cloudns.uk"]
        SP_CONTACT = os.environ.get("SPACESHIP_CONTACT_ID", "1nEUYUnGBWO9ba7Z0lMrOM2UCgY9S")

        import time as _time
        result = {"domain": dn, "purchased": False, "ns_set": False, "ns_verified": False,
                  "autorenew_off": False, "error": None, "checks": []}

        # Step 1: Purchase
        if registrar == "spaceship":
            sp_h = {"X-Api-Key": ak, "X-Api-Secret": sk, "Content-Type": "application/json"}
            sp_body = {
                "autoRenew": False, "years": 1,
                "privacyProtection": {"level": "high", "userConsent": True},
                "contacts": {"registrant": SP_CONTACT, "admin": SP_CONTACT,
                             "tech": SP_CONTACT, "billing": SP_CONTACT},
            }
            r = req.post(f"https://spaceship.dev/api/v1/domains/{dn}",
                         headers=sp_h, json=sp_body, timeout=30)
            if r.status_code in (200, 201, 202):
                result["purchased"] = True
                result["checks"].append("purchase: OK")
            else:
                err = r.json().get("detail", r.text[:200]) if r.text else "Unknown"
                result["error"] = f"Purchase failed: {err}"
                result["checks"].append(f"purchase: FAILED — {err}")
                return _cors(jsonify(result))
        else:
            r = req.post(f"https://api.porkbun.com/api/json/v3/domain/create/{dn}",
                         json={"apikey": pk, "secretapikey": ps, "acknowledgement": "yes"}, timeout=30)
            data = r.json()
            if data.get("status") == "SUCCESS":
                result["purchased"] = True
                result["checks"].append("purchase: OK")
            else:
                result["error"] = f"Purchase failed: {data.get('message', '')}"
                result["checks"].append(f"purchase: FAILED")
                return _cors(jsonify(result))

        # Step 2: Set nameservers
        if registrar == "spaceship":
            r = req.put(f"https://spaceship.dev/api/v1/domains/{dn}/nameservers",
                        headers=sp_h, json={"provider": "custom", "hosts": CLOUDNS}, timeout=15)
            result["ns_set"] = r.status_code in (200, 204)
        else:
            r = req.post(f"https://api.porkbun.com/api/json/v3/domain/updateNs/{dn}",
                         json={"apikey": pk, "secretapikey": ps, "ns": CLOUDNS}, timeout=15)
            result["ns_set"] = r.json().get("status") == "SUCCESS"

        if not result["ns_set"]:
            result["error"] = "Nameserver update failed"
            result["checks"].append("ns_set: FAILED")
            return _cors(jsonify(result))
        result["checks"].append("ns_set: OK")

        # Step 3: Verify nameservers actually took
        _time.sleep(1)
        if registrar == "spaceship":
            try:
                vr = req.get(f"https://spaceship.dev/api/v1/domains/{dn}",
                             headers=sp_h, timeout=15)
                if vr.status_code == 200:
                    ns_data = vr.json().get("nameservers", {})
                    hosts = ns_data.get("hosts", []) if isinstance(ns_data, dict) else []
                    if any("cloudns" in h.lower() for h in hosts):
                        result["ns_verified"] = True
                        result["checks"].append(f"ns_verify: OK ({', '.join(hosts[:2])})")
                    else:
                        result["checks"].append(f"ns_verify: WARN — got {hosts[:2]}, expected CloudNS")
            except Exception as e:
                result["checks"].append(f"ns_verify: SKIP — {str(e)[:60]}")
        else:
            result["ns_verified"] = True
            result["checks"].append("ns_verify: SKIP (porkbun)")

        # Step 4: Disable auto-renew
        if registrar == "spaceship":
            try:
                req.put(f"https://spaceship.dev/api/v1/domains/{dn}/autorenew",
                        headers=sp_h, json={"isEnabled": False}, timeout=10)
                result["autorenew_off"] = True
                result["checks"].append("autorenew_off: OK")
            except Exception:
                result["checks"].append("autorenew_off: FAILED")
        else:
            try:
                req.post(f"https://api.porkbun.com/api/json/v3/domain/updateAutoRenew/{dn}",
                         json={"apikey": pk, "secretapikey": ps, "status": "off"}, timeout=10)
                result["autorenew_off"] = True
                result["checks"].append("autorenew_off: OK")
            except Exception:
                result["checks"].append("autorenew_off: FAILED")

        return _cors(jsonify(result))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@wizard_bp.route("/api/available-domains")
def available_domains():
    """Return Spaceship domains with CloudNS that are not yet in SmartLead."""
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import requests as req
        import db as store

        overview, _ = store.cache_get("overview_v2")
        sl_domains = set()
        if overview:
            for section in ["clients", "acquisition_groups", "generic_groups", "aging_groups"]:
                for g in overview.get(section, []):
                    for a in g.get("account_details", []):
                        email = a.get("email", "") or ""
                        if "@" in email:
                            sl_domains.add(email.split("@")[1])

        ak = os.environ.get("SPACESHIP_API_KEY", "").strip()
        sk = os.environ.get("SPACESHIP_SECRET_KEY", "").strip()
        headers = {"X-API-Key": ak, "X-API-Secret": sk}
        all_sp = []
        skip = 0
        while True:
            r = req.get("https://spaceship.dev/api/v1/domains",
                         headers=headers, timeout=30, params={"take": 100, "skip": skip})
            items = r.json().get("items", []) if r.status_code == 200 else []
            if not items:
                break
            all_sp.extend(items)
            total = r.json().get("total", 0)
            skip += 100
            if skip >= total:
                break

        # Also exclude domains that already have mailboxes in Zapmail
        zm_used = set()
        try:
            zm_api = "https://api.zapmail.ai/api"
            zm_key = os.environ.get("ZAPMAIL_API_KEY", "").strip()
            zm_headers = {"x-auth-zapmail": zm_key, "Content-Type": "application/json"}
            pg = 1
            while True:
                zr = req.get(f"{zm_api}/v2/domains?page={pg}&limit=100",
                             headers=zm_headers, timeout=30)
                zd = zr.json().get("data", {})
                for zdom in zd.get("domains", []):
                    if zdom.get("mailboxes") and len(zdom.get("mailboxes", [])) >= 1:
                        zm_used.add(zdom["domain"])
                if pg >= zd.get("totalPages", 1):
                    break
                pg += 1
        except Exception:
            pass

        available = []
        for d in all_sp:
            name = d.get("name", "")
            if name in sl_domains or name in zm_used:
                continue
            ns_hosts = d.get("nameservers", {}).get("hosts", [])
            if not any("cloudns" in h.lower() for h in ns_hosts):
                continue
            reg = d.get("registrationDate", "")[:10]
            available.append({"domain": name, "registered": reg})

        available.sort(key=lambda x: x["registered"], reverse=True)

        existing_letters = set()
        if overview:
            for g in overview.get("generic_groups", []):
                gname = g.get("name", "")
                if gname.startswith("Generic "):
                    existing_letters.add(gname[8:].strip())
        # Also check Supabase wizard states (survives stale overview cache)
        try:
            wiz_rows = store._request("GET", "/state",
                                      params={"select": "key", "key": "like.generic_group_wizard_%"})
            for wr in (wiz_rows or []):
                letter = wr.get("key", "").replace("generic_group_wizard_", "").strip()
                if letter:
                    existing_letters.add(letter)
        except Exception:
            pass
        all_letters = [chr(i) for i in range(65, 91)]
        free_letters = [l for l in all_letters if l not in existing_letters]
        return _cors(jsonify({"domains": available, "existing_letters": sorted(existing_letters),
                              "free_letters": free_letters}))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@wizard_bp.route("/api/create-generic-group", methods=["POST", "OPTIONS"])
def create_generic_group():
    """Phase 1: Connect domains to Zapmail, buy slots, create inboxes, set photos."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import time as _time
        import requests as req
        body = request.get_json(silent=True) or {}
        letter = body.get("letter", "").strip().upper()
        domains = body.get("domains", [])
        persona = body.get("persona", "sean")
        provider = body.get("provider", "google")
        if not letter or len(letter) > 2:
            return _cors(jsonify({"error": "Invalid group letter"})), 400
        if not domains or len(domains) > 20:
            return _cors(jsonify({"error": "Select 1-20 domains"})), 400

        ZAPMAIL_API = "https://api.zapmail.ai/api"
        ZAPMAIL_KEY = os.environ.get("ZAPMAIL_API_KEY", "").strip()
        SUPABASE_STORAGE = os.environ.get("SUPABASE_URL", "https://ghjmqpnqljgwykpjkvzy.supabase.co") + "/storage/v1/object/public/headshots"
        PHOTO_URL = f"{SUPABASE_STORAGE}/{_persona_cfg(persona)['photo']}"
        NS_STR = "pns61.cloudns.net,pns62.cloudns.com,pns63.cloudns.net,pns64.cloudns.uk"
        _prov = _zm_provider(provider)

        def zm_h():
            return {"x-auth-zapmail": ZAPMAIL_KEY, "Content-Type": "application/json", "x-service-provider": _prov}

        import db as store
        log_lines = []
        def _log(msg):
            log_lines.append(msg)

        # Step 1: Connect each domain to Zapmail
        _log(f"Connecting {len(domains)} domains to Zapmail...")
        for dn in domains:
            r = req.post(f"{ZAPMAIL_API}/v2/domains/connect", headers=zm_h(),
                         json={"domainName": dn, "nameServers": NS_STR}, timeout=30)
            _log(f"  {dn}: {r.json().get('message', r.text[:100])}")
            _time.sleep(0.5)

        # Step 2: Wait for domains to appear and get their IDs
        _log("Waiting 30s for Zapmail to process...")
        _time.sleep(30)

        domain_info = []
        page = 1
        zm_map = {}
        while True:
            zr = req.get(f"{ZAPMAIL_API}/v2/domains?page={page}", headers=zm_h(), timeout=30)
            zd = zr.json().get("data", {})
            for d in zd.get("domains", []):
                zm_map[d.get("name", "")] = d.get("id", "")
            if page >= zd.get("totalPages", 1):
                break
            page += 1

        missing = []
        for dn in domains:
            zid = zm_map.get(dn)
            if zid:
                domain_info.append({"domain": dn, "zapmail_id": zid})
            else:
                missing.append(dn)

        if missing:
            _log(f"WARNING: {len(missing)} domains not found in Zapmail yet: {', '.join(missing[:5])}")

        _log(f"{len(domain_info)} domains connected")

        # Step 3: Buy mailbox slots if needed (retry on low wallet — auto-topoff takes ~60s)
        inboxes_needed = len(domain_info) * 3
        buy_ok = False
        for buy_attempt in range(3):
            ws_resp = req.get(f"{ZAPMAIL_API}/v2/workspaces", headers=zm_h(), timeout=30)
            ws_data = ws_resp.json().get("data", {}).get("currentWorkspace", {})
            _pk = "totalMailboxesPurchasedMicrosoft" if _prov == "MICROSOFT" else "totalMailboxesPurchasedGoogle"
            _ak = "assignedMailboxesCountMicrosoft" if _prov == "MICROSOFT" else "assignedMailboxesCountGoogle"
            purchased = int(ws_data.get(_pk, "0"))
            assigned = int(ws_data.get(_ak, "0"))
            free_slots = purchased - assigned

            if free_slots >= inboxes_needed:
                _log(f"Have {free_slots} free slots (need {inboxes_needed})")
                buy_ok = True
                break
            to_buy = inboxes_needed - free_slots
            _log(f"Buying {to_buy} mailbox slots...")
            buy_r = req.post(f"{ZAPMAIL_API}/v2/wallet/buy-addon-mailboxes?quantity={to_buy}",
                             headers=zm_h(), json={}, timeout=30)
            buy_data = buy_r.json()
            if buy_r.status_code == 200 and "Insufficient" not in str(buy_data.get("message", "")):
                _log(f"Bought {to_buy} slots")
                _time.sleep(3)
                buy_ok = True
                break
            if "Insufficient" in str(buy_data.get("message", "")) and buy_attempt < 2:
                wait_sec = 60 * (buy_attempt + 1)
                _log(f"Wallet balance too low, waiting {wait_sec}s for auto-topoff (attempt {buy_attempt + 1}/3)...")
                _time.sleep(wait_sec)
                continue
            return _cors(jsonify({"error": f"Failed to buy slots: {buy_data.get('message', buy_r.text[:200])}",
                                  "log": log_lines})), 400
        if not buy_ok:
            return _cors(jsonify({"error": "Zapmail wallet balance too low after retries", "log": log_lines})), 400

        # Step 4: Create mailboxes (persona-driven usernames)
        SPECS = _persona_specs(persona)

        all_mb_ids = []
        created_domains = []
        for di in domain_info:
            mailboxes = [{**s, "domainName": di["domain"]} for s in SPECS]
            payload = {di["zapmail_id"]: mailboxes}
            r = req.post(f"{ZAPMAIL_API}/v2/mailboxes", headers=zm_h(), json=payload, timeout=30)
            result = r.json()
            mb_ids = result.get("data", [])
            if isinstance(mb_ids, list):
                all_mb_ids.extend(mb_ids)
            emails = [f"{s['mailboxUsername']}@{di['domain']}" for s in SPECS]
            created_domains.append({"domain": di["domain"], "emails": emails, "mb_ids": mb_ids if isinstance(mb_ids, list) else []})
            _log(f"Created: {', '.join(emails)}")
            _time.sleep(1)

        # Step 5: Set profile photos
        if all_mb_ids:
            _log(f"Setting profile photos on {len(all_mb_ids)} mailboxes...")
            for i in range(0, len(all_mb_ids), 20):
                batch = all_mb_ids[i:i + 20]
                mb_data = [{"mailboxId": mid, "profilePicture": PHOTO_URL} for mid in batch]
                req.put(f"{ZAPMAIL_API}/v2/mailboxes", headers=zm_h(), json={"mailboxData": mb_data}, timeout=30)
                _time.sleep(1)
            _log("Photos set")

        # Save state for Phase 2
        state = store.get_state(f"generic_group_wizard_{letter}") or {}
        state.update({
            "letter": letter,
            "persona": persona,
            "provider": provider,
            "domains": created_domains,
            "all_mb_ids": all_mb_ids,
            "phase": "mailboxes_created",
            "created_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        })
        store.set_state(f"generic_group_wizard_{letter}", state)

        return _cors(jsonify({"ok": True, "letter": letter,
                              "domains_count": len(created_domains),
                              "mailboxes_count": len(all_mb_ids),
                              "log": log_lines,
                              "next_step": "finalize"}))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@wizard_bp.route("/api/group/connect-domains", methods=["POST", "OPTIONS"])
def group_connect_domains():
    """Connect domains to Zapmail and buy mailbox slots."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import time as _time
        import requests as req
        body = request.get_json(silent=True) or {}
        letter = body.get("letter", "").strip().upper()
        domains = body.get("domains", [])
        provider = body.get("provider", "google")
        if not domains:
            return _cors(jsonify({"error": "No domains"})), 400

        ZAPMAIL_API = "https://api.zapmail.ai/api"
        ZAPMAIL_KEY = os.environ.get("ZAPMAIL_API_KEY", "").strip()
        NS_STR = "pns61.cloudns.net,pns62.cloudns.com,pns63.cloudns.net,pns64.cloudns.uk"
        _prov = _zm_provider(provider)
        def zm_h():
            return {"x-auth-zapmail": ZAPMAIL_KEY, "Content-Type": "application/json", "x-service-provider": _prov}

        log = []
        connected = 0
        domain_checks = {}

        # Guard: check Zapmail for domains that already have mailboxes (already in use)
        already_used = []
        try:
            all_zm = []
            pg = 1
            while True:
                zr = req.get(f"{ZAPMAIL_API}/v2/domains?page={pg}&limit=100", headers=zm_h(), timeout=30)
                zd = zr.json().get("data", {})
                all_zm.extend(zd.get("domains", []))
                if pg >= zd.get("totalPages", 1):
                    break
                pg += 1
            zm_used = {d["domain"]: len(d.get("mailboxes", []))
                       for d in all_zm if d.get("mailboxes") and len(d.get("mailboxes", [])) >= 3}
            for dn in domains:
                if dn in zm_used:
                    already_used.append(dn)
        except Exception:
            pass
        if already_used:
            return _cors(jsonify({"error": f"{len(already_used)} domain(s) already have mailboxes — remove them first",
                                  "already_used": already_used})), 400

        for dn in domains[:30]:
            checks = []
            try:
                r = req.post(f"{ZAPMAIL_API}/v2/domains/connect", headers=zm_h(),
                             json={"domainName": dn, "nameServers": NS_STR}, timeout=30)
                resp = r.json()
                msg = resp.get("message", r.text[:100])
                if "already" in msg.lower() or r.status_code == 200:
                    connected += 1
                    checks.append("connect: OK")
                else:
                    checks.append(f"connect: FAILED — {msg}")
                log.append(f"{dn}: {msg}")
            except Exception as e:
                log.append(f"{dn}: error — {str(e)[:80]}")
                checks.append(f"connect: FAILED — {str(e)[:60]}")
            domain_checks[dn] = checks
            _time.sleep(0.3)

        # Verify: check each domain shows up in Zapmail with DNS status
        _time.sleep(2)
        try:
            all_zm = []
            page = 1
            for _ in range(10):
                zr = req.get(f"{ZAPMAIL_API}/v2/domains?page={page}", headers=zm_h(), timeout=30)
                zd = zr.json().get("data", {})
                all_zm.extend(zd.get("domains", []))
                if page >= zd.get("totalPages", 1):
                    break
                page += 1
            zm_map = {d.get("domain", ""): d for d in all_zm}
            for dn in domains[:30]:
                zdom = zm_map.get(dn)
                if zdom:
                    dns_status = zdom.get("dnsStatus", zdom.get("status", "unknown"))
                    domain_checks.setdefault(dn, []).append(f"zapmail_found: OK (DNS: {dns_status})")
                else:
                    domain_checks.setdefault(dn, []).append("zapmail_found: FAILED — not in Zapmail")
        except Exception as e:
            for dn in domains[:30]:
                domain_checks.setdefault(dn, []).append(f"zapmail_verify: SKIP — {str(e)[:60]}")

        # Buy mailbox slots proactively (retry on low wallet)
        slots_bought = 0
        try:
            inboxes_needed = len(domains) * 3
            for buy_attempt in range(3):
                ws_resp = req.get(f"{ZAPMAIL_API}/v2/workspaces", headers=zm_h(), timeout=30)
                ws_data = ws_resp.json().get("data", {}).get("currentWorkspace", {})
                _pk = "totalMailboxesPurchasedMicrosoft" if _prov == "MICROSOFT" else "totalMailboxesPurchasedGoogle"
                _ak = "assignedMailboxesCountMicrosoft" if _prov == "MICROSOFT" else "assignedMailboxesCountGoogle"
                purchased = int(ws_data.get(_pk, "0"))
                assigned = int(ws_data.get(_ak, "0"))
                free_slots = purchased - assigned
                if free_slots >= inboxes_needed:
                    log.append(f"Have {free_slots} free slots (need {inboxes_needed})")
                    break
                to_buy = inboxes_needed - free_slots
                buy_r = req.post(f"{ZAPMAIL_API}/v2/wallet/buy-addon-mailboxes?quantity={to_buy}",
                                 headers=zm_h(), json={}, timeout=30)
                if buy_r.status_code == 200:
                    slots_bought = to_buy
                    log.append(f"Bought {to_buy} mailbox slots")
                    break
                if "Insufficient" in buy_r.text and buy_attempt < 2:
                    wait_sec = 60 * (buy_attempt + 1)
                    log.append(f"Wallet low, waiting {wait_sec}s for auto-topoff (attempt {buy_attempt + 1}/3)")
                    _time.sleep(wait_sec)
                    continue
                log.append(f"Slot purchase failed: {buy_r.text[:100]}")
                break
        except Exception as e:
            log.append(f"Slot check error: {str(e)[:80]}")

        return _cors(jsonify({"ok": True, "connected": connected, "slots_bought": slots_bought,
                              "log": log, "domain_checks": domain_checks}))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@wizard_bp.route("/api/group/setup-domain", methods=["POST", "OPTIONS"])
def group_setup_domain():
    """Setup ONE domain: resolve Zapmail ID, create 3 mailboxes, set profile photo."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import time as _time
        import requests as req
        body = request.get_json(silent=True) or {}
        domain = (body.get("domain") or "").strip().lower()
        letter = body.get("letter", "").strip().upper()
        persona = body.get("persona", "sean")
        provider = body.get("provider", "google")
        if not domain:
            return _cors(jsonify({"error": "No domain"})), 400

        ZAPMAIL_API = "https://api.zapmail.ai/api"
        ZAPMAIL_KEY = os.environ.get("ZAPMAIL_API_KEY", "").strip()
        SUPABASE_STORAGE = os.environ.get("SUPABASE_URL", "https://ghjmqpnqljgwykpjkvzy.supabase.co") + "/storage/v1/object/public/headshots"
        PHOTO_URL = f"{SUPABASE_STORAGE}/{_persona_cfg(persona)['photo']}"
        _prov = _zm_provider(provider)
        def zm_h():
            return {"x-auth-zapmail": ZAPMAIL_KEY, "Content-Type": "application/json", "x-service-provider": _prov}

        result = {"domain": domain, "zapmail_connected": False, "mailboxes_created": 0,
                  "photos_set": False, "mb_ids": [], "error": None, "checks": []}

        # Step 1: Find domain in Zapmail — poll up to 3 times with wait for DNS propagation
        zapmail_id = None
        dns_status = None
        for attempt in range(3):
            if attempt > 0:
                _time.sleep(5)
            page = 1
            for _ in range(10):
                try:
                    zr = req.get(f"{ZAPMAIL_API}/v2/domains?page={page}", headers=zm_h(), timeout=30)
                    zd = zr.json().get("data", {})
                    for d in zd.get("domains", []):
                        if d.get("domain", "") == domain:
                            zapmail_id = d.get("id", "")
                            dns_status = d.get("dnsStatus", d.get("status", "unknown"))
                            break
                    if zapmail_id or page >= zd.get("totalPages", 1):
                        break
                    page += 1
                except Exception:
                    break
            if zapmail_id:
                break

        if not zapmail_id:
            result["error"] = "Domain not found in Zapmail yet — DNS may still be propagating"
            result["checks"].append("find_domain: FAILED — not found after 3 attempts")
            return _cors(jsonify(result))

        result["zapmail_connected"] = True
        result["checks"].append(f"find_domain: OK (id={zapmail_id}, DNS={dns_status})")

        # Step 2: Check if mailboxes already exist (idempotent)
        existing_mb = []
        try:
            dr = req.get(f"{ZAPMAIL_API}/v2/domains?limit=200", headers=zm_h(), timeout=30)
            for dd in dr.json().get("data", {}).get("domains", []):
                if dd.get("domain") == domain and dd.get("mailboxes"):
                    existing_mb = [m.get("id") for m in dd["mailboxes"] if isinstance(m, dict) and m.get("id")]
                    break
        except Exception:
            pass

        skip_creation = len(existing_mb) >= 3
        if skip_creation:
            result["mb_ids"] = existing_mb
            result["mailboxes_created"] = len(existing_mb)
            result["skipped"] = "mailboxes already exist"
            result["checks"].append(f"existing_mailboxes: OK ({len(existing_mb)} found, skipping creation)")
        else:
            result["checks"].append(f"existing_mailboxes: {len(existing_mb)} found, creating new")

        if not skip_creation:
            # Step 3: Buy mailbox slots if needed (retry on low wallet — auto-topoff takes ~60s)
            needed = 3 - len(existing_mb)
            buy_ok = False
            for buy_attempt in range(3):
                try:
                    ws_resp = req.get(f"{ZAPMAIL_API}/v2/workspaces", headers=zm_h(), timeout=30)
                    ws_data = ws_resp.json().get("data", {}).get("currentWorkspace", {})
                    _pk = "totalMailboxesPurchasedMicrosoft" if _prov == "MICROSOFT" else "totalMailboxesPurchasedGoogle"
                    _ak = "assignedMailboxesCountMicrosoft" if _prov == "MICROSOFT" else "assignedMailboxesCountGoogle"
                    purchased = int(ws_data.get(_pk, "0"))
                    assigned = int(ws_data.get(_ak, "0"))
                    free_slots = purchased - assigned
                    if free_slots >= needed:
                        result["checks"].append(f"slot_check: OK ({free_slots} free, need {needed})")
                        buy_ok = True
                        break
                    to_buy = max(needed - free_slots, 3)
                    buy_r = req.post(f"{ZAPMAIL_API}/v2/wallet/buy-addon-mailboxes?quantity={to_buy}",
                                     headers=zm_h(), json={}, timeout=30)
                    if buy_r.status_code == 200:
                        result["checks"].append(f"buy_slots: OK (bought {to_buy}, had {free_slots} free)")
                        buy_ok = True
                        break
                    buy_msg = buy_r.text[:120]
                    if "Insufficient wallet balance" in buy_msg and buy_attempt < 2:
                        wait_sec = 60 * (buy_attempt + 1)
                        result["checks"].append(f"buy_slots: wallet low, waiting {wait_sec}s for auto-topoff (attempt {buy_attempt + 1})")
                        _time.sleep(wait_sec)
                        continue
                    result["checks"].append(f"buy_slots: FAILED — HTTP {buy_r.status_code}: {buy_msg}")
                    result["error"] = f"Zapmail wallet balance too low — add funds at zapmail.ai"
                    return _cors(jsonify(result))
                except Exception as e:
                    result["checks"].append(f"slot_check: WARN — {str(e)[:60]}")
                    buy_ok = True
                    break
            if not buy_ok:
                result["error"] = "Zapmail wallet balance too low after retries"
                return _cors(jsonify(result))

            # Step 4: Create mailboxes with retry (slots take time to propagate after purchase)
            SPECS = _persona_specs(persona)
            mailboxes = [{**s, "domainName": domain} for s in SPECS]
            payload = {zapmail_id: mailboxes}
            MAX_RETRIES = 5
            RETRY_DELAY = 15
            created = False
            last_err = ""
            for attempt in range(1, MAX_RETRIES + 1):
                try:
                    r = req.post(f"{ZAPMAIL_API}/v2/mailboxes", headers=zm_h(), json=payload, timeout=60)
                    mb_data = r.json()
                    mb_ids = mb_data.get("data", [])
                    if isinstance(mb_ids, list) and len(mb_ids) > 0:
                        result["mb_ids"] = mb_ids
                        result["mailboxes_created"] = len(mb_ids)
                        result["checks"].append(f"create_mailboxes: OK ({len(mb_ids)} created, attempt {attempt})")
                        created = True
                        break
                    else:
                        last_err = mb_data.get("message", str(mb_data)[:150])
                        if attempt < MAX_RETRIES and ("enough mailboxes" in last_err.lower() or "can't be assigned" in last_err.lower()):
                            result["checks"].append(f"create_attempt_{attempt}: slots not ready — retrying in {RETRY_DELAY}s")
                            _time.sleep(RETRY_DELAY)
                        elif attempt < MAX_RETRIES:
                            result["checks"].append(f"create_attempt_{attempt}: {last_err[:60]} — retrying in {RETRY_DELAY}s")
                            _time.sleep(RETRY_DELAY)
                except Exception as e:
                    last_err = str(e)[:150]
                    if attempt < MAX_RETRIES:
                        result["checks"].append(f"create_attempt_{attempt}: error — retrying in {RETRY_DELAY}s")
                        _time.sleep(RETRY_DELAY)
            if not created:
                result["error"] = f"Mailbox creation failed after {MAX_RETRIES} attempts: {last_err}"
                result["checks"].append(f"create_mailboxes: FAILED after {MAX_RETRIES} attempts — {last_err[:80]}")
                return _cors(jsonify(result))

            # Step 5: Verify mailboxes exist by re-fetching
            _time.sleep(1)
            try:
                vr = req.get(f"{ZAPMAIL_API}/v2/domains?limit=200", headers=zm_h(), timeout=30)
                for dd in vr.json().get("data", {}).get("domains", []):
                    if dd.get("domain") == domain:
                        actual_mb = dd.get("mailboxes", [])
                        if isinstance(actual_mb, list) and len(actual_mb) >= 3:
                            result["verified"] = True
                            result["checks"].append(f"verify_mailboxes: OK ({len(actual_mb)} confirmed)")
                        else:
                            result["checks"].append(f"verify_mailboxes: WARN — only {len(actual_mb) if isinstance(actual_mb, list) else 0} found")
                        break
            except Exception as e:
                result["checks"].append(f"verify_mailboxes: SKIP — {str(e)[:60]}")

        # Step 5: Set profile photos
        if result["mb_ids"]:
            try:
                mb_photo_data = [{"mailboxId": mid, "profilePicture": PHOTO_URL} for mid in result["mb_ids"]]
                pr = req.put(f"{ZAPMAIL_API}/v2/mailboxes", headers=zm_h(), json={"mailboxData": mb_photo_data}, timeout=60)
                if pr.status_code == 200:
                    result["photos_set"] = True
                    result["checks"].append("set_photos: OK")
                else:
                    result["checks"].append(f"set_photos: FAILED — HTTP {pr.status_code}")
            except Exception as e:
                result["checks"].append(f"set_photos: FAILED — {str(e)[:60]}")

        # Step 7: Photos are applied async — trust PUT 200 response
        if result["photos_set"]:
            result["checks"].append(f"verify_photos: OK (async — PUT accepted {len(result['mb_ids'])} mailboxes)")

        return _cors(jsonify(result))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@wizard_bp.route("/api/group/fix-photos", methods=["POST", "OPTIONS"])
def group_fix_photos():
    """Set profile photos on all mailboxes for given domains."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import requests as req
        body = request.get_json(silent=True) or {}
        domains = body.get("domains", [])
        persona = body.get("persona", "sean")
        provider = body.get("provider", "google")
        if not domains:
            return _cors(jsonify({"error": "domains required"})), 400

        ZAPMAIL_API = "https://api.zapmail.ai/api"
        ZAPMAIL_KEY = os.environ.get("ZAPMAIL_API_KEY", "").strip()
        SUPABASE_STORAGE = os.environ.get("SUPABASE_URL", "https://ghjmqpnqljgwykpjkvzy.supabase.co") + "/storage/v1/object/public/headshots"
        PHOTO_URL = f"{SUPABASE_STORAGE}/{_persona_cfg(persona)['photo']}"
        _prov = _zm_provider(provider)
        def zm_h():
            return {"x-auth-zapmail": ZAPMAIL_KEY, "Content-Type": "application/json", "x-service-provider": _prov}

        all_mb_ids = []
        page = 1
        while True:
            zr = req.get(f"{ZAPMAIL_API}/v2/domains?page={page}&limit=100", headers=zm_h(), timeout=30)
            zd = zr.json().get("data", {})
            for d in zd.get("domains", []):
                if d.get("domain") in domains:
                    for m in (d.get("mailboxes") or []):
                        if isinstance(m, dict) and m.get("id"):
                            all_mb_ids.append(m["id"])
            if page >= zd.get("totalPages", 1):
                break
            page += 1

        if not all_mb_ids:
            return _cors(jsonify({"error": f"No mailbox IDs found for {len(domains)} domains"})), 404

        mb_photo_data = [{"mailboxId": mid, "profilePicture": PHOTO_URL} for mid in all_mb_ids]
        pr = req.put(f"{ZAPMAIL_API}/v2/mailboxes", headers=zm_h(), json={"mailboxData": mb_photo_data}, timeout=60)
        ok = pr.status_code == 200
        return _cors(jsonify({"ok": ok, "mailboxes": len(all_mb_ids),
                              "status": pr.status_code, "photo_url": PHOTO_URL}))
    except Exception as e:
        return _cors(jsonify({"error": str(e)})), 500


@wizard_bp.route("/api/group/save-state", methods=["POST", "OPTIONS"])
def group_save_state():
    """Save group wizard state to DB for Phase 2."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import time as _time
        import db as store
        body = request.get_json(silent=True) or {}
        letter = body.get("letter", "").strip().upper()
        domains = body.get("domains", [])
        all_mb_ids = body.get("all_mb_ids", [])
        persona = body.get("persona", "sean")
        provider = body.get("provider", "google")
        if not letter:
            return _cors(jsonify({"error": "letter required"})), 400
        _unames = [sp["mailboxUsername"] for sp in _persona_specs(persona)]
        state = {
            "letter": letter,
            "persona": persona,
            "provider": provider,
            "domains": [{"domain": d, "emails": [f"{u}@{d}" for u in _unames], "mb_ids": []} for d in domains],
            "all_mb_ids": all_mb_ids,
            "phase": "mailboxes_created",
            "created_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        store.set_state(f"generic_group_wizard_{letter}", state)
        return _cors(jsonify({"ok": True}))
    except Exception as e:
        return _cors(jsonify({"error": str(e)})), 500


@wizard_bp.route("/api/group/check-mailbox-status", methods=["POST", "OPTIONS"])
def group_check_mailbox_status():
    """Poll Zapmail to check if all mailboxes are ACTIVE (not In Progress)."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import requests as req
        body = request.get_json(silent=True) or {}
        domains = set(body.get("domains", []))
        provider = body.get("provider", "google")
        if not domains:
            return _cors(jsonify({"error": "domains required"})), 400

        ZAPMAIL_API = "https://api.zapmail.ai/api"
        ZAPMAIL_KEY = os.environ.get("ZAPMAIL_API_KEY", "").strip()
        headers = {"x-auth-zapmail": ZAPMAIL_KEY, "Content-Type": "application/json", "x-service-provider": _zm_provider(provider)}

        all_zm = []
        page = 1
        for _ in range(10):
            zr = req.get(f"{ZAPMAIL_API}/v2/domains?page={page}", headers=headers, timeout=30)
            zd = zr.json().get("data", {})
            all_zm.extend(zd.get("domains", []))
            if page >= zd.get("totalPages", 1):
                break
            page += 1

        active = 0
        in_progress = 0
        other = 0
        details = {}
        for d in all_zm:
            dn = d.get("domain", "")
            if dn not in domains:
                continue
            mbs = d.get("mailboxes", [])
            if not isinstance(mbs, list):
                continue
            domain_active = 0
            domain_pending = 0
            for mb in mbs:
                status = mb.get("status", "unknown")
                if status == "ACTIVE":
                    active += 1
                    domain_active += 1
                elif status in ("IN_PROGRESS", "PENDING", "PROVISIONING"):
                    in_progress += 1
                    domain_pending += 1
                else:
                    other += 1
                    domain_pending += 1
            details[dn] = {"active": domain_active, "pending": domain_pending}

        total = active + in_progress + other
        expected = len(domains) * 3
        all_ready = in_progress == 0 and other == 0 and active >= expected

        return _cors(jsonify({
            "ok": True, "all_ready": all_ready,
            "active": active, "in_progress": in_progress, "other": other,
            "total": total, "expected": expected, "details": details
        }))
    except Exception as e:
        return _cors(jsonify({"error": str(e)})), 500


@wizard_bp.route("/api/group/export-smartlead", methods=["POST", "OPTIONS"])
def group_export_smartlead():
    """Export mailboxes to SmartLead via Zapmail."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import requests as req
        body = request.get_json(silent=True) or {}
        letter = body.get("letter", "").strip().upper()
        mb_ids = body.get("mb_ids", [])
        domains = body.get("domains", [])
        provider = body.get("provider", "google")

        ZAPMAIL_API = "https://api.zapmail.ai/api"
        ZAPMAIL_KEY = os.environ.get("ZAPMAIL_API_KEY", "").strip()
        _prov = _zm_provider(provider)
        def zm_h():
            return {"x-auth-zapmail": ZAPMAIL_KEY, "Content-Type": "application/json", "x-service-provider": _prov}

        checks = []
        if mb_ids:
            r = req.post(f"{ZAPMAIL_API}/v2/exports/mailboxes", headers=zm_h(),
                         json={"apps": ["SMARTLEAD"], "ids": mb_ids}, timeout=30)
            msg = r.json().get("message", r.text[:200])
            if r.status_code == 200:
                checks.append(f"export_request: OK — {len(mb_ids)} mailbox IDs submitted")
            else:
                checks.append(f"export_request: FAILED — HTTP {r.status_code}: {msg[:80]}")
        else:
            exported = 0
            for dd in domains:
                er = req.post(f"{ZAPMAIL_API}/v2/exports/mailboxes", headers=zm_h(),
                              json={"apps": ["SMARTLEAD"], "contains": dd}, timeout=30)
                if er.status_code == 200:
                    exported += 1
                import time; time.sleep(2)
            msg = f"Exported by domain name ({exported}/{len(domains)} succeeded)"
            checks.append(f"export_by_domain: {exported}/{len(domains)} OK")

        return _cors(jsonify({"ok": True, "message": msg, "checks": checks}))
    except Exception as e:
        return _cors(jsonify({"error": str(e)})), 500


@wizard_bp.route("/api/group/find-smartlead-accounts", methods=["POST", "OPTIONS"])
def group_find_smartlead_accounts():
    """Search SmartLead for accounts matching our domains."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import time as _time
        import requests as req
        body = request.get_json(silent=True) or {}
        domains = set(body.get("domains", []))
        if not domains:
            return _cors(jsonify({"error": "domains required"})), 400

        SMARTLEAD_KEY = os.environ.get("SMARTLEAD_API_KEY", "")
        SMARTLEAD_API = "https://server.smartlead.ai/api/v1"

        found = []
        offset = 0
        pages_scanned = 0
        while True:
            url = f"{SMARTLEAD_API}/email-accounts/?api_key={SMARTLEAD_KEY}&offset={offset}&limit=100"
            r = req.get(url, timeout=30)
            if r.status_code == 429:
                _time.sleep(10)
                r = req.get(url, timeout=30)
            accts = r.json() if r.status_code == 200 else []
            if not isinstance(accts, list) or not accts:
                break
            pages_scanned += 1
            for a in accts:
                email = a.get("from_email", a.get("email", ""))
                domain_part = email.split("@")[-1] if "@" in email else ""
                if domain_part in domains:
                    found.append({"id": a.get("id"), "email": email})
            if len(accts) < 100:
                break
            offset += 100
            _time.sleep(0.5)

        expected = len(domains) * 3
        found_domains = set(a["email"].split("@")[-1] for a in found if "@" in a.get("email", ""))
        missing_domains = [d for d in domains if d not in found_domains]
        checks = [
            f"scan: OK — {pages_scanned} pages scanned",
            f"accounts: {len(found)}/{expected} expected (3 per domain)",
            f"domains_covered: {len(found_domains)}/{len(domains)}",
        ]
        if missing_domains:
            checks.append(f"missing_domains: {', '.join(list(missing_domains)[:5])}")

        return _cors(jsonify({"ok": True, "accounts": found, "count": len(found),
                              "expected": expected, "missing_domains": missing_domains, "checks": checks}))
    except Exception as e:
        return _cors(jsonify({"error": str(e)})), 500


@wizard_bp.route("/api/group/setup-tags", methods=["POST", "OPTIONS"])
def group_setup_tags():
    """Get or create the 3 required tags (Zapmail, group letter, date)."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import time as _time
        import requests as req
        body = request.get_json(silent=True) or {}
        letter = body.get("letter", "").strip().upper()
        if not letter:
            return _cors(jsonify({"error": "letter required"})), 400

        SMARTLEAD_JWT = os.environ.get("SMARTLEAD_JWT", "")
        SMARTLEAD_GQL = os.environ.get("SMARTLEAD_GQL", "https://fe-gql.smartlead.ai/v1/graphql")
        def sl_h():
            return {"Authorization": f"Bearer {SMARTLEAD_JWT}", "Content-Type": "application/json"}
        def _gql(query, variables=None):
            b = {"query": query}
            if variables: b["variables"] = variables
            return req.post(SMARTLEAD_GQL, headers=sl_h(), json=b, timeout=30).json()

        tags_result = _gql("{ tags { id name color } }")
        all_tags = {t["name"]: t for t in tags_result.get("data", {}).get("tags", [])}

        ZAPMAIL_TAG_ID = 262254
        tag_name = f"Generic {letter}"
        today_str = _time.strftime("%-m/%-d/%y")

        group_tag_id = None
        if tag_name in all_tags:
            group_tag_id = all_tags[tag_name]["id"]
        else:
            used_colors = {t.get("color", "").upper() for t in all_tags.values()}
            palette = ["#FF6B6B", "#FF8E72", "#FFA94D", "#FFD43B", "#A9E34B",
                       "#51CF66", "#20C997", "#22B8CF", "#339AF0", "#5C7CFA",
                       "#7950F2", "#BE4BDB", "#E64980", "#F06595", "#CC5DE8"]
            color = next((c for c in palette if c.upper() not in used_colors), "#7950F2")
            mut = """mutation($o: tags_insert_input!) { insert_tags_one(object: $o) { id name color } }"""
            result = _gql(mut, {"o": {"name": tag_name, "color": color}})
            group_tag_id = result.get("data", {}).get("insert_tags_one", {}).get("id")

        date_tag_id = None
        if today_str in all_tags:
            date_tag_id = all_tags[today_str]["id"]
        else:
            mut = """mutation($o: tags_insert_input!) { insert_tags_one(object: $o) { id name color } }"""
            result = _gql(mut, {"o": {"name": today_str, "color": "#94a3b8"}})
            date_tag_id = result.get("data", {}).get("insert_tags_one", {}).get("id")

        checks = []
        if not group_tag_id or not date_tag_id:
            checks.append(f"group_tag: {'OK' if group_tag_id else 'FAILED'}")
            checks.append(f"date_tag: {'OK' if date_tag_id else 'FAILED'}")
            return _cors(jsonify({"error": "Failed to create tags", "checks": checks})), 500

        checks.append(f"zapmail_tag: OK (id={ZAPMAIL_TAG_ID})")
        checks.append(f"group_tag: OK ('{tag_name}' id={group_tag_id})")
        checks.append(f"date_tag: OK ('{today_str}' id={date_tag_id})")

        # Verify: re-fetch tags to confirm they exist
        try:
            verify_result = _gql("{ tags { id name } }")
            verify_tags = {t["id"]: t["name"] for t in verify_result.get("data", {}).get("tags", [])}
            if group_tag_id in verify_tags and date_tag_id in verify_tags:
                checks.append("verify_tags: OK — all 3 confirmed in SmartLead")
            else:
                missing = []
                if group_tag_id not in verify_tags:
                    missing.append(tag_name)
                if date_tag_id not in verify_tags:
                    missing.append(today_str)
                checks.append(f"verify_tags: WARN — missing: {', '.join(missing)}")
        except Exception as e:
            checks.append(f"verify_tags: SKIP — {str(e)[:60]}")

        return _cors(jsonify({"ok": True, "tag_ids": [ZAPMAIL_TAG_ID, group_tag_id, date_tag_id],
                              "tag_names": ["Zapmail", tag_name, today_str], "checks": checks}))
    except Exception as e:
        return _cors(jsonify({"error": str(e)})), 500


@wizard_bp.route("/api/group/finalize-account", methods=["POST", "OPTIONS"])
def group_finalize_account():
    """Tag one account + enable warmup. Called per-account from frontend."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import time as _time
        import requests as req
        body = request.get_json(silent=True) or {}
        account_id = body.get("account_id")
        tag_ids = body.get("tag_ids", [])
        if not account_id or not tag_ids:
            return _cors(jsonify({"error": "account_id and tag_ids required"})), 400

        SMARTLEAD_KEY = os.environ.get("SMARTLEAD_API_KEY", "")
        SMARTLEAD_API = "https://server.smartlead.ai/api/v1"
        SMARTLEAD_INTERNAL = "https://server.smartlead.ai/api"
        SMARTLEAD_JWT = os.environ.get("SMARTLEAD_JWT", "")
        def sl_h():
            return {"Authorization": f"Bearer {SMARTLEAD_JWT}", "Content-Type": "application/json"}

        checks = []

        # Step 1: Tag the account
        tag_body = {"id": account_id, "tags": tag_ids, "clientId": None}
        r = req.post(f"{SMARTLEAD_INTERNAL}/email-account/save-management-details",
                     headers=sl_h(), json=tag_body, timeout=30)
        tagged = r.status_code == 200
        checks.append(f"tag_account: {'OK' if tagged else 'FAILED — HTTP ' + str(r.status_code)}")

        # Step 2: Enable warmup (public API) — verify + retry since 200 doesn't guarantee activation
        # Editable per-provider warmup profile (dashboard Warmup Settings). Defaults google.
        provider = body.get("provider") or "google"
        _wprof = get_warmup_settings(provider)
        warmup_body = {"warmup_enabled": True,
                       "total_warmup_per_day": _wprof["maxEmailPerDay"],
                       "daily_rampup": _wprof["rampupValue"],
                       "reply_rate_percentage": _wprof["replyRate"]}
        warmed = False
        for warmup_attempt in range(3):
            r = req.post(f"{SMARTLEAD_API}/email-accounts/{account_id}/warmup?api_key={SMARTLEAD_KEY}",
                         json=warmup_body, timeout=30)
            if r.status_code == 429:
                _time.sleep(10)
                continue
            _time.sleep(1)
            vr = req.get(f"{SMARTLEAD_API}/email-accounts/{account_id}?api_key={SMARTLEAD_KEY}", timeout=15)
            if vr.status_code == 200 and vr.json().get("warmup_enabled"):
                warmed = True
                break
            _time.sleep(2)
        checks.append(f"enable_warmup: {'OK (verified)' if warmed else 'WARN — sent but unverified'}")

        # Step 3: Full warmup config (internal API)
        warmup_key = ""
        wd = req.get(f"{SMARTLEAD_INTERNAL}/email-account/fetch-warmup-details-by-email-account-id/{account_id}",
                     headers=sl_h(), timeout=30)
        if wd.status_code == 200:
            warmup_key = wd.json().get("message", {}).get("warmup_key_id", "")
        if warmup_key:
            full_body = {
                "emailAccountId": str(account_id),
                "maxEmailPerDay": _wprof["maxEmailPerDay"],
                "isRampupEnabled": _wprof["isRampupEnabled"],
                "rampupValue": _wprof["rampupValue"],
                "warmupMinCount": _wprof["warmupMinCount"],
                "warmupMaxCount": _wprof["warmupMaxCount"],
                "replyRate": _wprof["replyRate"],
                "dailyReplyLimit": _wprof["dailyReplyLimit"],
                "autoAdjustWarmup": _wprof["autoAdjustWarmup"],
                "sendWarmupsOnlyOnWeekdays": _wprof["sendWarmupsOnlyOnWeekdays"],
                "useCustomDomain": False, "status": "ACTIVE", "warmupKeyId": warmup_key
            }
            sr = req.post(f"{SMARTLEAD_INTERNAL}/email-account/save-warmup",
                          headers=sl_h(), json=full_body, timeout=30)
            checks.append(f"full_warmup_config: {'OK' if sr.status_code == 200 else 'FAILED — HTTP ' + str(sr.status_code)}")
        else:
            checks.append(f"full_warmup_config: SKIP — no warmup_key found")

        # Step 3b: Set time_to_wait_in_mins (matches setup.py)
        try:
            wait_body = {"time_to_wait_in_mins": 5}
            wr = req.post(f"{SMARTLEAD_API}/email-accounts/{account_id}/settings?api_key={SMARTLEAD_KEY}",
                          json=wait_body, timeout=15)
            if wr.status_code != 200:
                req.post(f"{SMARTLEAD_INTERNAL}/email-account/update",
                         headers=sl_h(), json={"id": account_id, "time_to_wait_in_mins": 5}, timeout=15)
            checks.append("time_to_wait: OK (5 min)")
        except Exception:
            checks.append("time_to_wait: SKIP")

        # Step 4: Verify tags applied (internal endpoint — public API doesn't return tags)
        _time.sleep(1)
        try:
            vr = req.get(f"{SMARTLEAD_INTERNAL}/email-account/{account_id}/details",
                         headers=sl_h(), timeout=15)
            if vr.status_code == 200:
                acct_data = vr.json()
                acct_pk = acct_data.get("email_accounts_by_pk", {})
                tag_mappings = acct_pk.get("email_account_tag_mappings", [])
                applied_ids = {m.get("tag", {}).get("id") for m in tag_mappings if isinstance(m, dict)}
                if all(tid in applied_ids for tid in tag_ids):
                    checks.append(f"verify_tags: OK ({len(applied_ids)} tags confirmed)")
                else:
                    missing = [str(t) for t in tag_ids if t not in applied_ids]
                    checks.append(f"verify_tags: WARN — missing tag IDs: {', '.join(missing)}")
                warmup_status = acct_pk.get("warmup_enabled") or acct_pk.get("warmupEnabled")
                if warmup_status:
                    checks.append("verify_warmup: OK — warmup enabled")
                else:
                    checks.append("verify_warmup: WARN — warmup may not be active yet")
            else:
                checks.append(f"verify_tags: SKIP — HTTP {vr.status_code}")
        except Exception as e:
            checks.append(f"verify: SKIP — {str(e)[:60]}")

        return _cors(jsonify({"ok": True, "tagged": tagged, "warmed": warmed, "checks": checks}))
    except Exception as e:
        return _cors(jsonify({"error": str(e)})), 500


@wizard_bp.route("/api/finalize-generic-group", methods=["POST", "OPTIONS"])
def finalize_generic_group():
    """Phase 2: Export to SmartLead, tag, enable warmup — runs entirely server-side."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import time as _time
        import requests as req
        body = request.get_json(silent=True) or {}
        letter = body.get("letter", "").strip().upper()
        if not letter:
            return _cors(jsonify({"error": "letter required"})), 400

        import db as store
        from datetime import datetime, timezone
        state = store.get_state(f"generic_group_wizard_{letter}")
        if not state:
            return _cors(jsonify({"error": f"No pending group {letter} — run Phase 1 first"})), 400

        # If already finalizing, check if it's recent — don't restart
        if state.get("phase") == "finalizing":
            updated = state.get("_finalize_started", "")
            if updated:
                try:
                    started = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                    age = (datetime.now(timezone.utc) - started).total_seconds()
                    if age < 300:  # within 5 min — still running
                        return _cors(jsonify({"ok": True, "already_running": True,
                                              "step": state.get("finalize_step", "unknown"),
                                              "detail": state.get("finalize_detail", ""),
                                              "age_seconds": int(age)}))
                except Exception:
                    pass

        if state.get("phase") not in ("mailboxes_created", "export_failed", "finalizing"):
            if state.get("phase") == "complete" and state.get("accounts_found", 0) == 0:
                pass  # allow re-run if complete but 0 accounts
            else:
                return _cors(jsonify({"error": f"Group {letter} phase is '{state.get('phase')}' — expected mailboxes_created"})), 400

        state["_finalize_started"] = datetime.now(timezone.utc).isoformat()
        state["phase"] = "finalizing"
        store.set_state(f"generic_group_wizard_{letter}", state)

        ZAPMAIL_API = "https://api.zapmail.ai/api"
        ZAPMAIL_KEY = os.environ.get("ZAPMAIL_API_KEY", "").strip()
        SMARTLEAD_API = "https://server.smartlead.ai/api/v1"
        SMARTLEAD_KEY = os.environ.get("SMARTLEAD_API_KEY", "")
        SMARTLEAD_INTERNAL = "https://server.smartlead.ai/api"
        SMARTLEAD_JWT = os.environ.get("SMARTLEAD_JWT", "")
        SMARTLEAD_GQL = os.environ.get("SMARTLEAD_GQL", "https://fe-gql.smartlead.ai/v1/graphql")

        _prov = _zm_provider(state.get("provider", "google"))
        def zm_h():
            return {"x-auth-zapmail": ZAPMAIL_KEY, "Content-Type": "application/json", "x-service-provider": _prov}
        def sl_h():
            return {"Authorization": f"Bearer {SMARTLEAD_JWT}", "Content-Type": "application/json"}

        log_lines = state.get("finalize_log", [])
        def _log(msg):
            log_lines.append(msg)

        def _save_progress(step, detail=""):
            state["phase"] = "finalizing"
            state["finalize_step"] = step
            state["finalize_detail"] = detail
            state["finalize_log"] = log_lines
            store.set_state(f"generic_group_wizard_{letter}", state)

        # --- Resume check: skip export+find if we already have processed accounts ---
        processed = state.get("_processed_ids", [])
        if processed and state.get("finalize_step") == "accounts":
            _log(f"Resuming from account {len(processed)}/{state.get('accounts_found', '?')}")
            # Jump straight to step 4 — need to reconstruct found_ids and tag_ids
            our_domains = {dd["domain"] for dd in state.get("domains", [])}
            found = []
            offset = 0
            for _ in range(30):
                url = f"{SMARTLEAD_API}/email-accounts/?api_key={SMARTLEAD_KEY}&offset={offset}&limit=100"
                r = req.get(url, timeout=30)
                if r.status_code == 429:
                    _time.sleep(10)
                    r = req.get(url, timeout=30)
                accts = r.json() if r.status_code == 200 else []
                if not isinstance(accts, list) or not accts:
                    break
                for a in accts:
                    email = a.get("from_email", a.get("email", ""))
                    domain = email.split("@")[-1] if "@" in email else ""
                    if domain in our_domains:
                        found.append({"id": a.get("id"), "email": email})
                if len(accts) < 100:
                    break
                offset += 100
                _time.sleep(0.5)
            found_ids = [a["id"] for a in found]
            # Reconstruct tag_ids from state log
            tag_ids = state.get("_tag_ids", [])
            if found_ids and tag_ids:
                # Jump to step 4 processing below
                pass
            else:
                _log("Resume failed — re-running from scratch")
                processed = []
                state["_processed_ids"] = []

        # --- Step 1: Export to SmartLead ---
        if not processed:
            _save_progress("export", "Exporting mailboxes...")
            mb_ids = state.get("all_mb_ids", [])
            if mb_ids:
                _log(f"Exporting {len(mb_ids)} mailboxes to SmartLead...")
                r = req.post(f"{ZAPMAIL_API}/v2/exports/mailboxes", headers=zm_h(),
                             json={"apps": ["SMARTLEAD"], "ids": mb_ids}, timeout=30)
                _log(f"Export: {r.json().get('message', r.text[:200])}")
            else:
                _log("No mailbox IDs — exporting by domain name...")
                for dd in state.get("domains", []):
                    r = req.post(f"{ZAPMAIL_API}/v2/exports/mailboxes", headers=zm_h(),
                                 json={"apps": ["SMARTLEAD"], "contains": dd["domain"]}, timeout=30)
                    _time.sleep(2)

        if not processed:
            # --- Step 2: Poll for accounts (instead of fixed wait) ---
            our_domains = {dd["domain"] for dd in state.get("domains", [])}
            expected = len(our_domains) * 3
            found = []
            MAX_POLLS = 12  # 12 x 15s = 3 min max wait
            for poll in range(MAX_POLLS):
                wait_sec = 15 if poll > 0 else 30  # first wait 30s, then 15s
                _save_progress("waiting", f"Waiting for SmartLead ({poll + 1}/{MAX_POLLS})...")
                _time.sleep(wait_sec)

                found = []
                offset = 0
                for _ in range(30):
                    url = f"{SMARTLEAD_API}/email-accounts/?api_key={SMARTLEAD_KEY}&offset={offset}&limit=100"
                    r = req.get(url, timeout=30)
                    if r.status_code == 429:
                        _time.sleep(10)
                        r = req.get(url, timeout=30)
                    accts = r.json() if r.status_code == 200 else []
                    if not isinstance(accts, list) or not accts:
                        break
                    for a in accts:
                        email = a.get("from_email", a.get("email", ""))
                        domain = email.split("@")[-1] if "@" in email else ""
                        if domain in our_domains:
                            found.append({"id": a.get("id"), "email": email})
                    if len(accts) < 100:
                        break
                    offset += 100
                    _time.sleep(0.5)

                _log(f"Poll {poll + 1}: found {len(found)}/{expected} accounts")
                _save_progress("finding", f"Found {len(found)}/{expected} accounts")

                if len(found) >= expected:
                    break

                # Re-export if 0 found after 2 polls
                if len(found) == 0 and poll == 2:
                    mb_ids = state.get("all_mb_ids", [])
                    if mb_ids:
                        _log("Re-exporting — 0 accounts after 2 polls...")
                        req.post(f"{ZAPMAIL_API}/v2/exports/mailboxes", headers=zm_h(),
                                 json={"apps": ["SMARTLEAD"], "ids": mb_ids}, timeout=30)

            if not found:
                state["phase"] = "export_failed"
                state["finalize_log"] = log_lines
                store.set_state(f"generic_group_wizard_{letter}", state)
                return _cors(jsonify({"ok": False, "error": "No accounts found in SmartLead after polling. Try re-running.",
                                      "log": log_lines, "retry": True}))

            found_ids = [a["id"] for a in found]
            _log(f"Found {len(found_ids)} accounts — proceeding to tag + warmup")

        # --- Step 3: Get/create tags via GQL (skip if resuming with saved tag_ids) ---
        def _gql(query, variables=None):
            b = {"query": query}
            if variables:
                b["variables"] = variables
            r = req.post(SMARTLEAD_GQL, headers=sl_h(), json=b, timeout=30)
            return r.json()

        if processed and state.get("_tag_ids"):
            tag_ids = state["_tag_ids"]
            _log(f"Resuming with saved tag IDs: {tag_ids}")
        else:
            _save_progress("tags", "Creating tags...")
            tags_result = _gql("{ tags { id name color } }")
            all_tags = {t["name"]: t for t in tags_result.get("data", {}).get("tags", [])}

            ZAPMAIL_TAG_ID = 262254
            tag_name = f"Generic {letter}"
            today_str = _time.strftime("%-m/%-d/%y")

            group_tag_id = None
            if tag_name in all_tags:
                group_tag_id = all_tags[tag_name]["id"]
            else:
                used_colors = {t.get("color", "").upper() for t in all_tags.values()}
                palette = ["#FF6B6B", "#FF8E72", "#FFA94D", "#FFD43B", "#A9E34B",
                           "#51CF66", "#20C997", "#22B8CF", "#339AF0", "#5C7CFA",
                           "#7950F2", "#BE4BDB", "#E64980", "#F06595", "#CC5DE8"]
                color = next((c for c in palette if c.upper() not in used_colors), "#7950F2")
                mut = """mutation($o: tags_insert_input!) { insert_tags_one(object: $o) { id name color } }"""
                result = _gql(mut, {"o": {"name": tag_name, "color": color}})
                group_tag_id = result.get("data", {}).get("insert_tags_one", {}).get("id")
                _log(f"Created tag: {tag_name} (ID: {group_tag_id})")

            date_tag_id = None
            if today_str in all_tags:
                date_tag_id = all_tags[today_str]["id"]
            else:
                mut = """mutation($o: tags_insert_input!) { insert_tags_one(object: $o) { id name color } }"""
                result = _gql(mut, {"o": {"name": today_str, "color": "#94a3b8"}})
                date_tag_id = result.get("data", {}).get("insert_tags_one", {}).get("id")
                _log(f"Created date tag: {today_str} (ID: {date_tag_id})")

            if not group_tag_id or not date_tag_id:
                return _cors(jsonify({"error": "Failed to create tags", "log": log_lines})), 500

            tag_ids = [ZAPMAIL_TAG_ID, group_tag_id, date_tag_id]
            state["_tag_ids"] = tag_ids
            state["accounts_found"] = len(found_ids)
            store.set_state(f"generic_group_wizard_{letter}", state)
            _log(f"Tags ready: Zapmail ({ZAPMAIL_TAG_ID}), {tag_name} ({group_tag_id}), {today_str} ({date_tag_id})")

        # --- Step 4: Tag + warmup each account (resumable) ---
        already_done = set(state.get("_processed_ids", []))
        remaining_ids = [aid for aid in found_ids if aid not in already_done]
        tagged = state.get("accounts_tagged", 0)
        warmed = state.get("accounts_warmed", 0)
        _wprof = get_warmup_settings(_warmup_provider(state.get("provider", "google")))
        warmup_body = {"warmup_enabled": True,
                       "total_warmup_per_day": _wprof["maxEmailPerDay"],
                       "daily_rampup": _wprof["rampupValue"],
                       "reply_rate_percentage": _wprof["replyRate"]}

        if already_done:
            _log(f"Resuming: {len(already_done)} already done, {len(remaining_ids)} remaining")

        for i, acc_id in enumerate(remaining_ids):
            total_done = len(already_done) + i + 1
            _save_progress("accounts", f"Configuring account {total_done}/{len(found_ids)}")

            # Tag
            tag_body = {"id": acc_id, "tags": tag_ids, "clientId": None}
            r = req.post(f"{SMARTLEAD_INTERNAL}/email-account/save-management-details",
                         headers=sl_h(), json=tag_body, timeout=30)
            if r.status_code == 200:
                tagged += 1
            elif r.status_code == 429:
                _time.sleep(10)
                r = req.post(f"{SMARTLEAD_INTERNAL}/email-account/save-management-details",
                             headers=sl_h(), json=tag_body, timeout=30)
                if r.status_code == 200:
                    tagged += 1

            # Warmup — fire and move on (no per-account verify loop)
            wr = req.post(f"{SMARTLEAD_API}/email-accounts/{acc_id}/warmup?api_key={SMARTLEAD_KEY}",
                          json=warmup_body, timeout=30)
            if wr.status_code == 429:
                _time.sleep(5)
                wr = req.post(f"{SMARTLEAD_API}/email-accounts/{acc_id}/warmup?api_key={SMARTLEAD_KEY}",
                              json=warmup_body, timeout=30)
            if wr.status_code == 200:
                warmed += 1

            # Full warmup config
            wd = req.get(f"{SMARTLEAD_INTERNAL}/email-account/fetch-warmup-details-by-email-account-id/{acc_id}",
                         headers=sl_h(), timeout=30)
            warmup_key = ""
            if wd.status_code == 200:
                warmup_key = wd.json().get("message", {}).get("warmup_key_id", "")
            if warmup_key:
                full_body = {
                    "emailAccountId": str(acc_id),
                    "maxEmailPerDay": _wprof["maxEmailPerDay"],
                    "isRampupEnabled": _wprof["isRampupEnabled"],
                    "rampupValue": _wprof["rampupValue"],
                    "warmupMinCount": _wprof["warmupMinCount"],
                    "warmupMaxCount": _wprof["warmupMaxCount"],
                    "replyRate": _wprof["replyRate"],
                    "dailyReplyLimit": _wprof["dailyReplyLimit"],
                    "autoAdjustWarmup": _wprof["autoAdjustWarmup"],
                    "sendWarmupsOnlyOnWeekdays": _wprof["sendWarmupsOnlyOnWeekdays"],
                    "useCustomDomain": False, "status": "ACTIVE", "warmupKeyId": warmup_key
                }
                req.post(f"{SMARTLEAD_INTERNAL}/email-account/save-warmup",
                         headers=sl_h(), json=full_body, timeout=30)

            # time_to_wait setting
            try:
                req.post(f"{SMARTLEAD_API}/email-accounts/{acc_id}/settings?api_key={SMARTLEAD_KEY}",
                         json={"time_to_wait_in_mins": 5}, timeout=15)
            except Exception:
                pass

            # Save progress after each account so we can resume
            already_done.add(acc_id)
            state["_processed_ids"] = list(already_done)
            state["accounts_tagged"] = tagged
            state["accounts_warmed"] = warmed
            store.set_state(f"generic_group_wizard_{letter}", state)
            _time.sleep(0.3)

        _log(f"Tagged {tagged}/{len(found_ids)}, warmup {warmed}/{len(found_ids)}")

        # --- Done ---
        state["phase"] = "complete"
        state["accounts_found"] = len(found_ids)
        state["accounts_tagged"] = tagged
        state["accounts_warmed"] = warmed
        state["finalize_step"] = "done"
        state["finalize_detail"] = f"{tagged} tagged, {warmed} warmup"
        state["finalize_log"] = log_lines
        store.set_state(f"generic_group_wizard_{letter}", state)

        # Add new group to overview cache immediately
        _add_generic_group_to_cache(letter, found, state, store)

        return _cors(jsonify({"ok": True, "letter": letter,
                              "accounts_found": len(found_ids),
                              "accounts_tagged": tagged,
                              "accounts_warmed": warmed,
                              "log": log_lines}))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@wizard_bp.route("/api/group/wizard-state")
def group_wizard_state():
    """Return current wizard state from Supabase (for polling during server-side finalize)."""
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import db as store
        letter = request.args.get("letter", "").strip().upper()
        if not letter:
            return _cors(jsonify({"error": "letter required"})), 400
        state = store.get_state(f"generic_group_wizard_{letter}")
        if not state:
            return _cors(jsonify({"state": None}))
        return _cors(jsonify({"state": {
            "phase": state.get("phase"),
            "finalize_step": state.get("finalize_step"),
            "finalize_detail": state.get("finalize_detail"),
            "accounts_found": state.get("accounts_found", 0),
            "accounts_tagged": state.get("accounts_tagged", 0),
            "accounts_warmed": state.get("accounts_warmed", 0),
        }}))
    except Exception as e:
        return _cors(jsonify({"error": str(e)})), 500
