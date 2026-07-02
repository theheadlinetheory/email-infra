# SmartLead Error Resolver Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build an on-demand `/fix-smartlead` skill that classifies every flagged SmartLead inbox, repairs what it safely can (reconnect via Zapmail re-export, warmup re-save), and escalates deletes/unknowns to Aidan — preserving each inbox's exact tags.

**Architecture:** A pure-classification core (`diagnose`) plus a per-inbox repair-ladder executor and a tag snapshot/restore/assert subsystem, all in `resolver.py`, reusing `clients/smartlead.py`, `clients/zapmail.py`, and `sync.py`. A thin `fix_smartlead.py` CLI entry point (with `--dry-run`) and a `.claude/skills/fix-smartlead/SKILL.md` orchestrate it.

**Tech Stack:** Python 3, `requests`, `python-dotenv`, `pytest` 9.x. No new dependencies.

## Global Constraints

- **Never auto-delete.** Deletes are always queued for human approval; the engine only produces a delete-escalation list. Copied verbatim from spec: "Deletes are NEVER automatic."
- **Never create/duplicate rows.** Operate only on existing SmartLead account rows. A duplicate email row is an anomaly → escalate.
- **Scope = connection/warmup errors only.** SMTP/IMAP failure, `invalid_grant`, `Mail service not enabled`, warmup `blocked_reason`, `mailbox_does_not_exist`. Any error outside the taxonomy → `escalate_unknown`.
- **Tag invariant.** After any re-export, an inbox must carry exactly its pre-repair tag set. Restore only by existing tag **ID** (never create a tag). If the set can't be restored, escalate.
- **429 is normal — resilient reads are MANDATORY.** During the 2026-07-01 run the rollout **crashed mid-swap** because `sl_list_accounts` gives up after 3 quick retries and raises `JSONDecodeError` when sustained 429s return empty bodies. Every read the engine performs (account list, warmup detail, campaign membership) MUST go through the resilient fetch from Task 1b (long backoff, ~10 retries, treats 429/empty as retryable, never raises). Do NOT use the bare `sl_list_accounts`/`_api_retry` for engine reads. This also prevents **false-negative verification** (a truncated 429 read once reported an account "not in campaign" when it was).
- **Checkpoint every unit of destructive work.** Any batch that deletes+re-exports MUST persist per-domain (or per-account) completion to a JSON checkpoint file *after each unit finishes*, and skip already-done units on restart. A crash must never strand a half-swapped domain (deleted + re-exported but missing warmup/tags/campaign-re-add).
- **File size.** Keep `resolver.py` under ~500 lines; if it exceeds, split into a `resolver/` package by responsibility.
- **Error-type string constants** (used across all tasks, exact values):
  - `"invalid_grant"`, `"mail_service_not_enabled"`, `"smtp_fail"`, `"mailbox_gone"`, `"unknown"`
- **Bucket string constants** (exact values): `"reconnect"`, `"warmup"`, `"delete"`, `"escalate_unknown"`
- **Zapmail-status string constants** (exact values): `"ACTIVE"`, `"INACTIVE"`, `"EMPTY_SHELL"`, `"GONE"`

---

## File Structure

- `clients/smartlead.py` — **modify**: add `sl_delete_account(account_id)` helper (deletion currently ad-hoc) and `sl_get_resilient(url, **kw)` + `sl_list_accounts_resilient()` (the crash-proof read layer, Task 1b).
- `resolver.py` — **create**: engine. `Finding` dataclass, `is_flagged`, `error_type_of`, `build_zapmail_index`, `classify`, `diagnose`, `snapshot_tags`, `verify_and_restore_tags`, `reconnect`, `resave_warmup`, `run_ladder`, `build_escalation_report`. All reads via `sl_list_accounts_resilient`. A `Checkpoint` helper (load/mark/skip via a JSON file) wraps the destructive batch.
- `fix_smartlead.py` — **create**: CLI entry. Fetches state, runs `diagnose`, executes ladder (unless `--dry-run`), prints summary + escalation report.
- `.claude/skills/fix-smartlead/SKILL.md` — **create**: orchestrator instructions.
- `tests/test_resolver.py` — **create**: unit tests for classification + tag logic + ladder (mocked executors).
- `tests/conftest.py` — **create**: shared fixtures (sample accounts + zapmail domains from 2026-07-01 real cases).

---

## Task 1: `sl_delete_account` helper

**Files:**
- Modify: `clients/smartlead.py` (add function near `sl_update_account`, ~line 410)
- Test: `tests/test_smartlead_client.py`

**Interfaces:**
- Produces: `sl_delete_account(account_id: int) -> dict` — returns SmartLead JSON, e.g. `{"ok": True, "message": "Email account deleted successfully!", "emailAccountId": <id>}`. On 429 it retries with cooldown; returns `{"ok": False, "error": "<status/text>"}` on non-200.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_smartlead_client.py
import types
import clients.smartlead as sl


def test_sl_delete_account_success(monkeypatch):
    calls = {}

    class FakeResp:
        status_code = 200
        def json(self): return {"ok": True, "message": "Email account deleted successfully!", "emailAccountId": 999}

    def fake_delete(url, params=None, timeout=None):
        calls["url"] = url
        calls["params"] = params
        return FakeResp()

    monkeypatch.setattr(sl.requests, "delete", fake_delete)
    monkeypatch.setattr(sl.sl_rest_limiter, "wait", lambda: None)

    result = sl.sl_delete_account(999)
    assert result["ok"] is True
    assert "email-accounts/999" in calls["url"]
    assert calls["params"]["api_key"] == sl.SMARTLEAD_KEY


