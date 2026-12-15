"""The cold-calling inbox: one contact@<brand>.info mailbox per client.

When Aidan closes a client with "Include cold calling" ticked, the CRM's Won
modal calls `start()`. It buys one .info domain, connects it to Zapmail and
opens a buy-order for a single `contact@` mailbox. That is the inbox a cold-call
lead's follow-up email goes from (the CRM's `clients.cold_call_email`).

The rest — DNS, the mailbox, forwarding, Zapmail tag, SmartLead export, tags,
profile picture — is the ordinary buy_provision step machine. It takes
an hour or more, so nobody waits on it: `advance_all()` is called on a schedule
(.github/workflows/cold-call-inbox.yml) and pushes every unfinished
cold-calling order as far as it will go.

Built exactly like the seven made by hand on 2026-10-27 (contact@woodyslandcare
.info and the rest), which Tim pointed at as the template:
  - domain: the client's own website name on .info
  - mailbox name: the COMPANY name, split brand / trade ("Woody's" / "Land
    Care"), never Sean Reynolds; SmartLead's from_name follows it
  - photo: the client's logo (client_logo.py)
  - Zapmail: forwarded to their website, filed under their Zapmail tag
  - SmartLead: tags [client, "Zapmail", M/D/YY], assigned to their SmartLead
    client, and no Group tag, so it never joins a campaign
  - warm-up OFF, always (Tim, 2026-10-31). buy_provision skips the warmup step
    for contact@, setup.sl_set_warmup refuses it, and `enforce_warmup_off()`
    switches it back off hourly if anything — the SmartLead UI included — turns
    it on.
"""
from __future__ import annotations

import re
import time

import buy_inboxes as bi
import buy_provision as bp
import setup as S

PURPOSE = "cold_call_contact"
USERNAME = "contact"
TLD = "info"
# The words a company name's trade half starts at: "Mighty Oak | Landscaping",
# "GM | Landscaping & Design", "Clear | Heating & Air".
TRADE = {
    "landscape", "landscapes", "landscaping", "landcare", "land", "lawn", "lawncare",
    "care", "heating", "air", "hvac", "plumbing", "refrigeration", "lighting",
    "lights", "christmas", "holiday", "services", "service", "property", "outdoors",
    "outdoor", "design", "snow", "tree", "trees", "irrigation", "pave", "paving",
    "excavation", "excavations", "construction", "roofing", "electric", "electrical",
    "environmental", "solutions", "gardening", "garden", "maintenance", "pest",
    "pool", "pools", "cleaning", "exterior", "contracting", "group", "companies",
}
_LEGAL_TAIL = re.compile(r"[\s,]+(llc|l\.l\.c\.|inc\.?|ltd\.?|corp\.?|co\.?|limited)\s*$", re.I)

# One scheduled call must answer inside Vercel's 300s.
ADVANCE_BUDGET_SECONDS = 220

# enforce_warmup_off() reads the whole fleet (~15 calls), so not every 15 minutes.
WARMUP_OFF_KEY = "cold_call_warmup_off"
WARMUP_OFF_EVERY_SECONDS = 3600


def display_name(client_name: str) -> str:
    """"Clear Heating & Air, Inc." -> "Clear Heating & Air"; "Gm Landscaping"
    -> "GM Landscaping" (the CRM title-cases initialisms)."""
    n = (client_name or "").strip()
    while _LEGAL_TAIL.search(n):
        n = _LEGAL_TAIL.sub("", n).strip()
    words = []
    for w in n.split():
        core = re.sub(r"[^A-Za-z]", "", w)
        if core.lower() == "hvac" or (2 <= len(core) <= 3 and not re.search(r"[aeiouy]", core, re.I)):
            w = w.upper()
        words.append(w)
    return " ".join(words)


def sender_name(client_name: str, website: str = "") -> dict:
    """The mailbox's first/last name: the company name, split brand / trade."""
    words = display_name(client_name).split()
    if not words:
        return {}
    cut = next((i for i, w in enumerate(words)
                if i >= 1 and re.sub(r"[^a-z]", "", w.lower()) in TRADE), None)
    if cut is None and len(words) >= 2:
        cut = 1
    if cut is not None:
        return {"firstName": " ".join(words[:cut]), "lastName": " ".join(words[cut:])}
    # One word ("Timesavers"): the trade from their domain if it carries one
    # (timesaverslandscaping), else a neutral "Team".
    # Only a trade word counts: managemowedcoloradosprings.com would otherwise
    # name the mailbox "ManageMowed Coloradosprings".
    one = words[0]
    rest = whole_brand(website)[len(one):] if whole_brand(website).startswith(one.lower()) else ""
    return {"firstName": one, "lastName": rest.title() if rest in TRADE else "Team"}


