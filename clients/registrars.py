"""Domain registrar clients — Porkbun and Spaceship API wrappers."""

import os
import logging
import requests

log = logging.getLogger("registrars")

# ─── CONSTANTS ───

PORKBUN_API = os.environ.get("PORKBUN_API", "https://api.porkbun.com/api/json/v3")
PORKBUN_KEY = os.environ.get("PORKBUN_API_KEY", "")
PORKBUN_SECRET = os.environ.get("PORKBUN_SECRET_KEY", "")
SPACESHIP_API = os.environ.get("SPACESHIP_API", "https://spaceship.dev/api/v1")
SPACESHIP_KEY = os.environ.get("SPACESHIP_API_KEY", "")
SPACESHIP_SECRET = os.environ.get("SPACESHIP_SECRET_KEY", "")

CLOUDNS_NAMESERVERS = [
    "pns61.cloudns.net",
    "pns62.cloudns.com",
    "pns63.cloudns.net",
    "pns64.cloudns.uk",
]


# ─── REGISTRAR CLASSES ───

class Porkbun:
    name = "porkbun"

    @staticmethod
    def _auth():
        return {"apikey": PORKBUN_KEY, "secretapikey": PORKBUN_SECRET}

    @staticmethod
    def is_configured():
        return bool(PORKBUN_KEY and PORKBUN_SECRET)

    @staticmethod
    def ping():
        r = requests.post(f"{PORKBUN_API}/ping", json=Porkbun._auth(), timeout=15)
        data = r.json()
        return data.get("status") == "SUCCESS"

    @staticmethod
    def check_domain(domain):
        r = requests.post(f"{PORKBUN_API}/domain/checkDomain/{domain}",
                          json=Porkbun._auth(), timeout=15)
        data = r.json()
        if data.get("status") == "SUCCESS" and data.get("avail") == "yes":
            pricing = data.get("pricing", {})
            return {"available": True, "price": pricing.get("registration", "?")}
        return {"available": False}

    @staticmethod
    def purchase_domain(domain):
        body = {**Porkbun._auth(), "acknowledgement": "yes"}
        r = requests.post(f"{PORKBUN_API}/domain/create/{domain}", json=body, timeout=30)
        data = r.json()
        if data.get("status") == "SUCCESS":
            return {"success": True, "order_id": data.get("orderId"),
                    "cost": data.get("cost"), "balance": data.get("balance")}
        return {"success": False, "error": data.get("message", str(data))}

    @staticmethod
    def set_nameservers(domain):
        body = {**Porkbun._auth(), "ns": CLOUDNS_NAMESERVERS}
        r = requests.post(f"{PORKBUN_API}/domain/updateNs/{domain}", json=body, timeout=15)
        data = r.json()
        return data.get("status") == "SUCCESS"

    @staticmethod
    def list_domains():
        r = requests.post(f"{PORKBUN_API}/domain/listAll", json=Porkbun._auth(), timeout=30)
        data = r.json()
        if data.get("status") == "SUCCESS":
            return [d.get("domain", "") for d in data.get("domains", [])]
        return []


class Spaceship:
    name = "spaceship"

    @staticmethod
    def _headers():
        return {
            "X-API-Key": SPACESHIP_KEY,
            "X-API-Secret": SPACESHIP_SECRET,
            "Content-Type": "application/json",
        }

    @staticmethod
    def is_configured():
        return bool(SPACESHIP_KEY and SPACESHIP_SECRET)

    @staticmethod
    def ping():
        try:
            r = requests.get(f"{SPACESHIP_API}/domains",
                             headers=Spaceship._headers(), timeout=15,
                             params={"take": 1, "skip": 0})
            return r.status_code == 200
        except Exception:
            return False

    @staticmethod
    def check_domain(domain):
        r = requests.get(f"{SPACESHIP_API}/domains/{domain}/available",
                         headers=Spaceship._headers(), timeout=15)
        data = r.json() if r.status_code == 200 else {}
        if data.get("result") == "available":
            return {"available": True}
        return {"available": False}

    @staticmethod
    def purchase_domain(domain):
        contact_id = os.environ.get("SPACESHIP_CONTACT_ID", "1nEUYUnGBWO9ba7Z0lMrOM2UCgY9S")
        body = {
            "autoRenew": False,
            "years": 1,
            "privacyProtection": {"level": "high", "userConsent": True},
            "contacts": {"registrant": contact_id, "admin": contact_id,
                         "tech": contact_id, "billing": contact_id},
        }
        r = requests.post(f"{SPACESHIP_API}/domains/{domain}",
                          headers=Spaceship._headers(), json=body, timeout=30)
        if r.status_code in (200, 201, 202):
            data = r.json() if r.text else {}
            op_id = r.headers.get("spaceship-async-operationid")
            return {"success": True, "order_id": op_id or data.get("id"),
                    "async_operation": op_id}
        return {"success": False, "error": r.text[:200]}

    @staticmethod
    def set_nameservers(domain):
        body = {"provider": "custom", "hosts": CLOUDNS_NAMESERVERS}
        r = requests.put(f"{SPACESHIP_API}/domains/{domain}/nameservers",
                         headers=Spaceship._headers(), json=body, timeout=15)
        return r.status_code in (200, 204)

    @staticmethod
    def list_domains():
        domains = []
        skip = 0
        while True:
            r = requests.get(f"{SPACESHIP_API}/domains",
                             headers=Spaceship._headers(), timeout=30,
                             params={"take": 100, "skip": skip})
            if r.status_code != 200:
                break
            data = r.json()
            items = data.get("items", data.get("domains", data)) if isinstance(data, dict) else data
            if not isinstance(items, list) or not items:
                break
            for d in items:
                name = d.get("name", d.get("domain", "")) if isinstance(d, dict) else str(d)
                if name:
                    domains.append(name)
            if len(items) < 100:
                break
            skip += 100
        return domains


