"""SmartLead API client — REST, internal, and GraphQL endpoints."""

import os
import sys
import time
import json
import hashlib
import logging
import requests

log = logging.getLogger("smartlead")

# ─── CONSTANTS ───

SMARTLEAD_API = os.environ.get("SMARTLEAD_API", "https://server.smartlead.ai/api/v1")
SMARTLEAD_KEY = os.environ.get("SMARTLEAD_API_KEY", "")
SMARTLEAD_INTERNAL_API = os.environ.get("SMARTLEAD_INTERNAL_API", "https://server.smartlead.ai/api")
SMARTLEAD_GQL = os.environ.get("SMARTLEAD_GQL", "https://fe-gql.smartlead.ai/v1/graphql")
SMARTLEAD_JWT = (
    os.environ.get("SMARTLEAD_JWT", "")
    .strip()
    .replace("\n", "")
    .replace(" ", "")
)

EMAILS_PER_ACCOUNT_PER_DAY = 15

# Warmup profiles per provider — editable from the dashboard (stored in the `state`
# table under key "warmup_settings"). These are the fallback defaults.
WARMUP_DEFAULTS = {
    "google": {
        "maxEmailPerDay": 15, "isRampupEnabled": True, "rampupValue": 5,
        "warmupMinCount": 10, "warmupMaxCount": 15, "replyRate": 40,
        "dailyReplyLimit": 15, "autoAdjustWarmup": False, "sendWarmupsOnlyOnWeekdays": False,
    },
    "microsoft": {
        "maxEmailPerDay": 20, "isRampupEnabled": True, "rampupValue": 5,
        "warmupMinCount": 3, "warmupMaxCount": 20, "replyRate": 35,
        "dailyReplyLimit": 10, "autoAdjustWarmup": False, "sendWarmupsOnlyOnWeekdays": True,
    },
}


def get_warmup_settings(provider="google"):
    """Load the warmup profile for a provider from the DB (state table), falling back to
    WARMUP_DEFAULTS. Only known keys are honored so a stale/partial save can't inject junk."""
    provider = (provider or "google").lower()
    if provider in ("outlook", "microsoft"):
        provider = "microsoft"
    elif provider not in WARMUP_DEFAULTS:
        provider = "google"
    profile = dict(WARMUP_DEFAULTS[provider])
    try:
        from db import get_state
        saved = get_state("warmup_settings") or {}
        prof = saved.get(provider) if isinstance(saved, dict) else None
        if isinstance(prof, dict):
            profile.update({k: prof[k] for k in profile if k in prof})
    except Exception:
        pass
    return profile

TAG_COLOR_PALETTE = [
    "#FF6B6B", "#FF8E72", "#FFA94D", "#FFD43B", "#A9E34B",
    "#51CF66", "#20C997", "#22B8CF", "#339AF0", "#5C7CFA",
    "#7950F2", "#BE4BDB", "#E64980", "#F06595", "#CC5DE8",
    "#845EF7", "#5F3DC4", "#4263EB", "#1C7ED6", "#1098AD",
    "#0CA678", "#37B24D", "#74B816", "#F59F00", "#F76707",
    "#E8590C", "#D6336C", "#AE3EC9", "#7048E8", "#4C6EF5",
    "#15AABF", "#12B886", "#82C91E", "#FAB005", "#FD7E14",
    "#E03131", "#C2255C", "#9C36B5", "#6741D9", "#3B5BDB",
    "#1971C2", "#0C8599", "#099268", "#2F9E44", "#66A80F",
]


# ─── RATE LIMITER ───

class RateLimiter:
    """Sliding-window rate limiter. Tracks timestamps and sleeps proactively to stay under the limit."""

    def __init__(self, max_requests, window_seconds):
        self.max_requests = max_requests
        self.window = window_seconds
        self.timestamps = []

    def wait(self):
        now = time.time()
        cutoff = now - self.window
        self.timestamps = [t for t in self.timestamps if t > cutoff]
        if len(self.timestamps) >= self.max_requests:
            sleep_until = self.timestamps[0] + self.window
            delay = sleep_until - now + 0.1
            if delay > 0:
                log.info(f"Rate limiter: pacing {delay:.1f}s to stay under {self.max_requests}/{self.window}s")
                time.sleep(delay)
        self.timestamps.append(time.time())


sl_rest_limiter = RateLimiter(max_requests=550, window_seconds=60)
sl_gql_limiter = RateLimiter(max_requests=550, window_seconds=60)


# ─── RETRY WRAPPER ───