def date_tag(today=None) -> str:
    """SmartLead's batch tag, M/D/YY like "10/27/26" (setup.py's format)."""
    import datetime as _dt
    d = today or _dt.date.today()
    return f"{d.month}/{d.day}/{d.strftime('%y')}"


def normalise_site(website: str) -> str:
    """Zapmail forwarding wants a full URL; the CRM holds 'lightdmv.com'."""
    # The CRM sometimes holds a deep link ("…com/#areas"); forward to the site.
    w = re.split(r"[#?]", (website or "").strip())[0].rstrip("/")
    if not w:
        return ""
    return w if re.match(r"^https?://", w, re.I) else f"https://{w}"


def find_order(crm_client_id: str) -> dict | None:
    if not crm_client_id:
        return None
    return next((o for o in bi._orders()
                 if o.get("purpose") == PURPOSE
                 and str(o.get("crm_client_id")) == str(crm_client_id)), None)


def summary(order: dict) -> dict:
    j = order.get("journal") or {}
    domain = (order.get("domains") or [None])[0]
    return {
        "order_id": order.get("id"),
        "domain": domain,
        "email": f"{USERNAME}@{domain}" if domain else None,
        "status": order.get("status"),
        "step": j.get("step", "dns"),
        "blocked_reason": j.get("blocked_reason"),
        "name": " ".join(filter(None, [(order.get("mailbox_specs") or [{}])[0].get("firstName"),
                                         (order.get("mailbox_specs") or [{}])[0].get("lastName")])),
        "tags": order.get("tags"),
    }


def whole_brand(brand: str) -> str:
    """'https://www.lightdmv.com/' -> 'lightdmv'; "Woody's Landcare LLC" -> 'woodyslandcare'."""
    b = re.sub(r"^https?://", "", (brand or "").strip().lower())
    b = re.sub(r"^www\.", "", b).split("/")[0]
    if "." in b and not re.search(r"[\s&]", b):
        b = b.split(".")[-2]
    b = re.sub(r"\b(llc|inc|ltd|corp|co)\b\.?", "", b)
    return re.sub(r"[^a-z0-9]+", "", b)


def candidate_domains(brand: str) -> list[str]:
    """Cleanest first: the whole brand, then its roots. contact@lightdmv.info
    reads as the client; contact@trylightpros.info does not."""
    w = whole_brand(brand)
    variants = [f"{w}hq", f"get{w}", f"{w}team", f"{w}group", f"my{w}"] if len(w) >= 3 else []
    ordered = []
    # Not bi._brand_roots: its single words make "care.info" out of Woody's
    # Landcare, and a contact@ has to read as the client.
    for r in [w, *variants]:
        if r and 3 <= len(r) <= 30 and r not in ordered:
            ordered.append(r)
    return [f"{r}.{TLD}" for r in ordered]


def pick_domain(brand: str, check=None) -> str | None:
    check = check or (lambda d: bool(S.Spaceship.check_domain(d).get("available")))
    for d in candidate_domains(brand):
        try:
            if check(d):
                return d
        except Exception:                            # noqa: BLE001 — try the next one
            continue
    # Every clean name is taken: fall back to the brand variants (getX, Xhq, ...).
    got = bi.suggest_client_domains(brand=brand, count=1, tld=TLD,
                                    whole_brand_only=True).get("suggestions") or []
    return got[0]["domain"] if got else None