# ─── REGISTRY ───

REGISTRARS = {
    "porkbun": Porkbun,
    "spaceship": Spaceship,
}


def get_registrar(provider_name):
    """Get registrar class by name (case-insensitive)."""
    return REGISTRARS.get(provider_name.lower().strip())


def get_configured_registrars():
    """Return list of registrars that have API keys configured."""
    return [r for r in REGISTRARS.values() if r.is_configured()]


def set_nameservers_for_domain(domain, provider_name):
    """Set CloudNS nameservers on a domain using the correct registrar API."""
    registrar = get_registrar(provider_name)
    if not registrar:
        return False, f"Unknown provider: {provider_name}"
    if not registrar.is_configured():
        return False, f"{provider_name} API keys not configured in .env"
    try:
        success = registrar.set_nameservers(domain)
        return success, "OK" if success else "API call failed"
    except Exception as e:
        return False, str(e)


# ─── UNIFIED DOMAIN LISTING ───

def list_domains(registrar_name):
    """List domains from a registrar with normalized dict format.

    Returns list[dict] with keys: domain, registrar, status, expires, auto_renew, created.
    """
    name = registrar_name.lower().strip()
    if name == "porkbun":
        pk = os.environ.get("PORKBUN_API_KEY", "").strip()
        sk = os.environ.get("PORKBUN_SECRET_KEY", "").strip()
        if not pk or not sk:
            return []
        r = requests.post(
            f"{PORKBUN_API}/domain/listAll",
            json={"apikey": pk, "secretapikey": sk},
            timeout=30,
        )
        data = r.json()
        if data.get("status") != "SUCCESS":
            return []
        return [
            {
                "domain": d.get("domain", ""),
                "registrar": "porkbun",
                "status": d.get("status", "UNKNOWN"),
                "expires": d.get("expireDate", "")[:10],
                "auto_renew": d.get("autoRenew") == "1",
                "created": d.get("createDate", "")[:10],
            }
            for d in data.get("domains", [])
        ]

    if name == "spaceship":
        ak = os.environ.get("SPACESHIP_API_KEY", "").strip()
        sk = os.environ.get("SPACESHIP_SECRET_KEY", "").strip()
        if not ak or not sk:
            return []
        headers = {"X-API-Key": ak, "X-API-Secret": sk, "Content-Type": "application/json"}
        result, skip = [], 0
        while True:
            r = requests.get(
                f"{SPACESHIP_API}/domains",
                headers=headers, timeout=30,
                params={"take": 100, "skip": skip},
            )
            if r.status_code != 200:
                break
            data = r.json()
            items = data.get("items", []) if isinstance(data, dict) else []
            if not items:
                break
            for d in items:
                result.append({
                    "domain": d.get("name", ""),
                    "registrar": "spaceship",
                    "status": d.get("lifecycleStatus", "UNKNOWN"),
                    "expires": d.get("expirationDate", "")[:10],
                    "auto_renew": d.get("autoRenew", False),
                    "created": d.get("registrationDate", "")[:10],
                })
            if len(items) < 100:
                break
            skip += 100
        return result

    log.warning("list_domains: unknown registrar %r", registrar_name)
    return []


# ─── UNIFIED AUTO-RENEW TOGGLE ───

def set_auto_renew(registrar_name, domain, enabled):
    """Toggle auto-renew for a domain.

    Returns dict {"success": bool, "message": str}.
    """
    name = registrar_name.lower().strip()
    if name == "porkbun":
        pk = os.environ.get("PORKBUN_API_KEY", "").strip()
        sk = os.environ.get("PORKBUN_SECRET_KEY", "").strip()
        r = requests.post(
            f"{PORKBUN_API}/domain/updateAutoRenew/{domain}",
            json={"apikey": pk, "secretapikey": sk, "status": "on" if enabled else "off"},
            timeout=15,
        )
        data = r.json()
        return {"success": data.get("status") == "SUCCESS", "message": data.get("message", "")}

    if name == "spaceship":
        ak = os.environ.get("SPACESHIP_API_KEY", "").strip()
        sk = os.environ.get("SPACESHIP_SECRET_KEY", "").strip()
        r = requests.put(
            f"{SPACESHIP_API}/domains/{domain}/autorenew",
            headers={"X-API-Key": ak, "X-API-Secret": sk, "Content-Type": "application/json"},
            json={"isEnabled": enabled},
            timeout=15,
        )
        if r.status_code in (200, 204):
            return {"success": True, "message": f"Auto-renew {'enabled' if enabled else 'disabled'}"}
        return {"success": False, "message": r.text[:200]}

    return {"success": False, "message": f"Unknown registrar: {registrar_name}"}