def _api_retry(fn, max_retries=3, backoff=10):
    """Retry wrapper for API calls — handles timeouts and transient failures."""
    for attempt in range(1, max_retries + 1):
        try:
            return fn()
        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectionError,
                requests.exceptions.Timeout, requests.exceptions.JSONDecodeError) as e:
            if attempt < max_retries:
                wait = backoff * attempt
                log.warning(f"API timeout (attempt {attempt}/{max_retries}), retrying in {wait}s: {e}")
                time.sleep(wait)
            else:
                log.error(f"API failed after {max_retries} attempts: {e}")
                raise


# ─── SMARTLEAD REST API ───

def sl_url(path):
    return f"{SMARTLEAD_API}{path}?api_key={SMARTLEAD_KEY}"


def sl_create_email_account(from_name, from_email, username, password,
                             smtp_host="smtp.gmail.com", smtp_port=465,
                             imap_host="imap.gmail.com", imap_port=993):
    sl_rest_limiter.wait()
    body = {
        "from_name": from_name,
        "from_email": from_email,
        "user_name": username,
        "password": password,
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "smtp_port_type": "SSL",
        "imap_host": imap_host,
        "imap_port": imap_port,
        "imap_port_type": "SSL",
        "type": "SMTP",
        "max_email_per_day": EMAILS_PER_ACCOUNT_PER_DAY,
        "warmup_enabled": False,
    }
    r = requests.post(sl_url("/email-accounts/save"), json=body, timeout=30)
    return r.json()


def sl_set_warmup(account_id, provider="google"):
    """Set warmup via internal save-warmup endpoint (full control over all settings).
    Uses the editable per-provider warmup profile (dashboard-configurable)."""
    prof = get_warmup_settings(provider)
    public_body = {
        "warmup_enabled": True,
        "total_warmup_per_day": prof["maxEmailPerDay"],
        "daily_rampup": prof["rampupValue"],
        "reply_rate_percentage": prof["replyRate"],
    }
    def _public_warmup():
        sl_rest_limiter.wait()
        r = requests.post(sl_url(f"/email-accounts/{account_id}/warmup"),
                          json=public_body, timeout=30)
        return r.json()
    result = _api_retry(_public_warmup)

    if SMARTLEAD_JWT:
        headers = sl_internal_headers()
        def _get_warmup_key():
            sl_rest_limiter.wait()
            wd = requests.get(
                f"{SMARTLEAD_INTERNAL_API}/email-account/fetch-warmup-details-by-email-account-id/{account_id}",
                headers=headers, timeout=30
            )
            return wd
        wd = _api_retry(_get_warmup_key)
        warmup_key = ""
        if wd.status_code == 200:
            warmup_key = wd.json().get("message", {}).get("warmup_key_id", "")

        if warmup_key:
            body = {
                "emailAccountId": str(account_id),
                "maxEmailPerDay": prof["maxEmailPerDay"],
                "isRampupEnabled": prof["isRampupEnabled"],
                "rampupValue": prof["rampupValue"],
                "warmupMinCount": prof["warmupMinCount"],
                "warmupMaxCount": prof["warmupMaxCount"],
                "replyRate": prof["replyRate"],
                "dailyReplyLimit": prof["dailyReplyLimit"],
                "autoAdjustWarmup": prof["autoAdjustWarmup"],
                "sendWarmupsOnlyOnWeekdays": prof["sendWarmupsOnlyOnWeekdays"],
                "useCustomDomain": False,
                "status": "ACTIVE",
                "warmupKeyId": warmup_key,
            }
            def _save_warmup():
                sl_rest_limiter.wait()
                return requests.post(
                    f"{SMARTLEAD_INTERNAL_API}/email-account/save-warmup",
                    headers=headers, json=body, timeout=30
                )
            r2 = _api_retry(_save_warmup)
            if r2.status_code == 200:
                result["full_config"] = True

    return result


# ─── SMARTLEAD INTERNAL API (tags, requires JWT) ───

def sl_internal_headers():
    return {
        "Authorization": f"Bearer {SMARTLEAD_JWT}",
        "Content-Type": "application/json",
    }


def sl_gql(query, variables=None):
    """Execute a GraphQL query against SmartLead's Hasura endpoint."""
    def _call():
        sl_gql_limiter.wait()
        body = {"query": query}
        if variables:
            body["variables"] = variables
        r = requests.post(SMARTLEAD_GQL, headers=sl_internal_headers(), json=body, timeout=30)
        return r.json()
    return _api_retry(_call)


def sl_get_all_tags():
    """Get all tags from SmartLead via GraphQL. Returns {name: {id, name, color}}."""
    result = sl_gql("{ tags { id name color } }")
    tags = result.get("data", {}).get("tags", [])
    return {t["name"]: t for t in tags}


