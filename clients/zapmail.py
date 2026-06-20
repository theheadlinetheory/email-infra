"""Zapmail API client — domains, mailboxes, tags, and export endpoints."""

import os
import time
import logging
import requests

from clients.smartlead import RateLimiter, _api_retry

log = logging.getLogger("zapmail")

# ─── CONSTANTS ───

ZAPMAIL_API = os.environ.get("ZAPMAIL_API", "https://api.zapmail.ai/api")
ZAPMAIL_KEY = os.environ.get("ZAPMAIL_API_KEY", "")

ZAPMAIL_TAG_COLORS = [
    "#2196F3", "#4CAF50", "#FF9800", "#9C27B0", "#F44336",
    "#00BCD4", "#E91E63", "#3F51B5", "#009688", "#FF5722",
    "#8BC34A", "#673AB7", "#CDDC39", "#795548", "#607D8B",
    "#FFC107", "#03A9F4", "#7C4DFF", "#FF6E40", "#64DD17",
]

# ─── RATE LIMITER ───

zm_rate_limiter = RateLimiter(max_requests=550, window_seconds=60)


# ─── HTTP HELPERS ───

def zm_headers(workspace_key=None):
    h = {
        "Content-Type": "application/json",
        "x-auth-zapmail": ZAPMAIL_KEY,
        "User-Agent": "tht-infra-automation/1.0"
    }
    if workspace_key:
        h["x-workspace-key"] = workspace_key
    h["x-service-provider"] = "GOOGLE"
    return h


def zm_get(path, workspace_key=None):
    def _call():
        zm_rate_limiter.wait()
        r = requests.get(f"{ZAPMAIL_API}{path}", headers=zm_headers(workspace_key), timeout=30)
        try:
            return r.json()
        except Exception:
            return {"_raw_status": r.status_code, "_raw_text": r.text[:500]}
    return _api_retry(_call)


def zm_post(path, body=None, workspace_key=None):
    def _call():
        zm_rate_limiter.wait()
        r = requests.post(f"{ZAPMAIL_API}{path}", headers=zm_headers(workspace_key),
                          json=body or {}, timeout=60)
        try:
            return r.json()
        except Exception:
            return {"_raw_status": r.status_code, "_raw_text": r.text[:500]}
    return _api_retry(_call)


def zm_put(path, body=None, workspace_key=None):
    def _call():
        zm_rate_limiter.wait()
        r = requests.put(f"{ZAPMAIL_API}{path}", headers=zm_headers(workspace_key),
                         json=body or {}, timeout=30)
        try:
            return r.json()
        except Exception:
            return {"_raw_status": r.status_code, "_raw_text": r.text[:500]}
    return _api_retry(_call)


# ─── WORKSPACE / DOMAINS ───

def zm_list_workspaces():
    return zm_get("/v2/workspaces")


def zm_list_domains(workspace_key=None):
    """List all domains, handling Zapmail's paginated {data: {domains: [...]}} response."""
    all_domains = []
    page = 1
    while True:
        result = zm_get(f"/v2/domains?page={page}", workspace_key)
        if isinstance(result, dict) and "data" in result:
            domains = result["data"].get("domains", [])
            all_domains.extend(domains)
            total_pages = result["data"].get("totalPages", 1)
            if page >= total_pages:
                break
            page += 1
        else:
            break
    return all_domains


def zm_ai_domain_finder(keywords, count=10):
    """Use Zapmail's AI to generate available domain names."""
    body = {"keywords": keywords, "count": count}
    return zm_post("/v2/domains/ai-finder", body)


def zm_check_domain_availability_batch(domains):
    """Check availability of multiple domains at once (max 20)."""
    body = {"domains": domains}
    return zm_post("/v2/domains/available/batch", body)


def zm_connect_domains(domain_names, workspace_key=None):
    """Upload/connect existing domains to Zapmail (NOT purchase — domains already owned on Spaceship).
    Endpoint: POST /v2/domains/connect-domain (batch, but unreliable for newly registered domains)
    Body: {domainNames: ["domain1.co", "domain2.co"]}
    NS must be set to CloudNS before calling this. Poll this endpoint to check status.
    """
    body = {"domainNames": domain_names}
    return zm_post("/v2/domains/connect-domain", body, workspace_key)


def zm_connect_domain_single(domain_name, workspace_key=None):
    """Connect a single domain to Zapmail by passing NS explicitly.
    Endpoint: POST /v2/domains/connect
    Body: {domainName: "domain.co", nameServers: "ns1,ns2,ns3,ns4"}
    This is the endpoint the Zapmail UI uses — more reliable than connect-domain for new domains.
    """
    ns_str = "pns61.cloudns.net,pns62.cloudns.com,pns63.cloudns.net,pns64.cloudns.uk"
    body = {"domainName": domain_name, "nameServers": ns_str}
    return zm_post("/v2/domains/connect", body, workspace_key)


def zm_find_domain(domain_name, workspace_key=None):
    """Find a domain by name in Zapmail. Returns domain dict or None."""
    all_domains = zm_list_domains(workspace_key)
    for d in all_domains:
        if d.get("domain") == domain_name:
            return d
    return None