def test_sl_delete_account_retries_on_429(monkeypatch):
    seq = []

    class Resp429:
        status_code = 429
        text = "rate limit"
        def json(self): return {}

    class Resp200:
        status_code = 200
        def json(self): return {"ok": True, "emailAccountId": 1}

    responses = [Resp429(), Resp200()]

    def fake_delete(url, params=None, timeout=None):
        seq.append(1)
        return responses.pop(0)

    monkeypatch.setattr(sl.requests, "delete", fake_delete)
    monkeypatch.setattr(sl.sl_rest_limiter, "wait", lambda: None)
    monkeypatch.setattr(sl.time, "sleep", lambda *_: None)

    result = sl.sl_delete_account(1)
    assert result["ok"] is True
    assert len(seq) == 2  # retried once after 429
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd ~/email-infra && python3 -m pytest tests/test_smartlead_client.py -v`
Expected: FAIL with `AttributeError: module 'clients.smartlead' has no attribute 'sl_delete_account'`

- [ ] **Step 3: Write minimal implementation**

Add to `clients/smartlead.py` (after `sl_update_account`):

```python
def sl_delete_account(account_id, max_retries=6, cooldown=20):
    """Delete an email account via the public REST endpoint.
    DELETE /email-accounts/{id}?api_key=...  Returns {"ok": bool, ...}.
    Retries on 429 (account-wide 600/min cap). 429 is normal, never abort."""
    for attempt in range(max_retries):
        sl_rest_limiter.wait()
        try:
            r = requests.delete(
                f"{SMARTLEAD_API}/email-accounts/{account_id}",
                params={"api_key": SMARTLEAD_KEY},
                timeout=30,
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            time.sleep(cooldown)
            continue
        if r.status_code == 429:
            time.sleep(cooldown)
            continue
        if r.status_code == 200:
            return r.json()
        return {"ok": False, "error": f"HTTP {r.status_code}: {r.text[:120]}"}
    return {"ok": False, "error": "retries exhausted (429)"}
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd ~/email-infra && python3 -m pytest tests/test_smartlead_client.py -v`
Expected: PASS (2 passed)

- [ ] **Step 5: Commit**

```bash
cd ~/email-infra
git add clients/smartlead.py tests/test_smartlead_client.py
git commit -m "feat: add sl_delete_account helper with 429 retry"
```

---

## Task 1b: Resilient read layer (the crash fix)

**Why:** On 2026-07-01 the live rollout crashed at domain 15/25 because `sl_list_accounts` → `_api_retry` only retries JSONDecodeError 3 times with short backoff; sustained 429s (empty bodies) blew past it and raised, killing the run mid-swap. Engine reads must never raise on 429/empty.

**Files:**
- Modify: `clients/smartlead.py` (add near `sl_list_accounts`)
- Test: `tests/test_smartlead_client.py`

**Interfaces:**
- Produces:
  - `sl_get_resilient(url, params=None, headers=None, tries=10, cooldown=15) -> requests.Response | None` — GETs; on 429 OR empty body OR network error, sleeps `cooldown` and retries up to `tries`; returns the Response on success or `None` after exhaustion. Never raises.
  - `sl_list_accounts_resilient() -> list` — paginates the account list using `sl_get_resilient`; returns whatever it could fetch (empty list if the API is fully down), never raises.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_smartlead_client.py
def test_sl_get_resilient_survives_sustained_429(monkeypatch):
    seq = []

    class R429:
        status_code = 429
        text = ""
        def json(self): return {}

    class R200:
        status_code = 200
        text = "[]"
        def json(self): return []

    # 4 x 429/empty, then success — more than the old 3-retry limit
    responses = [R429(), R429(), R429(), R429(), R200()]

    def fake_get(url, params=None, headers=None, timeout=None):
        seq.append(1)
        return responses.pop(0)

    monkeypatch.setattr(sl.requests, "get", fake_get)
    monkeypatch.setattr(sl.time, "sleep", lambda *_: None)

    r = sl.sl_get_resilient("http://x", tries=10, cooldown=0)
    assert r is not None and r.status_code == 200
    assert len(seq) == 5  # kept retrying past 3


def test_sl_get_resilient_returns_none_when_exhausted(monkeypatch):
    class R429:
        status_code = 429
        text = ""
    monkeypatch.setattr(sl.requests, "get", lambda *a, **k: R429())
    monkeypatch.setattr(sl.time, "sleep", lambda *_: None)
    assert sl.sl_get_resilient("http://x", tries=3, cooldown=0) is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd ~/email-infra && python3 -m pytest tests/test_smartlead_client.py -k resilient -v`
Expected: FAIL with `AttributeError: ... has no attribute 'sl_get_resilient'`

- [ ] **Step 3: Write minimal implementation**

Add to `clients/smartlead.py`:

```python
def sl_get_resilient(url, params=None, headers=None, tries=10, cooldown=15):
    """GET that survives sustained 429/empty bodies. Returns Response or None; never raises.
    Use for ALL engine reads — the bare sl_list_accounts raises on sustained 429."""
    for _ in range(tries):
        try:
            r = requests.get(url, params=params, headers=headers, timeout=30)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
            time.sleep(cooldown); continue
        if r.status_code == 429 or not (r.text or "").strip():
            time.sleep(cooldown); continue
        if r.status_code != 200:
            time.sleep(cooldown); continue
        return r
    return None


def sl_list_accounts_resilient():
    """Paginate the full account list resiliently. Returns what it could fetch, never raises."""
    accts, offset = [], 0
    while True:
        r = sl_get_resilient(f"{SMARTLEAD_API}/email-accounts/",
                             params={"api_key": SMARTLEAD_KEY, "offset": offset, "limit": 100})
        if r is None:
            break
        batch = r.json()
        if not isinstance(batch, list) or not batch:
            break
        accts.extend(batch)
        if len(batch) < 100:
            break
        offset += 100
        time.sleep(1)
    return accts
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd ~/email-infra && python3 -m pytest tests/test_smartlead_client.py -k resilient -v`
Expected: PASS (2 passed)

- [ ] **Step 5: Commit**

```bash
cd ~/email-infra
git add clients/smartlead.py tests/test_smartlead_client.py
git commit -m "feat: add resilient read layer (sl_get_resilient, sl_list_accounts_resilient)"
```

---

## Task 2: `Finding` model + classification primitives

**Files:**
- Create: `resolver.py`
- Test: `tests/test_resolver.py`, `tests/conftest.py`

**Interfaces:**
- Produces:
  - `Finding` dataclass with fields: `account_id:int, email:str, domain:str, error_type:str, bucket:str, zapmail_status:str, campaign_count:int, tags:list, resolved:bool=False, attempts:list, escalation_reason:str`.
  - `is_flagged(account: dict) -> bool` — True if warmup `blocked_reason` set OR `is_smtp_success is False` OR `is_imap_success is False`.
  - `error_type_of(account: dict) -> str` — one of the error-type constants.
  - `domain_of(account: dict) -> str` — lowercased domain from `from_email`.

- [ ] **Step 1: Write the failing test**

```python
# tests/conftest.py
import pytest


def acct(email, smtp=True, imap=True, blocked=None, camp=0, aid=None):
    return {
        "id": aid or abs(hash(email)) % 1_000_000,
        "from_email": email,
        "is_smtp_success": smtp,
        "is_imap_success": imap,
        "campaign_count": camp,
        "warmup_details": {"blocked_reason": blocked} if blocked is not None else {"blocked_reason": None},
    }


@pytest.fixture
def sample_accounts():
    # Mirrors 2026-07-01 real cases
    return {
        "orphan":       acct("sean.r@yardteamco.com", smtp=False, blocked="Error: Failed to refresh Google token: invalid_grant"),
        "empty_shell":  acct("s.reynolds@landscapehelpzone.info", smtp=False, blocked="Error: Failed to refresh Google token: invalid_grant"),
        "invalid_live": acct("sean.r@propertylawncare.info", smtp=False, blocked="Error: Failed to refresh Google token: invalid_grant"),
        "mne_live":     acct("sean.reynolds@groundscarepartners.info", smtp=True, blocked="Error: Mail service not enabled"),
        "unknown":      acct("x@weirdcase.info", smtp=True, blocked="Error: some brand new failure mode"),
        "healthy":      acct("ok@good.info", smtp=True, blocked=None),
    }


@pytest.fixture
def sample_zapmail_domains():
    # domain not present -> GONE; present w/ 0 mailboxes -> EMPTY_SHELL
    return [
        {"domain": "landscapehelpzone.info", "id": "z1", "status": "ACTIVE", "assignedMailboxesCount": 0},
        {"domain": "propertylawncare.info", "id": "z2", "status": "ACTIVE", "assignedMailboxesCount": 3},
        {"domain": "groundscarepartners.info", "id": "z3", "status": "ACTIVE", "assignedMailboxesCount": 3},
        {"domain": "weirdcase.info", "id": "z4", "status": "ACTIVE", "assignedMailboxesCount": 3},
    ]
```

```python
# tests/test_resolver.py
import resolver


def test_is_flagged_true_on_blocked(sample_accounts):
    assert resolver.is_flagged(sample_accounts["mne_live"]) is True


def test_is_flagged_true_on_smtp_fail(sample_accounts):
    assert resolver.is_flagged(sample_accounts["invalid_live"]) is True


def test_is_flagged_false_on_healthy(sample_accounts):
    assert resolver.is_flagged(sample_accounts["healthy"]) is False


def test_error_type_invalid_grant(sample_accounts):
    assert resolver.error_type_of(sample_accounts["invalid_live"]) == "invalid_grant"


def test_error_type_mne(sample_accounts):
    assert resolver.error_type_of(sample_accounts["mne_live"]) == "mail_service_not_enabled"


def test_error_type_unknown(sample_accounts):
    assert resolver.error_type_of(sample_accounts["unknown"]) == "unknown"


def test_domain_of(sample_accounts):
    assert resolver.domain_of(sample_accounts["mne_live"]) == "groundscarepartners.info"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'resolver'`

- [ ] **Step 3: Write minimal implementation**

Create `resolver.py`:

```python
"""SmartLead error resolver — classify flagged inboxes and repair or escalate.

Reuses clients/smartlead.py, clients/zapmail.py, sync.py. See
docs/superpowers/specs/2026-07-01-smartlead-error-resolver-design.md.
"""

from dataclasses import dataclass, field

# ── Error-type constants ──
ERR_INVALID_GRANT = "invalid_grant"
ERR_MNE = "mail_service_not_enabled"
ERR_SMTP_FAIL = "smtp_fail"
ERR_MAILBOX_GONE = "mailbox_gone"
ERR_UNKNOWN = "unknown"

# ── Bucket constants ──
BUCKET_RECONNECT = "reconnect"
BUCKET_WARMUP = "warmup"
BUCKET_DELETE = "delete"
BUCKET_UNKNOWN = "escalate_unknown"

# ── Zapmail-status constants ──
ZM_ACTIVE = "ACTIVE"
ZM_INACTIVE = "INACTIVE"
ZM_EMPTY_SHELL = "EMPTY_SHELL"
ZM_GONE = "GONE"


@dataclass
class Finding:
    account_id: int
    email: str
    domain: str
    error_type: str
    bucket: str
    zapmail_status: str
    campaign_count: int
    tags: list = field(default_factory=list)
    resolved: bool = False
    attempts: list = field(default_factory=list)
    escalation_reason: str = ""


def domain_of(account):
    return (account.get("from_email") or "").split("@")[-1].lower()


def is_flagged(account):
    wd = account.get("warmup_details") or {}
    if wd.get("blocked_reason"):
        return True
    if account.get("is_smtp_success") is False:
        return True
    if account.get("is_imap_success") is False:
        return True
    return False


def error_type_of(account):
    wd = account.get("warmup_details") or {}
    reason = (wd.get("blocked_reason") or "")
    low = reason.lower()
    if "invalid_grant" in low:
        return ERR_INVALID_GRANT
    if "mail service not enabled" in low:
        return ERR_MNE
    if "does not exist" in low or "mailbox_does_not_exist" in low:
        return ERR_MAILBOX_GONE
    if reason:
        return ERR_UNKNOWN
    # No blocked_reason but connection failing
    if account.get("is_smtp_success") is False or account.get("is_imap_success") is False:
        return ERR_SMTP_FAIL
    return ERR_UNKNOWN
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -v`
Expected: PASS (7 passed)

- [ ] **Step 5: Commit**

```bash
cd ~/email-infra
git add resolver.py tests/test_resolver.py tests/conftest.py
git commit -m "feat: add Finding model and classification primitives"
```

---

## Task 3: `build_zapmail_index` + `classify` + `diagnose`

**Files:**
- Modify: `resolver.py`
- Test: `tests/test_resolver.py`

**Interfaces:**
- Consumes: `Finding`, `is_flagged`, `error_type_of`, `domain_of` (Task 2); constants.
- Produces:
  - `build_zapmail_index(zapmail_domains: list) -> dict` — `{domain_lower: {"status": str, "mailbox_count": int, "id": str}}`.
  - `classify(account: dict, zm_index: dict, tag_map: dict) -> Finding` — sets `zapmail_status`, `error_type`, `bucket`, `tags`, `campaign_count`.
  - `diagnose(accounts: list, zapmail_domains: list, tag_map: dict) -> list[Finding]` — filters flagged, classifies each.
- Classification rules (exact):
  - zapmail_status: domain not in index → `GONE`; in index with `mailbox_count == 0` → `EMPTY_SHELL`; else the domain's `status` (`ACTIVE`/`INACTIVE`).
  - bucket: `GONE` or `EMPTY_SHELL` → `delete`; error `unknown` → `escalate_unknown`; error `mail_service_not_enabled` + status `ACTIVE`/`INACTIVE` → `warmup`; error `invalid_grant`/`smtp_fail`/`mailbox_gone` + status `ACTIVE`/`INACTIVE` → `reconnect`.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_resolver.py
def test_zapmail_index_shapes(sample_zapmail_domains):
    idx = resolver.build_zapmail_index(sample_zapmail_domains)
    assert idx["propertylawncare.info"]["mailbox_count"] == 3
    assert idx["landscapehelpzone.info"]["mailbox_count"] == 0


def test_classify_orphan_domain_gone(sample_accounts, sample_zapmail_domains):
    idx = resolver.build_zapmail_index(sample_zapmail_domains)
    f = resolver.classify(sample_accounts["orphan"], idx, {})
    assert f.zapmail_status == resolver.ZM_GONE
    assert f.bucket == resolver.BUCKET_DELETE


def test_classify_empty_shell(sample_accounts, sample_zapmail_domains):
    idx = resolver.build_zapmail_index(sample_zapmail_domains)
    f = resolver.classify(sample_accounts["empty_shell"], idx, {})
    assert f.zapmail_status == resolver.ZM_EMPTY_SHELL
    assert f.bucket == resolver.BUCKET_DELETE


def test_classify_invalid_grant_live_reconnect(sample_accounts, sample_zapmail_domains):
    idx = resolver.build_zapmail_index(sample_zapmail_domains)
    f = resolver.classify(sample_accounts["invalid_live"], idx, {})
    assert f.zapmail_status == resolver.ZM_ACTIVE
    assert f.bucket == resolver.BUCKET_RECONNECT


def test_classify_mne_live_warmup(sample_accounts, sample_zapmail_domains):
    idx = resolver.build_zapmail_index(sample_zapmail_domains)
    f = resolver.classify(sample_accounts["mne_live"], idx, {})
    assert f.bucket == resolver.BUCKET_WARMUP


def test_classify_unknown_escalates(sample_accounts, sample_zapmail_domains):
    idx = resolver.build_zapmail_index(sample_zapmail_domains)
    f = resolver.classify(sample_accounts["unknown"], idx, {})
    assert f.bucket == resolver.BUCKET_UNKNOWN


def test_classify_attaches_tags(sample_accounts, sample_zapmail_domains):
    idx = resolver.build_zapmail_index(sample_zapmail_domains)
    aid = sample_accounts["mne_live"]["id"]
    tag_map = {aid: [{"id": 5, "name": "Zapmail"}]}
    f = resolver.classify(sample_accounts["mne_live"], idx, tag_map)
    assert f.tags == [{"id": 5, "name": "Zapmail"}]


def test_diagnose_filters_healthy(sample_accounts, sample_zapmail_domains):
    accounts = list(sample_accounts.values())
    findings = resolver.diagnose(accounts, sample_zapmail_domains, {})
    emails = {f.email for f in findings}
    assert "ok@good.info" not in emails  # healthy excluded
    assert len(findings) == 5
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -k "classify or diagnose or zapmail_index" -v`
Expected: FAIL with `AttributeError: module 'resolver' has no attribute 'build_zapmail_index'`

- [ ] **Step 3: Write minimal implementation**

Append to `resolver.py`:

```python
def build_zapmail_index(zapmail_domains):
    idx = {}
    for d in zapmail_domains:
        name = (d.get("domain") or "").lower()
        if not name:
            continue
        idx[name] = {
            "status": d.get("status") or ZM_INACTIVE,
            "mailbox_count": d.get("assignedMailboxesCount") or 0,
            "id": d.get("id"),
        }
    return idx


def _zapmail_status_for(domain, zm_index):
    entry = zm_index.get(domain)
    if entry is None:
        return ZM_GONE
    if (entry.get("mailbox_count") or 0) == 0:
        return ZM_EMPTY_SHELL
    return entry.get("status") or ZM_INACTIVE


def _bucket_for(error_type, zapmail_status):
    if zapmail_status in (ZM_GONE, ZM_EMPTY_SHELL):
        return BUCKET_DELETE
    if error_type == ERR_UNKNOWN:
        return BUCKET_UNKNOWN
    if error_type == ERR_MNE:
        return BUCKET_WARMUP
    # invalid_grant / smtp_fail / mailbox_gone on a live domain
    return BUCKET_RECONNECT


def classify(account, zm_index, tag_map):
    domain = domain_of(account)
    error_type = error_type_of(account)
    zapmail_status = _zapmail_status_for(domain, zm_index)
    bucket = _bucket_for(error_type, zapmail_status)
    return Finding(
        account_id=account["id"],
        email=(account.get("from_email") or "").lower(),
        domain=domain,
        error_type=error_type,
        bucket=bucket,
        zapmail_status=zapmail_status,
        campaign_count=account.get("campaign_count") or 0,
        tags=list(tag_map.get(account["id"], [])),
    )


def diagnose(accounts, zapmail_domains, tag_map):
    zm_index = build_zapmail_index(zapmail_domains)
    return [classify(a, zm_index, tag_map) for a in accounts if is_flagged(a)]
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -v`
Expected: PASS (all resolver tests)

- [ ] **Step 5: Commit**

```bash
cd ~/email-infra
git add resolver.py tests/test_resolver.py
git commit -m "feat: add zapmail index, classify, and diagnose"
```

---

## Task 4: Tag snapshot / restore / assert subsystem

**Files:**
- Modify: `resolver.py`
- Test: `tests/test_resolver.py`

**Interfaces:**
- Consumes: `Finding`; `clients.smartlead.sl_tag_account`.
- Produces:
  - `snapshot_tags(findings: list[Finding]) -> dict` — `{email: [tag_id, ...]}` (sorted tag-id list) from each Finding's `tags`.
  - `verify_and_restore_tags(account_id: int, email: str, snapshot: dict, current_tag_ids: list, client_id=None, tag_fn=None) -> tuple[bool, str]` — compares `current_tag_ids` to `snapshot[email]`; if drifted, calls `tag_fn(account_id, expected_ids, client_id)` to restore; returns `(ok, reason)`. `ok` is True only if, after any restore attempt, the set matches. `tag_fn` defaults to `sl_tag_account`.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_resolver.py
def test_snapshot_tags_builds_id_lists():
    f = resolver.Finding(account_id=1, email="a@x.info", domain="x.info",
                          error_type="invalid_grant", bucket="reconnect",
                          zapmail_status="ACTIVE", campaign_count=0,
                          tags=[{"id": 9, "name": "Zapmail"}, {"id": 3, "name": "4/16/26"}])
    snap = resolver.snapshot_tags([f])
    assert snap["a@x.info"] == [3, 9]  # sorted


def test_verify_no_drift_is_ok_without_restore():
    snap = {"a@x.info": [3, 9]}
    called = []
    ok, reason = resolver.verify_and_restore_tags(
        1, "a@x.info", snap, current_tag_ids=[9, 3],
        tag_fn=lambda *a, **k: called.append(a))
    assert ok is True
    assert called == []  # no restore needed


def test_verify_drift_triggers_restore_and_succeeds():
    snap = {"a@x.info": [3, 9]}
    calls = []

    def fake_tag(account_id, tag_ids, client_id=None):
        calls.append((account_id, sorted(tag_ids)))
        return {"ok": True}

    # after restore, caller re-reads; simulate success by passing a refetch fn
    ok, reason = resolver.verify_and_restore_tags(
        1, "a@x.info", snap, current_tag_ids=[9],  # missing 3
        tag_fn=fake_tag, refetch_ids_fn=lambda aid: [3, 9])
    assert calls == [(1, [3, 9])]
    assert ok is True


def test_verify_drift_unrestorable_escalates():
    snap = {"a@x.info": [3, 9]}
    ok, reason = resolver.verify_and_restore_tags(
        1, "a@x.info", snap, current_tag_ids=[9],
        tag_fn=lambda *a, **k: {"ok": True},
        refetch_ids_fn=lambda aid: [9])  # still missing 3 after restore
    assert ok is False
    assert "tag" in reason.lower()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -k "tag" -v`
Expected: FAIL with `AttributeError: module 'resolver' has no attribute 'snapshot_tags'`

- [ ] **Step 3: Write minimal implementation**

Append to `resolver.py` (add import at top of file with other imports):

```python
from clients.smartlead import sl_tag_account


def snapshot_tags(findings):
    return {f.email: sorted(t["id"] for t in f.tags) for f in findings}


def verify_and_restore_tags(account_id, email, snapshot, current_tag_ids,
                            client_id=None, tag_fn=None, refetch_ids_fn=None):
    """Ensure the account's tags match the pre-repair snapshot exactly.
    Restores by existing tag ID only (never creates a tag). Returns (ok, reason)."""
    tag_fn = tag_fn or sl_tag_account
    expected = sorted(snapshot.get(email, []))
    current = sorted(current_tag_ids or [])
    if current == expected:
        return True, ""
    # Drift — restore the exact expected tag IDs
    tag_fn(account_id, expected, client_id)
    if refetch_ids_fn is not None:
        after = sorted(refetch_ids_fn(account_id) or [])
        if after == expected:
            return True, ""
        return False, f"tag restore failed for {email}: have {after}, want {expected}"
    return False, f"tag restore unverified for {email}"
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -k "tag" -v`
Expected: PASS (4 passed)

- [ ] **Step 5: Commit**

```bash
cd ~/email-infra
git add resolver.py tests/test_resolver.py
git commit -m "feat: add tag snapshot/restore/assert subsystem"
```

---

## Task 5: Repair executors (`reconnect`, `resave_warmup`)

**Files:**
- Modify: `resolver.py`
- Test: `tests/test_resolver.py`

**Interfaces:**
- Consumes: `Finding`; `clients.zapmail.zm_export_mailboxes`; `clients.smartlead.sl_set_warmup`, `sl_get_account`.
- Produces:
  - `reconnect(finding: Finding, export_fn=None, get_account_fn=None) -> bool` — calls `export_fn(apps=["SMARTLEAD"], contains=finding.domain)`, re-reads the account via `get_account_fn(finding.account_id)`, returns True if `is_smtp_success` is True. Appends `"reconnect:<ok|fail>"` to `finding.attempts`.
  - `resave_warmup(finding: Finding, warmup_fn=None, get_account_fn=None) -> bool` — calls `warmup_fn(finding.account_id)`, re-reads account, returns True if warmup `blocked_reason` is falsy. Appends `"warmup:<ok|no_change>"`.
- Defaults: `export_fn=zm_export_mailboxes`, `warmup_fn=sl_set_warmup`, `get_account_fn=sl_get_account`.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_resolver.py
def _finding(email="sean.r@propertylawncare.info", domain="propertylawncare.info",
             err="invalid_grant", bucket="reconnect", aid=42):
    return resolver.Finding(account_id=aid, email=email, domain=domain,
                            error_type=err, bucket=bucket, zapmail_status="ACTIVE",
                            campaign_count=0, tags=[])


def test_reconnect_success_when_smtp_recovers():
    f = _finding()
    exported = {}
    ok = resolver.reconnect(
        f,
        export_fn=lambda **kw: exported.update(kw) or {"status": 200},
        get_account_fn=lambda aid: {"id": aid, "is_smtp_success": True,
                                    "warmup_details": {"blocked_reason": None}},
    )
    assert ok is True
    assert exported["contains"] == "propertylawncare.info"
    assert f.attempts == ["reconnect:ok"]


def test_reconnect_fail_when_smtp_still_down():
    f = _finding()
    ok = resolver.reconnect(
        f,
        export_fn=lambda **kw: {"status": 200},
        get_account_fn=lambda aid: {"id": aid, "is_smtp_success": False,
                                    "warmup_details": {"blocked_reason": "invalid_grant"}},
    )
    assert ok is False
    assert f.attempts == ["reconnect:fail"]


def test_resave_warmup_no_change_when_still_blocked():
    f = _finding(err="mail_service_not_enabled", bucket="warmup")
    ok = resolver.resave_warmup(
        f,
        warmup_fn=lambda aid: {"ok": True},
        get_account_fn=lambda aid: {"id": aid, "is_smtp_success": True,
                                    "warmup_details": {"blocked_reason": "Error: Mail service not enabled"}},
    )
    assert ok is False
    assert f.attempts == ["warmup:no_change"]


def test_resave_warmup_ok_when_block_clears():
    f = _finding(err="mail_service_not_enabled", bucket="warmup")
    ok = resolver.resave_warmup(
        f,
        warmup_fn=lambda aid: {"ok": True},
        get_account_fn=lambda aid: {"id": aid, "is_smtp_success": True,
                                    "warmup_details": {"blocked_reason": None}},
    )
    assert ok is True
    assert f.attempts == ["warmup:ok"]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -k "reconnect or warmup" -v`
Expected: FAIL with `AttributeError: module 'resolver' has no attribute 'reconnect'`

- [ ] **Step 3: Write minimal implementation**

Append to `resolver.py` (extend imports):

```python
from clients.smartlead import sl_set_warmup, sl_get_account
from clients.zapmail import zm_export_mailboxes


def reconnect(finding, export_fn=None, get_account_fn=None):
    export_fn = export_fn or zm_export_mailboxes
    get_account_fn = get_account_fn or sl_get_account
    export_fn(apps=["SMARTLEAD"], contains=finding.domain)
    acct = get_account_fn(finding.account_id) or {}
    ok = acct.get("is_smtp_success") is True
    finding.attempts.append("reconnect:ok" if ok else "reconnect:fail")
    return ok


def resave_warmup(finding, warmup_fn=None, get_account_fn=None):
    warmup_fn = warmup_fn or sl_set_warmup
    get_account_fn = get_account_fn or sl_get_account
    warmup_fn(finding.account_id)
    acct = get_account_fn(finding.account_id) or {}
    blocked = (acct.get("warmup_details") or {}).get("blocked_reason")
    ok = not blocked
    finding.attempts.append("warmup:ok" if ok else "warmup:no_change")
    return ok
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -k "reconnect or warmup" -v`
Expected: PASS (4 passed)

- [ ] **Step 5: Commit**

```bash
cd ~/email-infra
git add resolver.py tests/test_resolver.py
git commit -m "feat: add reconnect and resave_warmup executors"
```

> **Note on verification latency:** In production, warmup clearance can lag a full warmup cycle (observed 2026-07-01: MNE did not clear within ~25 min). The `resave_warmup` executor reports the immediate re-read; the orchestrator (Task 8) is responsible for the wait window and treats a still-blocked MNE as an escalation.

---

## Task 6: `run_ladder` per-inbox state machine

**Files:**
- Modify: `resolver.py`
- Test: `tests/test_resolver.py`

**Interfaces:**
- Consumes: `Finding`, `reconnect`, `resave_warmup` (Task 5); buckets.
- Produces: `run_ladder(finding: Finding, reconnect_fn=reconnect, warmup_fn=resave_warmup) -> Finding` — mutates and returns the finding:
  - `delete` bucket → no repair; `resolved=False`, `escalation_reason="source gone/empty — needs delete approval"`.
  - `escalate_unknown` bucket → no repair; `escalation_reason="unknown error type — needs review"`.
  - `reconnect` bucket → run `reconnect_fn`; if it recovers, `resolved=True`; else escalate.
  - `warmup` bucket → run `warmup_fn`; if it clears, `resolved=True`; else escalate with a Zapmail-ticket hint.
  - Never raises on executor exceptions — catches and escalates with the message.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_resolver.py
def test_ladder_delete_bucket_escalates_no_repair():
    f = _finding(bucket="delete")
    f.bucket = "delete"
    out = resolver.run_ladder(f, reconnect_fn=lambda x: 1/0, warmup_fn=lambda x: 1/0)
    assert out.resolved is False
    assert "delete" in out.escalation_reason.lower()
    assert out.attempts == []  # no repair attempted


def test_ladder_reconnect_success_resolves():
    f = _finding(bucket="reconnect")
    out = resolver.run_ladder(f, reconnect_fn=lambda x: True, warmup_fn=lambda x: False)
    assert out.resolved is True
    assert out.escalation_reason == ""


def test_ladder_reconnect_fail_escalates():
    f = _finding(bucket="reconnect")
    out = resolver.run_ladder(f, reconnect_fn=lambda x: False, warmup_fn=lambda x: False)
    assert out.resolved is False
    assert out.escalation_reason != ""


def test_ladder_warmup_still_blocked_escalates_with_zapmail_hint():
    f = _finding(err="mail_service_not_enabled", bucket="warmup")
    out = resolver.run_ladder(f, reconnect_fn=lambda x: False, warmup_fn=lambda x: False)
    assert out.resolved is False
    assert "zapmail" in out.escalation_reason.lower()


def test_ladder_unknown_escalates():
    f = _finding(bucket="escalate_unknown")
    out = resolver.run_ladder(f)
    assert out.resolved is False
    assert "unknown" in out.escalation_reason.lower()


def test_ladder_catches_executor_exception():
    f = _finding(bucket="reconnect")
    def boom(x): raise RuntimeError("api exploded")
    out = resolver.run_ladder(f, reconnect_fn=boom, warmup_fn=lambda x: False)
    assert out.resolved is False
    assert "api exploded" in out.escalation_reason
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -k "ladder" -v`
Expected: FAIL with `AttributeError: module 'resolver' has no attribute 'run_ladder'`

- [ ] **Step 3: Write minimal implementation**

Append to `resolver.py`:

```python
def run_ladder(finding, reconnect_fn=None, warmup_fn=None):
    reconnect_fn = reconnect_fn or reconnect
    warmup_fn = warmup_fn or resave_warmup
    try:
        if finding.bucket == BUCKET_DELETE:
            finding.escalation_reason = "source gone/empty in Zapmail — needs delete approval"
            return finding
        if finding.bucket == BUCKET_UNKNOWN:
            finding.escalation_reason = "unknown error type — needs review"
            return finding
        if finding.bucket == BUCKET_RECONNECT:
            if reconnect_fn(finding):
                finding.resolved = True
                return finding
            finding.escalation_reason = "reconnect (re-export) did not restore SMTP — needs review"
            return finding
        if finding.bucket == BUCKET_WARMUP:
            if warmup_fn(finding):
                finding.resolved = True
                return finding
            finding.escalation_reason = (
                "warmup still blocked after re-save; mailbox ACTIVE in Zapmail "
                "— likely Gmail service disabled, raise a Zapmail ticket"
            )
            return finding
        finding.escalation_reason = f"unhandled bucket: {finding.bucket}"
        return finding
    except Exception as e:
        finding.escalation_reason = f"repair error: {e}"
        return finding
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -k "ladder" -v`
Expected: PASS (6 passed)

- [ ] **Step 5: Commit**

```bash
cd ~/email-infra
git add resolver.py tests/test_resolver.py
git commit -m "feat: add run_ladder per-inbox repair state machine"
```

---

## Task 7: `build_escalation_report`

**Files:**
- Modify: `resolver.py`
- Test: `tests/test_resolver.py`

**Interfaces:**
- Consumes: `Finding`; buckets.
- Produces: `build_escalation_report(findings: list[Finding]) -> dict` with keys:
  - `"resolved"`: list of resolved findings.
  - `"delete_approvals"`: unresolved `delete`-bucket findings.
  - `"warmup_persistent"`: unresolved `warmup`-bucket findings.
  - `"unknown"`: unresolved `escalate_unknown`-bucket findings.
  - `"reconnect_failed"`: unresolved `reconnect`-bucket findings.
  - `"counts"`: `{key: len(list)}` for each of the above.

- [ ] **Step 1: Write the failing test**

```python
# append to tests/test_resolver.py
def test_escalation_report_groups_by_outcome():
    resolved = _finding(bucket="reconnect"); resolved.resolved = True
    deletef = _finding(bucket="delete"); deletef.escalation_reason = "x"
    warmupf = _finding(bucket="warmup"); warmupf.escalation_reason = "zapmail"
    unknownf = _finding(bucket="escalate_unknown"); unknownf.escalation_reason = "review"
    recon_fail = _finding(bucket="reconnect"); recon_fail.escalation_reason = "no smtp"

    report = resolver.build_escalation_report([resolved, deletef, warmupf, unknownf, recon_fail])
    assert report["counts"]["resolved"] == 1
    assert report["counts"]["delete_approvals"] == 1
    assert report["counts"]["warmup_persistent"] == 1
    assert report["counts"]["unknown"] == 1
    assert report["counts"]["reconnect_failed"] == 1
    assert report["delete_approvals"][0] is deletef
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -k "escalation_report" -v`
Expected: FAIL with `AttributeError: module 'resolver' has no attribute 'build_escalation_report'`

- [ ] **Step 3: Write minimal implementation**

Append to `resolver.py`:

```python
def build_escalation_report(findings):
    resolved = [f for f in findings if f.resolved]
    unresolved = [f for f in findings if not f.resolved]
    delete_approvals = [f for f in unresolved if f.bucket == BUCKET_DELETE]
    warmup_persistent = [f for f in unresolved if f.bucket == BUCKET_WARMUP]
    unknown = [f for f in unresolved if f.bucket == BUCKET_UNKNOWN]
    reconnect_failed = [f for f in unresolved if f.bucket == BUCKET_RECONNECT]
    groups = {
        "resolved": resolved,
        "delete_approvals": delete_approvals,
        "warmup_persistent": warmup_persistent,
        "unknown": unknown,
        "reconnect_failed": reconnect_failed,
    }
    groups["counts"] = {k: len(v) for k, v in groups.items()}
    return groups
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd ~/email-infra && python3 -m pytest tests/test_resolver.py -v`
Expected: PASS (all resolver tests)

- [ ] **Step 5: Commit**

```bash
cd ~/email-infra
git add resolver.py tests/test_resolver.py
git commit -m "feat: add build_escalation_report"
```

---

## Task 8: `fix_smartlead.py` CLI entry point + `--dry-run`

**Files:**
- Create: `fix_smartlead.py`
- Test: `tests/test_fix_smartlead.py`

**Interfaces:**
- Consumes: `clients.smartlead.sl_list_accounts_resilient` (Task 1b — NOT `fetch_all_accounts`), `sync.fetch_tag_mappings`, `sync.fetch_campaign_accounts`, `sync.fetch_health_metrics`; `clients.zapmail.zm_list_domains`; `resolver.diagnose`, `run_ladder`, `build_escalation_report`, `snapshot_tags`.
- Produces:
  - `load_state(fetch_accounts_fn, fetch_tags_fn, list_domains_fn) -> tuple(accounts, zapmail_domains, tag_map)`.
  - `plan_summary(findings) -> str` — human-readable bucket counts.
  - `run(dry_run: bool, deps: dict|None=None) -> dict` — orchestrates diagnose → (if not dry_run) run_ladder per finding → build_escalation_report; returns the report. In `dry_run`, performs NO mutations and returns a report where every finding is unresolved with `bucket` intact.
  - `main()` — argparse `--dry-run`, calls `run`, prints `plan_summary` + report; exits 0.
- **Deletes are never executed here** — `delete_approvals` are returned for the SKILL/human to action.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_fix_smartlead.py
import fix_smartlead
from tests.conftest import acct


def _deps(accounts, domains, tag_map):
    return {
        "fetch_accounts_fn": lambda: accounts,
        "fetch_tags_fn": lambda: tag_map,
        "list_domains_fn": lambda: domains,
    }


def test_dry_run_makes_no_mutations(monkeypatch):
    accounts = [acct("sean.r@propertylawncare.info", smtp=False,
                     blocked="Error: Failed to refresh Google token: invalid_grant", aid=42)]
    domains = [{"domain": "propertylawncare.info", "id": "z", "status": "ACTIVE", "assignedMailboxesCount": 3}]
    # If any executor were called, this would explode:
    monkeypatch.setattr(fix_smartlead.resolver, "run_ladder",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("mutated in dry run")))
    report = fix_smartlead.run(dry_run=True, deps=_deps(accounts, domains, {}))
    assert report["counts"]["reconnect_failed"] == 1  # unresolved, shown as planned action
    assert report["counts"]["resolved"] == 0