def sl_create_tag(name, color="#D0FCB1"):
    """Create a new tag via GraphQL. Returns the tag dict with id."""
    mutation = """mutation createTag($object: tags_insert_input!) {
      insert_tags_one(object: $object) { id name color }
    }"""
    result = sl_gql(mutation, {"object": {"name": name, "color": color}})
    return result.get("data", {}).get("insert_tags_one", {})


def sl_pick_unique_color(existing_tags=None):
    """Pick a tag color not already used by any existing tag."""
    if existing_tags is None:
        existing_tags = sl_get_all_tags()
    used = {t.get("color", "").upper() for t in existing_tags.values()}
    for color in TAG_COLOR_PALETTE:
        if color.upper() not in used:
            return color
    # Fallback: generate a random-ish color if palette exhausted
    h = hashlib.md5(str(len(used)).encode()).hexdigest()[:6]
    return f"#{h}"


def sl_find_or_create_tag(name, color=None, existing_tags=None):
    """Find an existing tag by name (fuzzy) or create a new one with a unique color. Returns tag ID."""
    if existing_tags is None:
        existing_tags = sl_get_all_tags()
    # Exact match first
    if name in existing_tags:
        return existing_tags[name]["id"]
    # Fuzzy match: case-insensitive contains in either direction
    name_lower = name.lower().strip()
    best_match = None
    for tag_name, tag_data in existing_tags.items():
        tag_lower = tag_name.lower().strip()
        if tag_lower == name_lower:
            return tag_data["id"]
        if name_lower in tag_lower or tag_lower in name_lower:
            best_match = (tag_name, tag_data)
    if best_match:
        log.info(f"Fuzzy matched tag: '{name}' → existing '{best_match[0]}' (ID: {best_match[1]['id']})")
        return best_match[1]["id"]
    # No match — create new tag with a unique color
    if color is None:
        color = sl_pick_unique_color(existing_tags)
    tag = sl_create_tag(name, color)
    tag_id = tag.get("id")
    if tag_id:
        log.info(f"Created new tag: '{name}' (ID: {tag_id}, color: {color})")
        existing_tags[name] = {"id": tag_id, "name": name, "color": color}
    return tag_id


def sl_dedup_check():
    """Scan for duplicate tags and clients in SmartLead. Logs warnings and auto-deletes
    unused duplicate clients. Halts the pipeline if duplicate tags are found."""
    from collections import defaultdict, Counter

    # ── Check tags ──
    all_tags = sl_get_all_tags()
    tag_names = sorted(all_tags.keys(), key=str.lower)
    tag_dupes = []
    for i, n1 in enumerate(tag_names):
        for n2 in tag_names[i + 1:]:
            l1, l2 = n1.lower().strip(), n2.lower().strip()
            # Skip date tags (M/D/YY) — these are intentionally similar
            if "/" in l1 and "/" in l2:
                continue
            if l1 == l2 or l1 in l2 or l2 in l1:
                tag_dupes.append((n1, all_tags[n1]["id"], n2, all_tags[n2]["id"]))

    if tag_dupes:
        log.error("DUPLICATE TAGS FOUND — resolve before continuing:")
        for n1, id1, n2, id2 in tag_dupes:
            log.error(f"  '{n1}' (ID: {id1}) <-> '{n2}' (ID: {id2})")
        sys.exit(1)
    else:
        log.info("Tag dedup check: OK (no duplicates)")

    # ── Check clients ──
    try:
        sl_rest_limiter.wait()
        sl_clients = requests.get(
            f"{SMARTLEAD_API}/client?api_key={SMARTLEAD_KEY}", timeout=30
        ).json()
    except Exception as e:
        log.warning(f"Client dedup check skipped — API error: {e}")
        return

    client_dupes = []
    for i, c1 in enumerate(sl_clients):
        for c2 in sl_clients[i + 1:]:
            l1, l2 = c1["name"].lower().strip(), c2["name"].lower().strip()
            if l1 == l2 or l1 in l2 or l2 in l1:
                client_dupes.append((c1, c2))

    if client_dupes:
        log.warning("DUPLICATE CLIENTS FOUND — attempting auto-cleanup:")
        # Fetch account usage to determine which to keep
        all_accounts = []
        offset = 0
        while True:
            batch = sl_list_accounts(offset=offset, limit=100)
            if isinstance(batch, list):
                all_accounts.extend(batch)
                if len(batch) < 100:
                    break
                offset += 100
            else:
                break
        usage = Counter(a.get("client_id") for a in all_accounts if a.get("client_id"))

        for c1, c2 in client_dupes:
            u1, u2 = usage.get(c1["id"], 0), usage.get(c2["id"], 0)
            keep, remove = (c1, c2) if u1 >= u2 else (c2, c1)
            if usage.get(remove["id"], 0) > 0:
                log.error(
                    f"CANNOT auto-delete '{remove['name']}' (ID: {remove['id']}) — "
                    f"{usage[remove['id']]} accounts assigned. Resolve manually."
                )
                sys.exit(1)
            log.info(
                f"Deleting unused duplicate: '{remove['name']}' (ID: {remove['id']}), "
                f"keeping '{keep['name']}' (ID: {keep['id']}, "
                f"{u1 if keep == c1 else u2} accounts)"
            )
            sl_rest_limiter.wait()
            r = requests.post(
                f"{SMARTLEAD_INTERNAL_API}/client/delete",
                headers=sl_internal_headers(),
                json={"id": remove["id"]},
                timeout=30,
            )
            if r.status_code == 200:
                log.info("Deleted successfully")
            else:
                log.error(f"Delete failed: {r.status_code} {r.text[:200]}")
                sys.exit(1)
    else:
        log.info("Client dedup check: OK (no duplicates)")


