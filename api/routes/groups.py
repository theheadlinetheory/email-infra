"""Groups routes: swap, assign, unassign, assign-generic-to-client, update-forwarding."""

import os
import json
from flask import Blueprint, request, jsonify, make_response
from api.helpers import _check_auth, _get_cache, _cors
from clients.smartlead import sl_rest_limiter

groups_bp = Blueprint("groups", __name__)


def _sl_request(method, url, **kwargs):
    """SmartLead API request with rate limiting and retry on 429."""
    import time
    import requests as req
    for attempt in range(3):
        sl_rest_limiter.wait()
        r = getattr(req, method)(url, **kwargs)
        if r.status_code != 429:
            return r
        time.sleep(5 * (attempt + 1))
    return r


def _update_cache_campaigns(group_name, campaign_id, campaign_name, action):
    """Patch overview_v2 cache after assign/unassign so changes persist."""
    import db as store
    try:
        data, _ = store.cache_get("overview_v2")
        if not data:
            return
        for section in ["acquisition_groups", "generic_groups"]:
            for g in (data.get(section) or []):
                if g.get("name") != group_name:
                    continue
                camps = g.get("campaigns", [])
                if action == "remove":
                    g["campaigns"] = [c for c in camps if c.get("id") != campaign_id]
                elif action == "add":
                    if not any(c.get("id") == campaign_id for c in camps):
                        status = "ACTIVE"
                        for s in (data.get("acq_campaign_stats") or []):
                            if s.get("id") == campaign_id:
                                status = s.get("status", "ACTIVE")
                                break
                        camps.append({"id": campaign_id, "name": campaign_name,
                                      "status": status, "accounts": len(g.get("account_details", []))})
                        g["campaigns"] = camps
                for a in (g.get("account_details") or []):
                    names = a.get("campaign_names", [])
                    if action == "add" and campaign_name not in names:
                        names.append(campaign_name)
                    elif action == "remove" and campaign_name in names:
                        names.remove(campaign_name)
                    a["campaign_names"] = names
                    a["in_campaign"] = len(names) > 0
        store.cache_patch("overview_v2", data)
    except Exception:
        pass


def _get_campaign_name(campaign_id):
    """Look up campaign name from cached acq_campaign_stats."""
    try:
        data, _ = _get_cache("overview_v2")
        if not data:
            return str(campaign_id)
        for c in (data.get("acq_campaign_stats") or []):
            if c.get("id") == campaign_id:
                return c.get("name", str(campaign_id))
    except Exception:
        pass
    return str(campaign_id)


def _resolve_group_account_ids(group_name, campaign_id=None):
    """Read SmartLead account IDs from cached account_details."""
    try:
        data, _ = _get_cache("overview_v2")
    except Exception as e:
        return None, f"Cache error: {e}"
    if not data:
        return None, "No cached data"
    account_ids = []
    for section in ["acquisition_groups", "generic_groups"]:
        for g in (data.get(section) or []):
            if g.get("name") == group_name:
                for a in (g.get("account_details") or []):
                    if a.get("id"):
                        account_ids.append(a["id"])
    if not account_ids:
        all_names = [g.get("name") for s in ["acquisition_groups", "generic_groups"] for g in (data.get(s) or [])]
        return None, f"No account IDs for '{group_name}'. Groups: {all_names}"
    return account_ids, None


@groups_bp.route("/api/swap-group", methods=["POST", "OPTIONS"])
def swap_group():
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    body = request.get_json(silent=True) or {}
    client_name = body.get("client_name", "").strip()
    if not client_name:
        return _cors(jsonify({"error": "client_name required"})), 400
    try:
        import dashboard
        result = dashboard.swap_client_group(client_name)
        return _cors(jsonify(result)), 200 if result.get("ok") else 400
    except Exception as e:
        return _cors(jsonify({"error": str(e)})), 500