def start(body: dict, buy=None, pick=None) -> dict:
    """Buy the domain and open the order. Idempotent per CRM client: a Retry
    returns the order that already exists instead of buying a second domain."""
    client_name = (body.get("client_name") or "").strip()
    crm_client_id = str(body.get("crm_client_id") or "").strip()
    forward_to = normalise_site(body.get("website") or "")
    if not client_name or not crm_client_id:
        return {"error": "client_name and crm_client_id are required"}
    if not forward_to:
        # Forwarding blocks provisioning without a target, so refuse now, while
        # someone is looking, not an hour later in a cron log.
        return {"error": "the client has no website — add it, then retry. The "
                         "new domain forwards there."}

    existing = find_order(crm_client_id)
    if existing:
        return {"ok": True, "existed": True, **summary(existing)}

    name = sender_name(client_name, body.get("website") or "")
    if not name:
        return {"error": f"cannot make a sender name from {client_name!r}"}
    brand = body.get("website") or client_name
    domain = (pick or pick_domain)(brand)
    if not domain:
        return {"error": f"no available .{TLD} domain found for {brand!r}"}
    site_brand = whole_brand(body.get("website") or "")

    spec = {
        "owner": "client",
        "client_name": client_name,
        "provider": "google",
        "inboxes_per_domain": 1,
        "domains": [domain],
        "forward_to": forward_to,
        "mailbox_specs": [{**name, "mailboxUsername": USERNAME}],
        "tags": [client_name, "Zapmail", date_tag()],
        "sl_client_name": client_name,
        "zapmail_tag": display_name(client_name),
        "logo": {"slug": site_brand or whole_brand(client_name),
                 "website": forward_to,
                 "brand": [b for b in {site_brand, whole_brand(name["firstName"])} if b]},
        "purpose": PURPOSE,
        "crm_client_id": crm_client_id,
    }
    res = (buy or bi.buy_domains)(spec, confirm=True)
    if res.get("error"):
        return {"error": res["error"]}
    if not res.get("registered"):
        failed = (res.get("failed") or [{}])[0]
        return {"error": f"could not register {domain}: {failed.get('error') or 'unknown'}"}
    order = bi._get_order(res["order_id"]) or {"id": res["order_id"], "domains": [domain],
                                                "status": res.get("status"), **spec}
    return {"ok": True, "existed": False, **summary(order)}


def _retry_nameservers(order: dict) -> None:
    """Spaceship registration is asynchronous, so the nameserver update made
    straight after purchase usually fails. Nothing in the step machine redoes
    it (the dashboard has a button for that), and an unattended order would
    sit at `dns` forever. Retry it here, and move the domain back to
    connect-pending so the dns step reconnects it."""
    failed = order.get("nameserver_failed") or []
    still = []
    for x in failed:
        d = x.get("domain") if isinstance(x, dict) else x
        try:
            r = S.Spaceship.set_nameservers(d)
            ok = not (isinstance(r, dict) and not r.get("success", True))
        except Exception:                            # noqa: BLE001
            ok = False
        if ok:
            pend = set(order.get("connect_pending") or [])
            pend.add(d)
            order["connect_pending"] = sorted(pend)
        else:
            still.append(x)
    order["nameserver_failed"] = still
    # A connect refused for any other reason gets retried too: one domain,
    # nobody watching, so "needs looking at" would mean never.
    cf = order.get("connect_failed") or []
    if cf:
        pend = set(order.get("connect_pending") or [])
        pend |= {x.get("domain") for x in cf if isinstance(x, dict) and x.get("domain")}
        order["connect_pending"] = sorted(pend)
        order["connect_failed"] = []


def _keep_nameservers(order: dict, io) -> None:
    """Spaceship's asynchronous registration silently puts its own nameservers
    back after the purchase-time update "succeeded" (ManageMowed sat at `dns`
    for six days; it hit Deeter and Greenblock within minutes). While the
    domain has not reached Zapmail, check what is really set and re-point it."""
    if not hasattr(io, "nameservers_ok"):
        return
    j = order.get("journal") or {}
    if j.get("step", "dns") != "dns":
        return
    for d in order.get("domains") or []:
        if (j.get("domains") or {}).get(d, {}).get("dns_ready"):
            continue
        if io.nameservers_ok(d) is False and io.set_nameservers(d):
            pend = set(order.get("connect_pending") or [])
            pend.add(d)
            order["connect_pending"] = sorted(pend)
            bp._note(bp._journal(order), f"dns: {d} had reverted to the registrar's nameservers; re-pointed")


def _repair_mailbox_emails(order: dict) -> None:
    """Orders made before the `username` fix journaled "@domain" for the
    mailbox, so `find` could never match it (Quantum, AirLast)."""
    for d, rec in ((order.get("journal") or {}).get("domains") or {}).items():
        for m in rec.get("mailboxes") or []:
            if isinstance(m, dict) and str(m.get("email") or "").startswith("@"):
                m["email"] = f"{USERNAME}@{d}".lower()