def sl_tag_account(account_id, tag_ids, client_id=None):
    """Apply tags to an email account via the internal save-management-details endpoint."""
    sl_rest_limiter.wait()
    body = {"id": account_id, "tags": tag_ids, "clientId": client_id}
    r = requests.post(
        f"{SMARTLEAD_INTERNAL_API}/email-account/save-management-details",
        headers=sl_internal_headers(), json=body, timeout=30,
    )
    return r.json()


def sl_tag_accounts_bulk(account_ids, tag_ids, client_id=None):
    """Apply the same tags to multiple accounts. Returns (success_count, fail_count)."""
    success = 0
    fail = 0
    for acc_id in account_ids:
        result = sl_tag_account(acc_id, tag_ids, client_id)
        if result.get("ok"):
            success += 1
        else:
            fail += 1
            log.warning(f"Tag failed for {acc_id}: {result}")
    return success, fail


def sl_list_accounts(offset=0, limit=100):
    def _call():
        sl_rest_limiter.wait()
        url = f"{SMARTLEAD_API}/email-accounts/?api_key={SMARTLEAD_KEY}&offset={offset}&limit={limit}"
        r = requests.get(url, timeout=30)
        return r.json()
    return _api_retry(_call)


def sl_list_accounts_safe(offset=0, limit=100):
    """Like sl_list_accounts but returns None on 429 (caller uses cache fallback)."""
    sl_rest_limiter.wait()
    try:
        r = requests.get(
            f"{SMARTLEAD_API}/email-accounts/",
            params={"api_key": SMARTLEAD_KEY, "offset": offset, "limit": limit},
            timeout=30,
        )
        if r.status_code == 429:
            return None
        if r.status_code != 200 or not r.text.strip():
            return []
        data = r.json()
        return data if isinstance(data, list) else []
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
        return None
    except Exception:
        return []


def sl_get_account(account_id):
    def _call():
        sl_rest_limiter.wait()
        url = f"{SMARTLEAD_API}/email-accounts/{account_id}/?api_key={SMARTLEAD_KEY}"
        r = requests.get(url, timeout=30)
        return r.json()
    return _api_retry(_call)


def sl_update_account(account_id, data):
    sl_rest_limiter.wait()
    r = requests.post(sl_url(f"/email-accounts/{account_id}"), json=data, timeout=30)
    return r.json()


def sl_verify_warmup(account_id):
    """Verify warmup settings via internal API. Returns (ok, issues_dict)."""
    if not SMARTLEAD_JWT:
        return True, {}
    sl_rest_limiter.wait()
    headers = sl_internal_headers()
    r = requests.get(
        f"{SMARTLEAD_INTERNAL_API}/email-account/fetch-warmup-details-by-email-account-id/{account_id}",
        headers=headers, timeout=30,
    )
    if r.status_code != 200:
        return False, {"error": f"HTTP {r.status_code}"}
    data = r.json().get("message", {})
    checks = {
        "is_rampup_enabled": data.get("is_rampup_enabled") == True,
        "rampup_value": data.get("rampup_value") == 5,
        "daily_reply_limit": data.get("daily_reply_limit") == 15,
        "reply_rate": data.get("reply_rate") == 40,
        "status": data.get("status") == "ACTIVE",
    }
    issues = {k: data.get(k.replace("is_rampup", "is_rampup").replace("_enabled", "_enabled"))
              for k, v in checks.items() if not v}
    all_ok = all(checks.values())
    return all_ok, issues