@groups_bp.route("/api/assign-group", methods=["POST", "OPTIONS"])
def assign_group():
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    body = request.get_json(silent=True) or {}
    group_name = body.get("group_name", "")
    campaign_id = body.get("campaign_id")
    if not group_name or not campaign_id:
        return _cors(jsonify({"error": "group_name and campaign_id required"})), 400
    sl_key = os.environ.get("SMARTLEAD_API_KEY", "")
    if not sl_key:
        return _cors(jsonify({"error": "SMARTLEAD_API_KEY not configured"})), 500
    account_ids, err = _resolve_group_account_ids(group_name)
    if err:
        return _cors(jsonify({"error": err})), 404 if "No account" in err else 500
    sl = "https://server.smartlead.ai/api/v1"
    r = _sl_request("post", f"{sl}/campaigns/{campaign_id}/email-accounts?api_key={sl_key}",
                    json={"email_account_ids": account_ids}, timeout=30)
    if r.status_code == 200:
        camp_name = _get_campaign_name(campaign_id)
        _update_cache_campaigns(group_name, campaign_id, camp_name, "add")
        return _cors(jsonify({"ok": True, "assigned": len(account_ids),
                              "message": f"Assigned {len(account_ids)} accounts. REMINDER: Reallocate inboxes in SmartLead."}))
    return _cors(jsonify({"error": f"SmartLead returned {r.status_code}"})), 502


@groups_bp.route("/api/unassign-group", methods=["POST", "OPTIONS"])
def unassign_group():
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    body = request.get_json(silent=True) or {}
    group_name = body.get("group_name", "")
    campaign_id = body.get("campaign_id")
    if not group_name or not campaign_id:
        return _cors(jsonify({"error": "group_name and campaign_id required"})), 400
    sl_key = os.environ.get("SMARTLEAD_API_KEY", "")
    if not sl_key:
        return _cors(jsonify({"error": "SMARTLEAD_API_KEY not configured"})), 500

    import requests as req
    import time as _time
    sl = "https://server.smartlead.ai/api/v1"

    cache_ids, _ = _resolve_group_account_ids(group_name)
    cache_ids = set(cache_ids or [])

    live_ids = set()
    jwt = os.environ.get("SMARTLEAD_JWT", "").strip()
    gql_url = os.environ.get("SMARTLEAD_GQL", "https://fe-gql.smartlead.ai/v1/graphql").strip()
    if jwt:
        try:
            sl_h = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json"}
            tags_r = req.post(gql_url, headers=sl_h,
                              json={"query": "{ tags { id name } }"}, timeout=15)
            tag_id = None
            for t in tags_r.json().get("data", {}).get("tags", []):
                if t.get("name", "").lower() == group_name.lower():
                    tag_id = t["id"]
                    break
            if tag_id:
                mappings_r = req.post(gql_url, headers=sl_h,
                    json={"query": "query($tid: Int!) { email_account_tag_mappings(where: {tag_id: {_eq: $tid}}) { email_account_id } }",
                          "variables": {"tid": tag_id}}, timeout=15)
                for m in mappings_r.json().get("data", {}).get("email_account_tag_mappings", []):
                    live_ids.add(m["email_account_id"])
        except Exception:
            pass

    account_ids = list(cache_ids | live_ids)
    if not account_ids:
        return _cors(jsonify({"error": f"No account IDs found for '{group_name}'"})), 404

    r = _sl_request("delete", f"{sl}/campaigns/{campaign_id}/email-accounts?api_key={sl_key}",
                    headers={"Content-Type": "application/json"},
                    data=json.dumps({"email_account_ids": account_ids}), timeout=30)
    if r.status_code != 200:
        return _cors(jsonify({"error": f"SmartLead returned {r.status_code}"})), 502

    stragglers = []
    try:
        _time.sleep(2)
        camp_r = _sl_request("get", f"{sl}/campaigns/{campaign_id}/email-accounts?api_key={sl_key}", timeout=15)
        if camp_r.status_code == 200:
            camp_accts = camp_r.json()
            if isinstance(camp_accts, list):
                id_set = set(account_ids)
                stragglers = [a.get("id") for a in camp_accts if a.get("id") in id_set]
                if stragglers:
                    _sl_request("delete", f"{sl}/campaigns/{campaign_id}/email-accounts?api_key={sl_key}",
                                headers={"Content-Type": "application/json"},
                                data=json.dumps({"email_account_ids": stragglers}), timeout=30)
    except Exception:
        pass

    camp_name = _get_campaign_name(campaign_id)
    _update_cache_campaigns(group_name, campaign_id, camp_name, "remove")
    msg = f"Removed {len(account_ids)} accounts"
    if stragglers:
        msg += f" ({len(stragglers)} required retry)"
    msg += ". REMINDER: Reallocate inboxes in SmartLead."
    return _cors(jsonify({"ok": True, "removed": len(account_ids),
                          "source": f"cache={len(cache_ids)}, live_tag={len(live_ids)}",
                          "stragglers_retried": len(stragglers), "message": msg}))