def _hold_find_until_active(order: dict, io) -> None:
    """Zapmail can sit IN_PROGRESS for 8-14 hours before the mailbox exists,
    and `find` gave up after 40 checks while it was still being made. Hold
    `find` open until the mailbox is ACTIVE, then export it once more (the first
    export, made before it was active, often never lands)."""
    if not hasattr(io, "zapmail_mailbox_statuses"):
        return
    j = order.get("journal") or {}
    if j.get("step") != "find":
        return
    want = [m for m in bp._all_mailboxes(order, j) if m.get("email")]
    if want and len(j.get("smartlead") or {}) >= len(want):
        return
    statuses = []
    for d in order.get("domains") or []:
        got = io.zapmail_mailbox_statuses(d)
        if got is None:
            return                                   # could not look; leave find as it is
        statuses.extend(got)
    if not statuses or any(st != "ACTIVE" for st in statuses):
        j["find_attempts"] = 0
        j.pop("blocked_reason", None)
        j["waiting_on"] = f"Zapmail mailbox {','.join(statuses) or 'not listed yet'}"
        return
    j.pop("waiting_on", None)
    if not j.get("reexported"):
        ids = list(j.get("exported_ids") or [m.get("id") for m in want if m.get("id")])
        if ids and io.zapmail_export_to_smartlead(ids).get("ok"):
            j["reexported"] = True
            j["find_attempts"] = 0
            j.pop("blocked_reason", None)
            bp._note(j, "find: mailbox ACTIVE in Zapmail; exported to SmartLead again")


class ColdCallIO(bp.LiveIO):
    """LiveIO plus what an unattended contact@ order needs."""

    def nameservers_ok(self, domain):
        import requests
        try:
            r = requests.get(f"{S.SPACESHIP_API}/domains/{domain}",
                             headers=S.Spaceship._headers(), timeout=20)
        except Exception:                            # noqa: BLE001
            return None
        if not r.ok:
            return None
        ns = (r.json() or {}).get("nameservers") or {}
        return ns.get("provider") == "custom" and set(ns.get("hosts") or []) >= set(S.CLOUDNS_NAMESERVERS)

    def set_nameservers(self, domain):
        try:
            return bool(S.Spaceship.set_nameservers(domain))
        except Exception:                            # noqa: BLE001
            return False

    def zapmail_mailbox_statuses(self, domain):
        try:
            for zd in self.S.zm_list_domains() or []:
                if (zd.get("domain") or "").lower() == domain.lower():
                    return [str(m.get("status") or "") for m in zd.get("mailboxes") or []
                            if isinstance(m, dict)]
        except Exception:                            # noqa: BLE001
            return None
        return None

    def smartlead_tag(self, account_ids, tag_name, client_name=None):
        """Exact tag names only. setup.sl_find_or_create_tag matches by
        substring, which filed PC Landscape under "<client> Group B" and would
        put a 1/11/26 inbox under 11/11/26."""
        names = [tag_name] if isinstance(tag_name, str) else list(tag_name)
        try:
            tags = self.S.sl_get_all_tags()
            tids = []
            for n in names:
                hit = tags.get(n) or next((t for k, t in tags.items()
                                           if bp._norm_name(k) == bp._norm_name(n)
                                           and bp._norm_name(n)), None)
                if not hit:
                    hit = self.S.sl_create_tag(n, self.S.sl_pick_unique_color(tags)) or {}
                    if hit.get("id"):
                        tags[n] = hit
                if not hit.get("id"):
                    return {"ok": False, "error": f"could not create tag {n!r}"}
                tids.append(hit["id"])
            cid = self.smartlead_client_id(client_name) if client_name else None
            _, failed = self.S.sl_tag_accounts_bulk(list(account_ids), tids, client_id=cid)
            if failed:
                return {"ok": False, "error": f"tagging failed on {failed} account(s)"}
        except Exception as e:                       # noqa: BLE001
            return {"ok": False, "error": str(e)[:160]}
        return {"ok": True}


def advance_all(io=None, clock=time.monotonic) -> dict:
    """Push every unfinished cold-calling order forward. Called on a schedule."""
    orders = bi._orders()
    todo = [o for o in orders if o.get("purpose") == PURPOSE and o.get("status") != "live"]
    started = clock()
    results, skipped = [], []
    for order in todo:
        left = ADVANCE_BUDGET_SECONDS - (clock() - started)
        if left < 30:
            skipped.append(order.get("id"))
            continue
        lock = bi.provision_lock_acquire(int(order["id"]))
        if not lock.get("ok"):
            skipped.append(order.get("id"))
            continue
        try:
            live_io = io or ColdCallIO()
            _retry_nameservers(order)
            _keep_nameservers(order, live_io)
            _repair_mailbox_emails(order)
            _hold_find_until_active(order, live_io)
            res = bp.advance(order, live_io, budget_seconds=int(left) - 20)
            results.append({**summary(order), "resume": res.get("resume"),
                            "log": res.get("log", [])[-3:]})
        except Exception as e:                       # noqa: BLE001 — one order must not stop the rest
            results.append({**summary(order), "error": str(e)[:200]})
        finally:
            bi._save_orders(orders)
            bi.provision_lock_release(int(order["id"]))
    return {"ok": True, "pending": len(todo), "advanced": results, "skipped": skipped}