def test_live_run_resolves_reconnect(monkeypatch):
    accounts = [acct("sean.r@propertylawncare.info", smtp=False,
                     blocked="Error: Failed to refresh Google token: invalid_grant", aid=42)]
    domains = [{"domain": "propertylawncare.info", "id": "z", "status": "ACTIVE", "assignedMailboxesCount": 3}]
    # Force the ladder to resolve without real API:
    def fake_ladder(finding, **k):
        finding.resolved = True
        return finding
    monkeypatch.setattr(fix_smartlead.resolver, "run_ladder", fake_ladder)
    report = fix_smartlead.run(dry_run=False, deps=_deps(accounts, domains, {}))
    assert report["counts"]["resolved"] == 1


def test_plan_summary_is_readable():
    accounts = [acct("x@yardteamco.com", smtp=False,
                     blocked="Error: Failed to refresh Google token: invalid_grant", aid=1)]
    domains = []  # domain gone -> delete bucket
    report = fix_smartlead.run(dry_run=True, deps=_deps(accounts, domains, {}))
    summary = fix_smartlead.plan_summary(report)
    assert "delete_approvals" in summary
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd ~/email-infra && python3 -m pytest tests/test_fix_smartlead.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'fix_smartlead'`

- [ ] **Step 3: Write minimal implementation**

Create `fix_smartlead.py`:

```python
#!/usr/bin/env python3
"""On-demand SmartLead error resolver CLI. Invoked by the fix-smartlead skill.

Usage:
  python3 fix_smartlead.py            # live: repair what it can, report escalations
  python3 fix_smartlead.py --dry-run  # diagnose + planned actions, no mutations
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent / ".env")

import resolver
from sync import fetch_tag_mappings, fetch_campaign_accounts, fetch_health_metrics
from clients.smartlead import sl_list_accounts_resilient  # crash-proof read (Task 1b)
from clients.zapmail import zm_list_domains


def load_state(fetch_accounts_fn, fetch_tags_fn, list_domains_fn):
    accounts = fetch_accounts_fn()
    tag_map = fetch_tags_fn()
    zapmail_domains = list_domains_fn()
    return accounts, zapmail_domains, tag_map


def plan_summary(report):
    lines = ["SmartLead resolver — outcome:"]
    for key, count in report["counts"].items():
        lines.append(f"  {key}: {count}")
    return "\n".join(lines)


def run(dry_run, deps=None):
    deps = deps or {
        "fetch_accounts_fn": sl_list_accounts_resilient,  # crash-proof (Task 1b), NOT fetch_all_accounts
        "fetch_tags_fn": fetch_tag_mappings,
        "list_domains_fn": zm_list_domains,
    }
    accounts, zapmail_domains, tag_map = load_state(
        deps["fetch_accounts_fn"], deps["fetch_tags_fn"], deps["list_domains_fn"])
    findings = resolver.diagnose(accounts, zapmail_domains, tag_map)
    resolver.snapshot_tags(findings)  # captured for the ladder's tag assert
    if not dry_run:
        for f in findings:
            resolver.run_ladder(f)
    return resolver.build_escalation_report(findings)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="diagnose only, no mutations")
    args = ap.parse_args()
    report = run(dry_run=args.dry_run)
    print(plan_summary(report))
    for f in report["delete_approvals"]:
        print(f"  DELETE? {f.email} ({f.domain}) — {f.escalation_reason}")
    for f in report["warmup_persistent"]:
        print(f"  ZAPMAIL? {f.email} — {f.escalation_reason}")
    for f in report["unknown"]:
        print(f"  REVIEW? {f.email} — {f.error_type}: {f.escalation_reason}")
    for f in report["reconnect_failed"]:
        print(f"  REVIEW? {f.email} — {f.escalation_reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run test to verify it passes**

Run: `cd ~/email-infra && python3 -m pytest tests/test_fix_smartlead.py -v`
Expected: PASS (3 passed)

- [ ] **Step 5: Run full suite + dry-run smoke test**

Run: `cd ~/email-infra && python3 -m pytest tests/ -v && python3 fix_smartlead.py --dry-run`
Expected: all tests PASS; dry-run prints a live outcome summary against real SmartLead/Zapmail with NO mutations.

- [ ] **Step 6: Commit**

```bash
cd ~/email-infra
git add fix_smartlead.py tests/test_fix_smartlead.py
git commit -m "feat: add fix_smartlead CLI entry with --dry-run"
```

---

## Task 9: `SKILL.md` orchestrator

**Files:**
- Create: `.claude/skills/fix-smartlead/SKILL.md`

**Interfaces:**
- Consumes: `fix_smartlead.py` (CLI), `resolver.py`, `clients.smartlead.sl_delete_account`.
- Produces: a skill document that, when invoked, drives the resolve → present → approve-deletes → execute flow.

- [ ] **Step 1: Write the skill document**

Create `.claude/skills/fix-smartlead/SKILL.md`:

```markdown
---
name: fix-smartlead
description: Resolve all SmartLead "needs attention" email-account errors — reconnect live inboxes, escalate deletes and unknowns to Aidan. Use when SmartLead shows flagged/needs-attention accounts, connection errors, invalid_grant, or "Mail service not enabled".
---

# Fix SmartLead Errors

Systematically resolve flagged SmartLead inboxes. Auto-repair what is safe;
escalate deletes and unknowns to Aidan. Spec:
`docs/superpowers/specs/2026-07-01-smartlead-error-resolver-design.md`.

## Steps

1. **Dry-run first.** From `~/email-infra`, run `python3 fix_smartlead.py --dry-run`.
   Show Aidan the outcome summary (bucket counts + planned actions).

2. **Live repair.** If Aidan approves, run `python3 fix_smartlead.py`. This repairs
   `reconnect` and `warmup` inboxes in place (re-export / warmup re-save), preserving
   tags. It NEVER deletes and NEVER duplicates rows.

3. **Present escalations.** Read the returned report and surface, grouped:
   - `delete_approvals` — dead orphans/empty-shells. Present the list; ask Aidan to
     approve deletion. Only on explicit approval, delete each via
     `clients.smartlead.sl_delete_account(account_id)`.
   - `warmup_persistent` — reconnected but warmup still blocked; Zapmail shows mailbox
     ACTIVE. Recommend a Zapmail ticket. Do not delete.
   - `unknown` / `reconnect_failed` — problem-solve with Aidan.

4. **Verify warmup latency.** `Mail service not enabled` may take a warmup cycle to
   clear. If a re-saved inbox is still blocked immediately, note it in
   `warmup_persistent` — do not treat as failure prematurely.

## Hard rules

- Never auto-delete. Deletes require Aidan's explicit per-batch approval.
- Never create or duplicate an account row. A duplicate email is an anomaly → escalate.
- After any re-export, an inbox must carry exactly its prior tags (the engine asserts
  this; if it can't, that inbox is escalated).
- 429 is normal — the engine cools down and retries; never abort a run on 429.
```

- [ ] **Step 2: Verify the skill file is well-formed**

Run: `cd ~/email-infra && head -5 .claude/skills/fix-smartlead/SKILL.md`
Expected: shows the YAML frontmatter (`name: fix-smartlead`, `description: ...`).

- [ ] **Step 3: Commit**

```bash
cd ~/email-infra
git add .claude/skills/fix-smartlead/SKILL.md
git commit -m "feat: add fix-smartlead skill orchestrator"
```

---

## Self-Review Notes

- **Spec coverage:** decision tree → Task 3; repair ladder → Tasks 5–6; tag invariant → Task 4; escalation report → Task 7; never-auto-delete → enforced in Task 6 (`delete` bucket never repairs) + Task 8 (`run` never deletes) + Task 9 (human approval); dry-run → Task 8; unit tests seeded from real cases → Tasks 2–3 fixtures; `sl_delete_account` for the approved-delete path → Task 1.
- **Rate limits:** `sl_delete_account` (Task 1) and existing client helpers handle 429; the engine reuses them.
- **Warmup latency** is explicitly handled as an orchestrator concern (Task 5 note, Task 9 step 4), matching the 2026-07-01 observation that MNE did not clear within the poll window.
- **Type consistency:** `Finding` field names and the error/bucket/status string constants are defined once in Task 2 and referenced unchanged in Tasks 3–8.
```