def zm_wait_for_domains_active(domain_names, workspace_key=None, timeout_minutes=120, poll_interval=30):
    """Poll connect-domain endpoint + domain list until all domains are ACTIVE.
    Returns dict of {domain_name: domain_dict} for domains that went ACTIVE.
    """
    start = time.time()
    deadline = start + (timeout_minutes * 60)
    attempt = 0
    active_domains = {}
    remaining = set(domain_names)

    while remaining and time.time() < deadline:
        attempt += 1
        elapsed = int(time.time() - start)

        # Re-poll via connect-domain endpoint (triggers Zapmail to re-check DNS)
        connect_result = zm_connect_domains(list(remaining), workspace_key)
        connect_statuses = {}
        if isinstance(connect_result, dict) and "data" in connect_result:
            connect_statuses = connect_result.get("data", {}).get("domains", {})

        # Also check the domain list for ACTIVE status
        all_domains = zm_list_domains(workspace_key)
        domain_map = {d.get("domain", ""): d for d in all_domains}

        newly_active = []
        for dn in list(remaining):
            # Check domain list
            if dn in domain_map and domain_map[dn].get("status") == "ACTIVE":
                active_domains[dn] = domain_map[dn]
                newly_active.append(dn)
                remaining.discard(dn)
                continue

            # Log connect-domain status
            cs = connect_statuses.get(dn, "NOT_IN_RESPONSE")
            if cs == "SUCCESS":
                # Re-fetch to get domain ID
                d = zm_find_domain(dn, workspace_key)
                if d:
                    active_domains[dn] = d
                    newly_active.append(dn)
                    remaining.discard(dn)

        if newly_active:
            log.info(f"  [{elapsed}s] Now ACTIVE: {', '.join(newly_active)}")

        if remaining:
            statuses = {dn: connect_statuses.get(dn, "UNKNOWN") for dn in remaining}
            log.info(f"  [{elapsed}s] Waiting (check #{attempt}): {statuses}")
            time.sleep(poll_interval)

    if remaining:
        log.error(f"  Timed out waiting for: {', '.join(remaining)}")

    return active_domains


# ─── MAILBOXES ───

def zm_buy_addon_mailboxes(quantity, workspace_key=None):
    """Buy add-on mailbox slots. Uses wallet balance ($3/mailbox on Pro plan).
    Endpoint: POST /v2/wallet/buy-addon-mailboxes?quantity=N
    """
    return zm_post(f"/v2/wallet/buy-addon-mailboxes?quantity={quantity}", {}, workspace_key)


def zm_create_mailboxes(domain_id, domain_name, mailbox_specs, workspace_key=None):
    """Create mailboxes on a domain.

    mailbox_specs: list of dicts with firstName, lastName, mailboxUsername
    Payload format: {domainId: [{firstName, lastName, mailboxUsername, domainName}, ...]}
    """
    mailboxes = [{
        "firstName": m["firstName"],
        "lastName": m["lastName"],
        "mailboxUsername": m["mailboxUsername"],
        "domainName": domain_name,
    } for m in mailbox_specs]
    body = {domain_id: mailboxes}
    return zm_post("/v2/mailboxes", body, workspace_key)


def zm_list_mailboxes(workspace_key=None, domain_id=None):
    path = "/v2/mailboxes"
    if domain_id:
        path += f"?domainId={domain_id}"
    return zm_get(path, workspace_key)


def zm_update_mailbox(mailbox_id, data, workspace_key=None):
    return zm_put(f"/v2/mailboxes/{mailbox_id}", data, workspace_key)


# ─── CONFIG / TAGS ───

def zm_set_forwarding(domain_ids, forward_to, workspace_key=None):
    """Set domain forwarding. domain_ids is a list.
    Endpoint: POST /v2/domains/forwarding
    Body: {domainIds: [...], forwardTo: "https://..."}
    """
    body = {"domainIds": domain_ids, "forwardTo": forward_to}
    return zm_post("/v2/domains/forwarding", body, workspace_key)


def zm_pick_unique_color(workspace_key=None):
    """Pick a tag color not already in use by existing Zapmail tags."""
    existing = zm_list_domain_tags(workspace_key)
    tag_list = existing.get("data", []) if isinstance(existing, dict) else []
    used_colors = {t.get("tagColor", "").upper() for t in tag_list}
    for color in ZAPMAIL_TAG_COLORS:
        if color.upper() not in used_colors:
            return color
    # All preset colors used — generate a random one
    import random
    return f"#{random.randint(0, 0xFFFFFF):06X}"


def zm_create_domain_tag(tag_name, tag_color=None, workspace_key=None):
    """Create a domain tag with a unique color."""
    if tag_color is None:
        tag_color = zm_pick_unique_color(workspace_key)
    body = [{"name": tag_name, "tagColor": tag_color}]
    return zm_post("/v2/domains/tags", body, workspace_key)


def zm_assign_domain_tag(domain_ids, tag_ids, workspace_key=None):
    """Assign tags to domains.
    Endpoint: POST /v2/domains/assign-tag
    Body: {domainIds: [...], tagIds: [...]}
    """
    body = {"domainIds": domain_ids, "tagIds": tag_ids}
    return zm_post("/v2/domains/assign-tag", body, workspace_key)


def zm_list_domain_tags(workspace_key=None):
    return zm_get("/v2/domains/tags", workspace_key)


# ─── EXPORT ───

def zm_add_third_party_account(email, password, app="SMARTLEAD"):
    body = {"email": email, "password": password, "app": app}
    return zm_post("/v2/exports/accounts/third-party", body)


def zm_export_mailboxes(apps, mailbox_ids=None, contains=None):
    body = {"apps": apps}
    if mailbox_ids:
        body["ids"] = mailbox_ids
    if contains:
        body["contains"] = contains
    return zm_post("/v2/exports/mailboxes", body)


# ─── WORKSPACE HELPER ───

def zm_get_workspace_id():
    """Get the primary workspace ID."""
    result = zm_list_workspaces()
    if isinstance(result, dict) and "data" in result:
        data = result["data"]
        if isinstance(data, dict) and "currentWorkspace" in data:
            return data["currentWorkspace"]["id"]
        if isinstance(data, list) and data:
            return data[0].get("id", "")
    return ""