def _zapmail_login(mailbox_id: str) -> dict:
    """Zapmail's single-mailbox read is the one place the password comes back."""
    r = S.zm_get(f"/v2/mailboxes?id={mailbox_id}") or {}
    m = ((r.get("data") or {}).get("mailbox")) or {}
    return {"status": m.get("status"), "password": m.get("password") or None}


def log_active_to_sop(orders=None, login_for=None, append=None, save=None) -> dict:
    """Standing onboarding step (Tim, 2026-12-02): write each contact@ login into
    the Client SDR Tech Setup SOP's Gmail Logins table, where the reps look.

    Goes by the mailbox being ACTIVE in Zapmail, never by the order being live:
    a rep can log in from that moment, while SmartLead tagging, warm-up and the
    logo can hold an order back for days (High Southern and Valley, 2026-12-14,
    were never written because `tag` kept failing). Runs on every advance pass;
    each order is written once (`sop_logged_at`), and an address already in the
    doc is left as it is."""
    import datetime as _dt
    import tech_setup_sop as sop
    orders = bi._orders() if orders is None else orders
    login_for = login_for or _zapmail_login
    append = append or sop.append_login
    todo = [o for o in orders
            if str(o.get("purpose") or "").startswith(PURPOSE)
            and not o.get("sop_logged_at")]
    done, waiting, errors = [], [], []
    for o in todo:
        try:
            mailboxes = bp._all_mailboxes(o, o.get("journal") or {})
            if not mailboxes and o.get("status") != "live":
                waiting.append(o.get("id"))              # not created yet
                continue
            logins = []
            for m in mailboxes:
                email = str(m.get("email") or "").lower()
                if not email or email.startswith("@") or not m.get("id"):
                    raise RuntimeError(f"no mailbox email/id journaled ({email or '?'})")
                login = login_for(m["id"])
                if login.get("status") != "ACTIVE" and o.get("status") != "live":
                    logins = None                        # Zapmail is still making it
                    break
                if not login.get("password"):
                    raise RuntimeError(f"Zapmail returned no password for {email}")
                logins.append((email, login["password"]))
            if logins is None:
                waiting.append(o.get("id"))
                continue
            for email, pw in logins:
                res = append(email, pw)
                if not res.get("ok"):
                    raise RuntimeError(res.get("error") or "append failed")
                done.append({"order_id": o.get("id"), "email": email,
                             "existed": bool(res.get("existed"))})
            o["sop_logged_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat()
            o.pop("sop_error", None)
        except Exception as e:                       # noqa: BLE001 — retried next pass
            o["sop_error"] = str(e)[:200]
            errors.append({"order_id": o.get("id"), "error": o["sop_error"]})
    if len(waiting) < len(todo):
        (save or bi._save_orders)(orders)
    return {"ran": True, "pending": len(todo), "logged": done, "waiting": waiting,
            "errors": errors}


def enforce_warmup_off(list_accounts=None, disable=None, state=None, now=None,
                       force: bool = False) -> dict:
    """Switch warm-up off on every contact@ inbox that has it on. At most hourly.

    The provisioning paths all refuse to warm a contact@, but a click in the
    SmartLead UI or a one-off script does not go through them. This is what
    makes "never warmed" true rather than merely intended.
    """
    import check_invariants as civ
    import db as store
    get_state, set_state = state or (store.get_state, store.set_state)
    now = time.time() if now is None else now
    last = (get_state(WARMUP_OFF_KEY) or {}).get("ran_at") or 0
    if not force and now - last < WARMUP_OFF_EVERY_SECONDS:
        return {"ran": False, "next_in_s": int(WARMUP_OFF_EVERY_SECONDS - (now - last))}

    accounts = (list_accounts or _all_accounts)()
    if accounts is None:
        # A short read is not "none warming" — say so and try again next run.
        return {"ran": False, "error": "SmartLead roster unreadable"}
    warm = [a for a in accounts
            if civ.is_warmup_exempt_mailbox(a.get("from_email"))
            and ((a.get("warmup_details") or {}).get("status") or "").upper() == "ACTIVE"]
    turned_off, failed = [], []
    for a in warm:
        (turned_off if (disable or _disable_warmup)(a["id"]) else failed).append(a["from_email"])
    set_state(WARMUP_OFF_KEY, {"ran_at": now, "turned_off": turned_off, "failed": failed})
    return {"ran": True, "checked": len(accounts), "turned_off": turned_off, "failed": failed}


def enforce_off_campaigns(list_accounts=None, list_campaigns=None, campaign_accounts=None,
                          remove=None) -> dict:
    """Take every contact@ inbox off every campaign. Runs on each advance call.

    A contact@ is for cold-call follow-ups only (Tim, 2026-11-30). It carries
    its client's tag, so anything that picks a client's inboxes by tag can
    attach it to an email campaign: contact@gorillalifeoutdoors.info sent 12
    campaign emails on 11-30 from #4667020. The allocators refuse it; this is
    what makes "never in a campaign" true for every other path.

    The roster's campaign_count says which ones are attached, so a clean fleet
    costs only the roster read. Only for a hit are campaigns scanned, the
    inbox's own SmartLead client's first.
    """
    import check_invariants as civ
    accounts = (list_accounts or _all_accounts)()
    if accounts is None:
        return {"ran": False, "error": "SmartLead roster unreadable"}
    hits = [a for a in accounts
            if civ.is_warmup_exempt_mailbox(a.get("from_email"))
            and ((a.get("campaign_count") or 0) > 0 or a.get("is_connected_to_campaign"))]
    if not hits:
        return {"ran": True, "attached": []}
    campaigns = (list_campaigns or _all_campaigns)() or []
    campaigns = [c for c in campaigns
                 if str(c.get("status") or "").upper() not in ("COMPLETED", "STOPPED", "ARCHIVED")]
    removed, failed = [], []
    for a in hits:
        own = [c for c in campaigns if a.get("client_id") and c.get("client_id") == a.get("client_id")]
        rest = [c for c in campaigns if c not in own]
        want = a.get("campaign_count") or 1
        found = []
        for c in own + rest:
            ids = (campaign_accounts or _campaign_account_ids)(c["id"])
            if ids is not None and a["id"] in ids:
                found.append(c)
                if len(found) >= want:
                    break
        for c in found:
            ok = (remove or _remove_from_campaign)(c["id"], a["id"])
            (removed if ok else failed).append(
                {"email": a["from_email"], "campaign_id": c["id"], "campaign": c.get("name")})
        if not found:
            failed.append({"email": a["from_email"], "campaign_id": None,
                           "error": "attached, but not found on any live campaign"})
    return {"ran": True, "attached": [a["from_email"] for a in hits],
            "removed": removed, "failed": failed}


def _all_campaigns():
    import requests
    try:
        r = requests.get(S.sl_url("/campaigns"), timeout=60)
        return r.json() if r.ok and isinstance(r.json(), list) else None
    except Exception:                                # noqa: BLE001
        return None


def _campaign_account_ids(campaign_id):
    import requests
    try:
        r = requests.get(S.sl_url(f"/campaigns/{campaign_id}/email-accounts"), timeout=60)
        return {x.get("id") for x in r.json()} if r.ok and isinstance(r.json(), list) else None
    except Exception:                                # noqa: BLE001
        return None


def _remove_from_campaign(campaign_id, account_id) -> bool:
    import requests
    try:
        r = requests.delete(S.sl_url(f"/campaigns/{campaign_id}/email-accounts"),
                            json={"email_account_ids": [account_id]}, timeout=60)
        return r.status_code == 200
    except Exception:                                # noqa: BLE001
        return False


def _all_accounts():
    out, offset = [], 0
    while True:
        try:
            batch = S.sl_list_accounts(offset=offset, limit=100)
        except Exception:                            # noqa: BLE001
            return None
        if not isinstance(batch, list):
            return None
        out.extend(batch)
        if len(batch) < 100:
            return out
        offset += 100


def _disable_warmup(account_id) -> bool:
    import requests
    try:
        r = requests.post(S.sl_url(f"/email-accounts/{account_id}/warmup"),
                          json={"warmup_enabled": False}, timeout=30)
        return r.status_code == 200
    except Exception:                                # noqa: BLE001
        return False
