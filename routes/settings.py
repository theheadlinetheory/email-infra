"""Warmup settings API — editable per-provider warmup profiles (google / microsoft).

Stored in the `state` table under key "warmup_settings"; read by
clients.smartlead.get_warmup_settings() when applying warmup to SmartLead accounts.
"""
from clients.smartlead import WARMUP_DEFAULTS, get_warmup_settings
from db import get_state, set_state

_FIELDS = set(next(iter(WARMUP_DEFAULTS.values())).keys())
_BOOL_FIELDS = {"isRampupEnabled", "autoAdjustWarmup", "sendWarmupsOnlyOnWeekdays"}


def _norm_provider(p):
    p = (p or "").lower()
    if p in ("outlook", "microsoft"):
        return "microsoft"
    if p == "google":
        return "google"
    return None


def api_get_warmup_settings():
    """Return the effective (DB-merged) warmup profile for both providers."""
    return {
        "google": get_warmup_settings("google"),
        "microsoft": get_warmup_settings("microsoft"),
    }


def api_save_warmup_settings(body):
    """Persist an edited warmup profile. Body: {provider, settings:{field:value,...}}.
    Only known fields are accepted; ints coerced, booleans normalized."""
    provider = _norm_provider(body.get("provider"))
    if not provider:
        return {"error": "provider must be 'google' or 'microsoft'"}
    settings = body.get("settings") or {}
    if not isinstance(settings, dict):
        return {"error": "settings must be an object"}

    clean = {}
    for k in _FIELDS:
        if k not in settings:
            continue
        v = settings[k]
        try:
            clean[k] = bool(v) if k in _BOOL_FIELDS else int(v)
        except (TypeError, ValueError):
            return {"error": f"invalid value for {k}"}

    if not clean:
        return {"error": "no valid settings provided"}

    saved = get_state("warmup_settings") or {}
    if not isinstance(saved, dict):
        saved = {}
    merged = dict(saved.get(provider) or {})
    merged.update(clean)
    saved[provider] = merged
    set_state("warmup_settings", saved)
    return {"success": True, provider: get_warmup_settings(provider)}