@groups_bp.route("/api/assign-generic-to-client", methods=["POST", "OPTIONS"])
def assign_generic_to_client():
    """Convert a generic reserve group into a client group by re-tagging accounts."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import db as store
        body = request.get_json(silent=True) or {}
        group_name = body.get("group_name", "")
        client_name = body.get("client_name", "").strip()
        ab = body.get("ab", "A").upper()
        if not group_name or not client_name:
            return _cors(jsonify({"error": "group_name and client_name required"})), 400
        if ab not in ("A", "B"):
            return _cors(jsonify({"error": "ab must be A or B"})), 400

        jwt = os.environ.get("SMARTLEAD_JWT", "").strip()
        gql_url = os.environ.get("SMARTLEAD_GQL", "").strip()
        sl_key = os.environ.get("SMARTLEAD_API_KEY", "").strip()
        if not jwt or not gql_url:
            return _cors(jsonify({"error": "SMARTLEAD_JWT and SMARTLEAD_GQL required"})), 500

        sl_headers = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json"}
        sl_internal = "https://server.smartlead.ai/api"

        account_ids, err = _resolve_group_account_ids(group_name)
        if err:
            return _cors(jsonify({"error": err})), 404

        def _gql(query, variables=None):
            import requests as _req
            r = _req.post(gql_url, headers=sl_headers,
                          json={"query": query, "variables": variables or {}}, timeout=30)
            return r.json()

        all_tags_resp = _gql("{ tags { id name color } }")
        all_tags = {t["name"]: t for t in all_tags_resp.get("data", {}).get("tags", [])}

        import re as _re
        def _norm_tag(n):
            s = n.lower().strip()
            prev = ''
            while prev != s:
                prev = s
                s = _re.sub(r'\s+(group|llc|inc\.?|construction|landscaping|lawn\s*care|hvac|'
                           r'land\s*care|scapes|landscape|heating\s*&?\s*air.*|'
                           r'lawn\s*solutions|land\s*solutions|&\s*design|conditioning)\s*$',
                           '', s, flags=_re.IGNORECASE)
                s = _re.sub(r'[,.\s&]+$', '', s).strip()
            return _re.sub(r'\s+', ' ', s)

        def _find_existing_client_tag(client_name, ab):
            """Find existing tag matching this client + A/B by normalized name."""
            cn = _norm_tag(client_name)
            suffix = f" {ab.upper()}"
            for tn, td in all_tags.items():
                if not tn.upper().endswith(suffix):
                    continue
                tag_base = tn[:-(len(suffix))].strip()
                if _norm_tag(tag_base) == cn:
                    return td["id"], tn
            return None, None

        existing_tag_id, existing_tag_name = _find_existing_client_tag(client_name, ab)

        if existing_tag_id:
            new_tag_name = existing_tag_name
            client_tag_id = existing_tag_id
        else:
            new_tag_name = f"{client_name} Group {ab}"
            palette = ["#FF6B6B","#FF8E72","#FFA94D","#FFD43B","#A9E34B","#51CF66","#20C997",
                       "#22B8CF","#339AF0","#5C7CFA","#7950F2","#BE4BDB","#E64980","#F06595"]
            used = {t.get("color") for t in all_tags.values()}
            color = next((c for c in palette if c not in used), "#D0FCB1")
            mutation = """mutation createTag($object: tags_insert_input!) {
              insert_tags_one(object: $object) { id name color }
            }"""
            result = _gql(mutation, {"object": {"name": new_tag_name, "color": color}})
            tag = result.get("data", {}).get("insert_tags_one", {})
            client_tag_id = tag.get("id")
            if client_tag_id:
                all_tags[new_tag_name] = tag

        ZAPMAIL_TAG_ID = 262254
        client_tag_id = client_tag_id
        if not client_tag_id:
            return _cors(jsonify({"error": f"Failed to find/create tag '{new_tag_name}'"})), 500

        import re
        date_pattern = re.compile(r'^\d{1,2}/\d{1,2}/\d{2,4}$')
        id_set = set(account_ids)
        acct_tags = {}
        offset = 0
        while True:
            resp = _gql(
                '{ email_account_tag_mappings(limit: 1000, offset: %d) '
                '{ email_account_id tag { id name } } }' % offset
            )
            rows = (resp or {}).get("data", {}).get("email_account_tag_mappings", [])
            for row in rows:
                aid = row["email_account_id"]
                if aid in id_set:
                    tag = row.get("tag", {})
                    acct_tags.setdefault(aid, []).append(tag)
            if len(rows) < 1000:
                break
            offset += 1000

        import requests as _req
        import time
        tagged = 0
        tag_errors = []
        for acc_id in account_ids:
            existing = acct_tags.get(acc_id, [])
            date_tag_id = None
            for t in existing:
                if date_pattern.match(t.get("name", "")):
                    date_tag_id = t["id"]
                    break
            tag_ids = [ZAPMAIL_TAG_ID, client_tag_id]
            if date_tag_id:
                tag_ids.append(date_tag_id)
            for attempt in range(3):
                r = _req.post(f"{sl_internal}/email-account/save-management-details",
                              headers=sl_headers,
                              json={"id": acc_id, "tags": tag_ids}, timeout=30)
                if r.status_code != 429:
                    break
                time.sleep(5 * (attempt + 1))
            if r.status_code == 200:
                tagged += 1
            else:
                tag_errors.append({"id": acc_id, "status": r.status_code, "body": r.text[:100]})

        time.sleep(2)
        verify_resp = _gql(
            "query($tid: Int!) { email_account_tag_mappings(where: {tag_id: {_eq: $tid}}) { email_account_id } }",
            {"tid": client_tag_id}
        )
        verified_ids = {m["email_account_id"] for m in
                        (verify_resp.get("data") or {}).get("email_account_tag_mappings", [])}
        verified = len(set(account_ids) & verified_ids)
        missing = [aid for aid in account_ids if aid not in verified_ids]

        # ── Zapmail forwarding domain update ──
        forwarding_domain = body.get("forwarding_domain", "").strip()
        forwarding_result = {"updated": False}
        if forwarding_domain:
            try:
                fwd_url = forwarding_domain if forwarding_domain.startswith("http") else f"https://{forwarding_domain}"
                zm_key = os.environ.get("ZAPMAIL_API_KEY", "").strip()
                if zm_key:
                    zm_hdrs = {"Content-Type": "application/json", "x-auth-zapmail": zm_key, "x-service-provider": "GOOGLE"}
                    # Extract domains from cached account_details (avoids N individual API calls)
                    acct_domains = set()
                    cache_data, _ = store.cache_get("overview_v2")
                    if cache_data:
                        for section in ["generic_groups", "acquisition_groups"]:
                            for g in (cache_data.get(section) or []):
                                if g.get("name") == group_name:
                                    for a in (g.get("account_details") or []):
                                        email = a.get("email", "")
                                        if "@" in email:
                                            acct_domains.add(email.split("@")[-1])
                    if acct_domains:
                        all_zm_domains = []
                        page = 1
                        while True:
                            zr = _req.get(f"https://api.zapmail.ai/api/v2/domains?page={page}",
                                          headers=zm_hdrs, timeout=30)
                            zdata = zr.json() if zr.status_code == 200 else {}
                            domains_page = zdata.get("data", {}).get("domains", [])
                            all_zm_domains.extend(domains_page)
                            if page >= zdata.get("data", {}).get("totalPages", 1):
                                break
                            page += 1
                        zm_domain_ids = [d["id"] for d in all_zm_domains if d.get("domain") in acct_domains]
                        if zm_domain_ids:
                            fr = _req.post("https://api.zapmail.ai/api/v2/domains/forwarding",
                                           headers=zm_hdrs,
                                           json={"domainIds": zm_domain_ids, "forwardTo": fwd_url},
                                           timeout=30)
                            forwarding_result = {"updated": fr.status_code == 200,
                                                 "domains": len(zm_domain_ids),
                                                 "forward_to": fwd_url}
            except Exception as fwd_err:
                forwarding_result = {"updated": False, "error": str(fwd_err)}

        data_cache, _ = store.cache_get("overview_v2")
        if data_cache:
            generic_groups = data_cache.get("generic_groups", [])
            moved_group = None
            for i, g in enumerate(generic_groups):
                if g.get("name") == group_name:
                    moved_group = generic_groups.pop(i)
                    break
            if moved_group:
                moved_group["name"] = new_tag_name
                clients = data_cache.get("clients", [])
                existing_client = None
                for c in clients:
                    if c.get("name", "").lower() == client_name.lower():
                        existing_client = c
                        break
                if existing_client:
                    if ab == "A":
                        existing_client["group_a"] = moved_group
                        existing_client["group_a_count"] = moved_group.get("accounts", 0)
                    else:
                        existing_client["group_b"] = moved_group
                        existing_client["group_b_count"] = moved_group.get("accounts", 0)
                    existing_client["accounts"] = existing_client.get("group_a_count", 0) + existing_client.get("group_b_count", 0)
                else:
                    new_client = {
                        "name": client_name,
                        "accounts": moved_group.get("accounts", 0),
                        "total_domains": moved_group.get("total_domains", 0),
                        "daily_capacity": moved_group.get("daily_capacity", 0),
                        "group_a_count": moved_group.get("accounts", 0) if ab == "A" else 0,
                        "group_b_count": moved_group.get("accounts", 0) if ab == "B" else 0,
                        "group_a": moved_group if ab == "A" else None,
                        "group_b": moved_group if ab == "B" else None,
                        "account_details": moved_group.get("account_details", []),
                    }
                    clients.append(new_client)
                data_cache["generic_groups"] = generic_groups
                data_cache["clients"] = clients
                store.cache_patch("overview_v2", data_cache)

        return _cors(jsonify({
            "ok": verified == len(account_ids),
            "tagged": tagged,
            "verified": verified,
            "total": len(account_ids),
            "new_tag": new_tag_name,
            "missing": len(missing),
            "errors": tag_errors[:5] if tag_errors else [],
            "forwarding": forwarding_result,
        }))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500


@groups_bp.route("/api/update-forwarding", methods=["POST", "OPTIONS"])
def update_forwarding():
    """Update Zapmail forwarding domain for a specific client's domains."""
    if request.method == "OPTIONS":
        return _cors(make_response("", 200))
    if not _check_auth():
        return _cors(jsonify({"error": "Unauthorized"})), 401
    try:
        import db as store
        import requests as _req
        body = request.get_json(silent=True) or {}
        client_name = body.get("client_name", "").strip()
        forwarding_domain = body.get("forwarding_domain", "").strip()
        if not client_name or not forwarding_domain:
            return _cors(jsonify({"error": "client_name and forwarding_domain required"})), 400
        fwd_url = forwarding_domain if forwarding_domain.startswith("http") else f"https://{forwarding_domain}"
        zm_key = os.environ.get("ZAPMAIL_API_KEY", "").strip()
        if not zm_key:
            return _cors(jsonify({"error": "ZAPMAIL_API_KEY not configured"})), 500
        zm_hdrs = {"Content-Type": "application/json", "x-auth-zapmail": zm_key, "x-service-provider": "GOOGLE"}
        # Get all account emails for this client from cache
        acct_domains = set()
        data, _ = store.cache_get("overview_v2")
        if data:
            for c in (data.get("clients") or []):
                if c.get("name", "").lower().strip() == client_name.lower().strip():
                    for grp_key in ("group_a", "group_b"):
                        grp = c.get(grp_key)
                        if grp:
                            for a in (grp.get("account_details") or []):
                                email = a.get("email", "")
                                if "@" in email:
                                    acct_domains.add(email.split("@")[-1])
                    for a in (c.get("account_details") or []):
                        email = a.get("email", "")
                        if "@" in email:
                            acct_domains.add(email.split("@")[-1])
        if not acct_domains:
            return _cors(jsonify({"error": f"No domains found for client '{client_name}'"})), 404
        # Look up Zapmail domain IDs
        all_zm_domains = []
        page = 1
        while True:
            zr = _req.get(f"https://api.zapmail.ai/api/v2/domains?page={page}",
                          headers=zm_hdrs, timeout=30)
            zdata = zr.json() if zr.status_code == 200 else {}
            domains_page = zdata.get("data", {}).get("domains", [])
            all_zm_domains.extend(domains_page)
            if page >= zdata.get("data", {}).get("totalPages", 1):
                break
            page += 1
        zm_domain_ids = [d["id"] for d in all_zm_domains if d.get("domain") in acct_domains]
        if not zm_domain_ids:
            return _cors(jsonify({"error": f"No Zapmail domains found matching: {sorted(acct_domains)}"})), 404
        fr = _req.post("https://api.zapmail.ai/api/v2/domains/forwarding",
                       headers=zm_hdrs,
                       json={"domainIds": zm_domain_ids, "forwardTo": fwd_url},
                       timeout=30)
        return _cors(jsonify({
            "ok": fr.status_code == 200,
            "domains_updated": len(zm_domain_ids),
            "domain_names": sorted(acct_domains),
            "forward_to": fwd_url,
        }))
    except Exception as e:
        import traceback
        return _cors(jsonify({"error": str(e), "trace": traceback.format_exc()})), 500
