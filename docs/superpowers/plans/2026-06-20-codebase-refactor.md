# Email-Infra Codebase Refactor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate DRY/SRP violations by extracting shared API clients into reusable modules, then decomposing the three monolith files (dashboard.py, api/index.py, setup.py) into focused route/concern modules.

**Architecture:** Extract `clients/` layer first (SmartLead, Zapmail, registrars), then shared logic (health, cache), then decompose dashboard routes, then API routes. Each layer builds on the previous. Migration is additive — old imports work via re-exports until the final cleanup task.

**Tech Stack:** Python 3, Flask (api/index.py), http.server (dashboard.py), requests, Supabase

## Global Constraints

- Every extracted module must be importable standalone (no circular deps)
- Import DAG: `clients/*` → `health.py` → `cache.py` → `routes/*` → `dashboard.py`/`api/index.py`
- `clients/*` imports ONLY stdlib + requests
- No behavioral changes — pure move-and-import refactor
- Commit after each task
- Verify dashboard server starts after every change: `python3 dashboard.py 8888 &; sleep 2; curl -s http://localhost:8888/api/overview | head -c 100; kill %1`

---

### Task 1: Extract `clients/smartlead.py`

**Files:**
- Create: `clients/__init__.py`
- Create: `clients/smartlead.py`
- Modify: `setup.py` — remove SmartLead functions, add re-exports

**Interfaces:**
- Produces: `RateLimiter` class, `sl_url()`, `sl_create_email_account()`, `sl_set_warmup()`, `sl_internal_headers()`, `sl_gql()`, `sl_get_all_tags()`, `sl_create_tag()`, `sl_pick_unique_color()`, `sl_find_or_create_tag()`, `sl_dedup_check()`, `sl_tag_account()`, `sl_tag_accounts_bulk()`, `sl_list_accounts()`, `sl_get_account()`, `sl_update_account()`, `sl_verify_warmup()`, `sl_rest_limiter`, `sl_gql_limiter`, `TAG_COLOR_PALETTE`, all SmartLead constants

- [ ] **Step 1: Create `clients/__init__.py`**

```python
# empty — imports added as modules are created
```

- [ ] **Step 2: Create `clients/smartlead.py`**

Move the following from `setup.py` into `clients/smartlead.py`:

1. Constants (from setup.py lines 58-62):
   - `SMARTLEAD_API`, `SMARTLEAD_KEY`, `SMARTLEAD_INTERNAL_API`, `SMARTLEAD_GQL`, `SMARTLEAD_JWT`

2. `_RateLimiter` class (setup.py lines 341-358) — rename to `RateLimiter` (public API, drop underscore)

3. `_api_retry` function (setup.py lines 363-376)

4. Rate limiter instances (setup.py lines 360-361):
   ```python
   sl_rest_limiter = RateLimiter(max_requests=550, window_seconds=60)
   sl_gql_limiter = RateLimiter(max_requests=550, window_seconds=60)
   ```

5. `TAG_COLOR_PALETTE` (setup.py lines 657-667)

6. All `sl_*` functions (setup.py lines 547-868):
   - `sl_url`, `sl_create_email_account`, `sl_set_warmup`, `sl_internal_headers`
   - `sl_gql`, `sl_get_all_tags`, `sl_create_tag`, `sl_pick_unique_color`
   - `sl_find_or_create_tag`, `sl_dedup_check`, `sl_tag_account`, `sl_tag_accounts_bulk`
   - `sl_list_accounts`, `sl_get_account`, `sl_update_account`, `sl_verify_warmup`

The file should start with:
```python
import os
import sys
import time
import json
import hashlib
import requests

SMARTLEAD_API = os.environ.get("SMARTLEAD_API", "https://server.smartlead.ai/api/v1")
SMARTLEAD_KEY = os.environ.get("SMARTLEAD_API_KEY", "")
SMARTLEAD_INTERNAL_API = os.environ.get("SMARTLEAD_INTERNAL_API", "https://server.smartlead.ai/api")
SMARTLEAD_GQL = os.environ.get("SMARTLEAD_GQL", "https://fe-gql.smartlead.ai/v1/graphql")
SMARTLEAD_JWT = os.environ.get("SMARTLEAD_JWT", "")
```

For functions that call `log()` from setup.py, replace with a module-level logger:
```python
import logging
log = logging.getLogger("smartlead")
```

- [ ] **Step 3: Add backwards-compatible re-exports in `setup.py`**

At the top of `setup.py`, after existing imports, add:
```python
from clients.smartlead import (
    RateLimiter as _RateLimiter,
    sl_url, sl_create_email_account, sl_set_warmup, sl_internal_headers,
    sl_gql, sl_get_all_tags, sl_create_tag, sl_pick_unique_color,
    sl_find_or_create_tag, sl_dedup_check, sl_tag_account, sl_tag_accounts_bulk,
    sl_list_accounts, sl_get_account, sl_update_account, sl_verify_warmup,
    sl_rest_limiter as _sl_rest_limiter, sl_gql_limiter as _sl_gql_limiter,
    TAG_COLOR_PALETTE,
    SMARTLEAD_API, SMARTLEAD_KEY, SMARTLEAD_INTERNAL_API, SMARTLEAD_GQL, SMARTLEAD_JWT,
)
```

Delete the original function/class/constant definitions from setup.py (lines 341-868 approximately — the _RateLimiter class, rate limiter instances, _api_retry, and all sl_* functions + TAG_COLOR_PALETTE).

- [ ] **Step 4: Verify server starts**

```bash
cd ~/email-infra && python3 -c "from clients.smartlead import RateLimiter, sl_list_accounts, sl_gql; print('clients/smartlead.py OK')"
python3 -c "from setup import _RateLimiter, sl_list_accounts; print('setup.py re-exports OK')"
```

- [ ] **Step 5: Commit**

```bash
git add clients/ setup.py
git commit -m "refactor: extract clients/smartlead.py from setup.py"
```

---

### Task 2: Extract `clients/zapmail.py`

**Files:**
- Create: `clients/zapmail.py`
- Modify: `setup.py` — remove Zapmail functions, add re-exports

**Interfaces:**
- Consumes: `RateLimiter` from `clients/smartlead.py`
- Produces: `zm_headers()`, `zm_get()`, `zm_post()`, `zm_put()`, `zm_list_workspaces()`, `zm_list_domains()`, `zm_ai_domain_finder()`, `zm_check_domain_availability_batch()`, `zm_connect_domains()`, `zm_connect_domain_single()`, `zm_buy_addon_mailboxes()`, `zm_create_mailboxes()`, `zm_list_mailboxes()`, `zm_update_mailbox()`, `zm_set_forwarding()`, `zm_pick_unique_color()`, `zm_create_domain_tag()`, `zm_assign_domain_tag()`, `zm_list_domain_tags()`, `zm_add_third_party_account()`, `zm_export_mailboxes()`, `zm_get_workspace_id()`, `zm_find_domain()`, `zm_wait_for_domains_active()`, all Zapmail constants

- [ ] **Step 1: Create `clients/zapmail.py`**

Move the following from `setup.py`:

1. Constants (setup.py lines 56-57):
   ```python
   ZAPMAIL_API = os.environ.get("ZAPMAIL_API", "https://api.zapmail.ai/api")
   ZAPMAIL_KEY = os.environ.get("ZAPMAIL_API_KEY", "")
   ZAPMAIL_TAG_COLORS = [...]  # lines 495-500
   ```

2. All `zm_*` functions (setup.py lines 330-542, 913-988):
   - HTTP: `zm_headers`, `zm_get`, `zm_post`, `zm_put`
   - Workspace/domains: `zm_list_workspaces`, `zm_list_domains`, `zm_ai_domain_finder`, `zm_check_domain_availability_batch`, `zm_connect_domains`, `zm_connect_domain_single`, `zm_find_domain`, `zm_wait_for_domains_active`
   - Mailboxes: `zm_buy_addon_mailboxes`, `zm_create_mailboxes`, `zm_list_mailboxes`, `zm_update_mailbox`
   - Config: `zm_set_forwarding`, `zm_pick_unique_color`, `zm_create_domain_tag`, `zm_assign_domain_tag`, `zm_list_domain_tags`
   - Export: `zm_add_third_party_account`, `zm_export_mailboxes`
   - Workspace helper: `zm_get_workspace_id`

Import `RateLimiter` from sibling module:
```python
from clients.smartlead import RateLimiter, _api_retry
```

Create a zapmail-specific rate limiter:
```python
zm_rate_limiter = RateLimiter(max_requests=550, window_seconds=60)
```

For `zm_get`/`zm_post`/`zm_put`, use this limiter + `_api_retry`.

- [ ] **Step 2: Add re-exports in `setup.py`**

```python
from clients.zapmail import (
    zm_headers, zm_get, zm_post, zm_put,
    zm_list_workspaces, zm_list_domains, zm_ai_domain_finder,
    zm_check_domain_availability_batch, zm_connect_domains, zm_connect_domain_single,
    zm_buy_addon_mailboxes, zm_create_mailboxes, zm_list_mailboxes, zm_update_mailbox,
    zm_set_forwarding, zm_pick_unique_color, zm_create_domain_tag, zm_assign_domain_tag,
    zm_list_domain_tags, zm_add_third_party_account, zm_export_mailboxes,
    zm_get_workspace_id, zm_find_domain, zm_wait_for_domains_active,
    ZAPMAIL_API, ZAPMAIL_KEY, ZAPMAIL_TAG_COLORS,
)
```

Delete original definitions from setup.py.

- [ ] **Step 3: Verify**

```bash
python3 -c "from clients.zapmail import zm_list_domains, zm_headers; print('clients/zapmail.py OK')"
python3 -c "from setup import zm_list_domains; print('setup.py re-exports OK')"
```

- [ ] **Step 4: Commit**

```bash
git add clients/zapmail.py setup.py
git commit -m "refactor: extract clients/zapmail.py from setup.py"
```

---

### Task 3: Extract `clients/registrars.py`

**Files:**
- Create: `clients/registrars.py`
- Modify: `setup.py` — remove registrar classes/functions, add re-exports

**Interfaces:**
- Produces: `Porkbun` class, `Spaceship` class, `get_registrar()`, `get_configured_registrars()`, `set_nameservers_for_domain()`, `CLOUDNS_NAMESERVERS`, `porkbun_list_domains()`, `spaceship_list_domains()`, `porkbun_set_auto_renew()`, `spaceship_set_auto_renew()`, all registrar constants

- [ ] **Step 1: Create `clients/registrars.py`**

Move from `setup.py`:

1. Constants (lines 65-77):
   ```python
   PORKBUN_API = os.environ.get("PORKBUN_API", "https://api.porkbun.com/api/json/v3")
   PORKBUN_KEY = os.environ.get("PORKBUN_API_KEY", "")
   PORKBUN_SECRET = os.environ.get("PORKBUN_SECRET_KEY", "")
   SPACESHIP_API = os.environ.get("SPACESHIP_API", "https://spaceship.dev/api/v1")
   SPACESHIP_KEY = os.environ.get("SPACESHIP_API_KEY", "")
   SPACESHIP_SECRET = os.environ.get("SPACESHIP_SECRET_KEY", "")
   CLOUDNS_NAMESERVERS = ["pns61.cloudns.net", "pns62.cloudns.com", "pns63.cloudns.net", "pns64.cloudns.uk"]
   ```

2. `Porkbun` class (lines 163-214)
3. `Spaceship` class (lines 216-298)
4. `REGISTRARS` dict (lines 301-304)
5. `get_registrar()` (lines 306-308)
6. `get_configured_registrars()` (lines 310-312)
7. `set_nameservers_for_domain()` (lines 314-325)

Also add the dashboard-style domain listing and auto-renew functions as unified versions:
```python
def list_domains(registrar_name):
    """List domains from a registrar with normalized dict format."""
    # Merges porkbun_list_domains() and spaceship_list_domains() from dashboard.py
    # Returns: list[dict] with keys: domain, registrar, status, expires, auto_renew, created

def set_auto_renew(registrar_name, domain, enabled):
    """Toggle auto-renew for a domain. Merges porkbun_set_auto_renew/spaceship_set_auto_renew."""
    # Returns: dict {"success": bool, "message": str}
```

These replace 6 separate functions across dashboard.py and api/index.py:
- `dashboard.py`: `porkbun_list_domains()`, `spaceship_list_domains()`, `porkbun_set_auto_renew()`, `spaceship_set_auto_renew()`
- `api/index.py`: `_porkbun_list()`, `_spaceship_list()`, `_porkbun_set_ar()`, `_spaceship_set_ar()`

- [ ] **Step 2: Add re-exports in `setup.py`**

```python
from clients.registrars import (
    Porkbun, Spaceship, REGISTRARS,
    get_registrar, get_configured_registrars, set_nameservers_for_domain,
    CLOUDNS_NAMESERVERS, PORKBUN_API, PORKBUN_KEY, PORKBUN_SECRET,
    SPACESHIP_API, SPACESHIP_KEY, SPACESHIP_SECRET,
)
```

Delete original definitions from setup.py.

- [ ] **Step 3: Verify**

```bash
python3 -c "from clients.registrars import Porkbun, Spaceship, list_domains, set_auto_renew; print('clients/registrars.py OK')"
python3 -c "from setup import Porkbun, set_nameservers_for_domain; print('setup.py re-exports OK')"
```

- [ ] **Step 4: Commit**

```bash
git add clients/registrars.py setup.py
git commit -m "refactor: extract clients/registrars.py from setup.py"
```

---

### Task 4: Update all direct consumers to import from `clients/`

**Files:**
- Modify: `dashboard.py` — replace `from setup import` SmartLead/Zapmail/registrar symbols with `from clients.*`
- Modify: `sync.py` — same
- Modify: `marsha.py` — same
- Modify: `pipeline_engine.py` — same
- Modify: `pipeline.py` — same
- Modify: `audit.py` — same
- Modify: `zapmail_ops.py` — same
- Modify: `create_generic_groups.py` — same
- Modify: `api/index.py` — replace inline SmartLead/registrar code with `from clients.*`
- Modify: all 16 scripts in `scripts/` — same

**Interfaces:**
- Consumes: `clients/smartlead.py`, `clients/zapmail.py`, `clients/registrars.py`

- [ ] **Step 1: Update `dashboard.py` imports**

Replace the two `from setup import` blocks (lines 38-44 and 142-143):

Old:
```python
from setup import (
    sl_get_all_tags, sl_find_or_create_tag, sl_tag_account,
    sl_gql,
    zm_list_domain_tags, zm_create_domain_tag, zm_assign_domain_tag,
    zm_set_forwarding, zm_list_domains,
    SMARTLEAD_API, SMARTLEAD_KEY, SMARTLEAD_INTERNAL_API,
    ...
)
from setup import _RateLimiter
_sl_rate = _RateLimiter(max_requests=550, window_seconds=60)
```

New:
```python
from clients.smartlead import (
    RateLimiter, sl_rest_limiter as _sl_rate,
    sl_get_all_tags, sl_find_or_create_tag, sl_tag_account, sl_gql,
    sl_internal_headers, SMARTLEAD_API, SMARTLEAD_KEY, SMARTLEAD_INTERNAL_API,
    SMARTLEAD_JWT,
)
from clients.zapmail import (
    zm_headers, zm_list_domains, zm_list_domain_tags, zm_create_domain_tag,
    zm_assign_domain_tag, zm_set_forwarding,
)
from clients.registrars import (
    list_domains as registrar_list_domains,
    set_auto_renew as registrar_set_auto_renew,
    PORKBUN_API, PORKBUN_KEY, PORKBUN_SECRET,
    SPACESHIP_API, SPACESHIP_KEY, SPACESHIP_SECRET,
)
```

Delete dashboard.py's own `sl_internal_headers()` (lines 139-140), `sl_list_accounts()` (lines 146-163), `zm_headers()` (lines 168-169), `zm_list_domains()` (lines 172-187), `porkbun_list_domains()` (lines 203-225), `spaceship_list_domains()` (lines 228-263), `porkbun_set_auto_renew()` (lines 266-278), `spaceship_set_auto_renew()` (lines 281-291). These are now in `clients/`.

For `sl_list_accounts` specifically — dashboard.py has a custom version that returns `None` on 429 (for cache fallback). Add this variant to `clients/smartlead.py`:
```python
def sl_list_accounts_safe(offset=0, limit=100):
    """Like sl_list_accounts but returns None on 429 (caller uses cache fallback)."""
    sl_rest_limiter.wait()
    try:
        r = requests.get(f"{SMARTLEAD_API}/email-accounts/", params={"api_key": SMARTLEAD_KEY, "offset": offset, "limit": limit}, timeout=30)
        if r.status_code == 429:
            return None
        return r.json()
    except Exception:
        return []
```

Update dashboard.py to use `from clients.smartlead import sl_list_accounts_safe as sl_list_accounts`.

- [ ] **Step 2: Update `api/index.py`**

Replace `_sl_request()` (lines 362-371) with import from `clients/smartlead.py`.
Replace `_porkbun_list()`, `_spaceship_list()`, `_porkbun_set_ar()`, `_spaceship_set_ar()` (lines 981-1041) with imports from `clients/registrars.py`.

Add at top:
```python
from clients.smartlead import sl_rest_limiter, SMARTLEAD_API, SMARTLEAD_KEY
from clients.registrars import list_domains as registrar_list_domains, set_auto_renew as registrar_set_auto_renew
```

Update callsites in `domains_inventory()` and `domains_set_auto_renew()` to use the new unified functions.

- [ ] **Step 3: Update `sync.py`, `marsha.py`, `audit.py`, `pipeline_engine.py`, `pipeline.py`, `zapmail_ops.py`, `create_generic_groups.py`**

For each file, change `from setup import <symbol>` to `from clients.smartlead import <symbol>` or `from clients.zapmail import <symbol>` as appropriate. Keep `from setup import log, ...` for non-client symbols that remain in setup.py.

Key mapping:
- `_RateLimiter` → `from clients.smartlead import RateLimiter`
- `sl_*` → `from clients.smartlead import sl_*`
- `zm_*` → `from clients.zapmail import zm_*`
- `SMARTLEAD_*` → `from clients.smartlead import SMARTLEAD_*`
- `set_nameservers_for_domain` → `from clients.registrars import set_nameservers_for_domain`
- `log`, `save_config`, `load_config`, `calculate_infra`, `generate_mailbox_specs`, `generate_domain_names`, `PROFILE_PHOTO_URL`, etc. → keep `from setup import`

- [ ] **Step 4: Update all 16 scripts in `scripts/`**

Same mapping as Step 3. Each script file: change the `from setup import (...)` block to split between `from clients.smartlead import ...`, `from clients.zapmail import ...`, `from clients.registrars import ...`, and `from setup import ...` (for non-client symbols only).

- [ ] **Step 5: Remove re-exports from `setup.py`**

Now that all consumers import directly from `clients/`, delete the re-export block added in Tasks 1-3 from `setup.py`. setup.py itself should `from clients.smartlead import ...` only the symbols it actually uses internally (in `run_pipeline` etc.), not re-export them.

- [ ] **Step 6: Verify**

```bash
python3 -c "import dashboard; print('dashboard OK')"
python3 -c "import sync; print('sync OK')"
python3 -c "import marsha; print('marsha OK')"
python3 -c "import setup; print('setup OK')"
python3 -c "from api.index import app; print('api OK')"
```

- [ ] **Step 7: Commit**

```bash
git add -A
git commit -m "refactor: update all imports to use clients/ directly, remove setup.py re-exports"
```

---

### Task 5: Extract `health.py`

**Files:**
- Create: `health.py`
- Modify: `dashboard.py` — remove health functions, import from `health.py`

**Interfaces:**
- Produces: `parse_rate(value) -> float`, `calculate_health_score(account_data) -> int`, `group_accounts_by_domain(accounts) -> dict`, `get_health_metrics() -> dict`, `get_warmup_start_dates() -> dict`

- [ ] **Step 1: Create `health.py`**

Move from `dashboard.py` (lines 463-612):
- `get_health_metrics()` (line 463)
- `get_warmup_start_dates()` (line 493)
- `parse_rate()` (line 512)
- `calculate_health_score()` (line 523)
- `group_accounts_by_domain()` (line 588)

These are pure functions — no state, no cache. They may need Supabase imports for `get_health_metrics` and `get_warmup_start_dates`:
```python
import os
import requests
from datetime import datetime, timedelta
```

- [ ] **Step 2: Update `dashboard.py`**

Replace removed functions with:
```python
from health import (
    parse_rate, calculate_health_score, group_accounts_by_domain,
    get_health_metrics, get_warmup_start_dates,
)
```

- [ ] **Step 3: Verify**

```bash
python3 -c "from health import calculate_health_score, parse_rate; print('health.py OK')"
```

- [ ] **Step 4: Commit**

```bash
git add health.py dashboard.py
git commit -m "refactor: extract health.py from dashboard.py"
```

---

### Task 6: Extract `cache.py`

**Files:**
- Create: `cache.py`
- Modify: `dashboard.py` — remove cache/sync code, import from `cache.py`

**Interfaces:**
- Consumes: `clients/smartlead.py`, `health.py`
- Produces: `get_cached_overview() -> dict`, `set_cached_overview(data)`, `invalidate_cache()`, `patch_campaign_cache(cache_data, campaign_id, updates)`, `start_sync_thread()`, `_sync_loop()`

- [ ] **Step 1: Create `cache.py`**

Move from `dashboard.py`:
- `_sync_smartlead_data()` (line 1130)
- `_sync_loop()` (line 1191)
- `start_sync_thread()` (line 1206)
- `invalidate_cache()` (line 1213)
- `_patch_campaign_cache_assign()` (line 2042)
- `_patch_campaign_cache_unassign()` (line 2053)

Add the cache state:
```python
import threading

_cache_lock = threading.Lock()
_cached_overview = None
_cache_stale = True

def get_cached_overview():
    with _cache_lock:
        return _cached_overview

def set_cached_overview(data):
    global _cached_overview, _cache_stale
    with _cache_lock:
        _cached_overview = data
        _cache_stale = False

def invalidate_cache():
    global _cache_stale
    with _cache_lock:
        _cache_stale = True

def is_cache_stale():
    with _cache_lock:
        return _cache_stale
```

Merge `_patch_campaign_cache_assign` and `_patch_campaign_cache_unassign` into a single:
```python
def patch_campaign_cache(campaign_id, field, value):
    """Update a single field on a cached campaign stat entry."""
```

- [ ] **Step 2: Update `dashboard.py`**

Replace cache globals and functions with imports from `cache.py`. Update all callsites that read/write cache to use the new functions.

- [ ] **Step 3: Verify**

```bash
python3 -c "from cache import get_cached_overview, invalidate_cache, start_sync_thread; print('cache.py OK')"
```

- [ ] **Step 4: Commit**

```bash
git add cache.py dashboard.py
git commit -m "refactor: extract cache.py from dashboard.py"
```

---

### Task 7: Extract dashboard `routes/overview.py`

**Files:**
- Create: `routes/__init__.py`
- Create: `routes/overview.py`
- Modify: `dashboard.py` — remove overview functions, import from routes

**Interfaces:**
- Consumes: `cache.py`, `health.py`, `clients/smartlead.py`
- Produces: `api_overview(auth_ok) -> dict`, `_compute_overview() -> dict`, `_compute_client_accounts(client_id) -> dict`, `_check_inbox_group_drift() -> list`, `get_crm_client_names() -> list`, `is_crm_client(account) -> bool`

- [ ] **Step 1: Create `routes/__init__.py`** (empty)

- [ ] **Step 2: Create `routes/overview.py`**

Move from `dashboard.py`:
- `get_crm_client_names()` (line 105)
- `is_crm_client()` (line 127)
- `_normalize_client_name()` (line 98) + `_CLIENT_NAME_ALIASES` (line 92)
- `api_overview()` (line 1302)
- `_compute_overview()` (line 612) — the big 350-line function
- `_compute_client_accounts()` (line 969)
- `_check_inbox_group_drift()` (line 1064)
- `api_client_accounts()` (line 1402)
- `api_unassigned()` (line 1422)
- `api_debug_supabase()` (line 1440)
- `api_untagged_count()` (line 1635)

- [ ] **Step 3: Update `dashboard.py` routing**

In `DashboardHandler.do_GET`, replace inline calls with:
```python
from routes.overview import api_overview, api_client_accounts, api_unassigned, api_untagged_count
```

- [ ] **Step 4: Verify**

```bash
python3 -c "from routes.overview import api_overview, _compute_overview; print('routes/overview.py OK')"
```

- [ ] **Step 5: Commit**

```bash
git add routes/ dashboard.py
git commit -m "refactor: extract routes/overview.py from dashboard.py"
```

---

### Task 8: Extract dashboard `routes/campaigns.py`

**Files:**
- Create: `routes/campaigns.py`
- Modify: `dashboard.py` — remove campaign functions, update routing

**Interfaces:**
- Consumes: `cache.py`, `clients/smartlead.py`
- Produces: `api_acquisition() -> dict`, `_compute_acquisition() -> dict`, `api_acquisition_assignments() -> dict`, `api_acquisition_campaigns() -> dict`, `api_assign_group_campaign(body) -> dict`, `api_remove_from_campaign(body) -> dict`, `api_remove_from_all_campaigns(body) -> dict`, `api_inbox_campaigns(email) -> dict`

- [ ] **Step 1: Create `routes/campaigns.py`**

Move from `dashboard.py`:
- `api_acquisition()` (line 1777)
- `_compute_acquisition()` (line 1793)
- `api_inbox_groups()` (line 1880)
- `api_acquisition_assignments()` (line 1907)
- `_find_empty_acquisition_campaigns()` (line 1966)
- `api_acquisition_campaigns()` (line 2001)
- `api_assign_group_campaign()` (line 2067)
- `api_inbox_campaigns()` (line 2535)
- `api_remove_from_campaign()` (line 2559)
- `api_remove_from_all_campaigns()` (line 2593)

Campaign cache mutations call `cache.patch_campaign_cache()` instead of directly modifying globals.

- [ ] **Step 2: Update `dashboard.py` routing**

- [ ] **Step 3: Verify & Commit**

```bash
git add routes/campaigns.py dashboard.py
git commit -m "refactor: extract routes/campaigns.py from dashboard.py"
```

---

### Task 9: Extract dashboard `routes/domains.py`

**Files:**
- Create: `routes/domains.py`
- Modify: `dashboard.py` — remove domain functions, update routing

**Interfaces:**
- Consumes: `clients/zapmail.py`, `clients/registrars.py`, `cache.py`
- Produces: `api_zapmail() -> dict`, `api_domains() -> dict`, `api_zapmail_sync() -> dict`, `api_domain_inventory() -> dict`, `api_domains_list() -> dict`, `api_aging_pool() -> dict`, `api_aging_pool_add(body) -> dict`, `api_aging_pool_activate(body) -> dict`, `api_subscriptions() -> dict`, `api_domain_renewals() -> dict`, `api_wallet() -> dict`, `api_placement_tests() -> dict`

- [ ] **Step 1: Create `routes/domains.py`**

Move from `dashboard.py`:
- `api_zapmail()` (line 2158)
- `api_domains()` (line 2230)
- `api_zapmail_sync()` (line 2269)
- `_send_inventory_alert()` (line 2634)
- `api_domain_inventory()` (line 2657)
- `api_domains_list()` (line 2681)
- `api_aging_pool()` (line 2700)
- `api_aging_pool_add()` (line 2772)
- `api_aging_pool_activate()` (line 2805)
- `api_placement_tests()` (line 2841)
- `api_subscriptions()` (line 2846)
- `api_domain_renewals()` (line 2890)
- `sync_domain_renewals()` (line 2898)
- `api_wallet()` (line 2624)
- `sync_spaceship_to_sheet()` (line 1223)

- [ ] **Step 2: Update routing & verify & commit**

```bash
git add routes/domains.py dashboard.py
git commit -m "refactor: extract routes/domains.py from dashboard.py"
```

---

### Task 10: Extract dashboard `routes/groups.py`

**Files:**
- Create: `routes/groups.py`
- Modify: `dashboard.py` — remove group functions, update routing

**Interfaces:**
- Consumes: `clients/smartlead.py`, `cache.py`, `health.py`
- Produces: `_load_sr_groups() -> dict`, `_warmup_days(account) -> int`, `_compute_group_stats(group) -> dict`, `_enrich_groups_with_campaigns(groups) -> list`, `api_generic_groups() -> dict`, `next_generic_name() -> str`, `swap_client_group(body) -> dict`, `api_rotation_status() -> dict`

- [ ] **Step 1: Create `routes/groups.py`**

Move from `dashboard.py`:
- `_load_sr_groups()` (line 1472)
- `_warmup_days()` (line 1483)
- `_compute_group_stats()` (line 1495)
- `_enrich_groups_with_campaigns()` (line 1645)
- `api_generic_groups()` (line 2937)
- `next_generic_name()` (line 4137)
- `swap_client_group()` (line 3940)
- `api_rotation_status()` (line 4055)
- `get_global_campaign_counts()` (line 1321)
- `get_global_campaign_details()` (line 1394)

- [ ] **Step 2: Update routing & verify & commit**

```bash
git add routes/groups.py dashboard.py
git commit -m "refactor: extract routes/groups.py from dashboard.py"
```

---

### Task 11: Extract dashboard `routes/client_ops.py`

**Files:**
- Create: `routes/client_ops.py`
- Modify: `dashboard.py` — remove SSE/client functions, update routing

**Interfaces:**
- Consumes: `clients/smartlead.py`, `clients/zapmail.py`, `clients/registrars.py`, `cache.py`
- Produces: `delete_client_infra_sse(params, write_fn)`, `transition_client_sse(params, write_fn)`, `assign_client_sse(params, write_fn)`, `api_clients_list() -> dict`, `api_client_trends(client_id, days) -> dict`

SSE functions take `write_fn` callback instead of handler reference:
```python
def delete_client_infra_sse(params, write_fn):
    """Stream SSE events. write_fn(str) writes to the HTTP response."""
```

The handler calls them as:
```python
def write_fn(data):
    self.wfile.write(data.encode() if isinstance(data, str) else data)
    self.wfile.flush()
delete_client_infra_sse(params, write_fn)
```

- [ ] **Step 1: Create `routes/client_ops.py`**

Move from `dashboard.py`:
- `delete_client_infra_sse()` (line 3333)
- `transition_client_sse()` (line 3458)
- `api_clients_list()` (line 3641)
- `assign_client_sse()` (line 3668)
- `api_client_trends()` (line 3166)
- `debug_client_trends()` (line 3082)

Refactor SSE functions to take `(params, write_fn)` instead of using `self.wfile` directly.

- [ ] **Step 2: Update routing & verify & commit**

```bash
git add routes/client_ops.py dashboard.py
git commit -m "refactor: extract routes/client_ops.py from dashboard.py"
```

---

### Task 12: Extract dashboard `routes/pipeline.py` and `routes/replacements.py`

**Files:**
- Create: `routes/pipeline.py`
- Create: `routes/replacements.py`
- Modify: `dashboard.py` — remove pipeline/replacement functions, update routing

**Interfaces:**
- `routes/pipeline.py` produces: `api_pipeline_new_client(body)`, `api_pipeline_replacement(body)`, `api_pipeline_new_acquisition(body)`, `api_pipeline_active()`, `api_pipeline_detail(pipeline_id)`, `api_pipeline_retry(body)`, `api_pipeline_skip_step(body)`, `build_pipeline_config(body)`, `cleanup_stuck_pipelines()`
- `routes/replacements.py` produces: `api_get_replacements()`, `api_create_replacement(body)`, `api_update_replacement(body)`, `api_delete_replacement(body)`

- [ ] **Step 1: Create both files**

Move from `dashboard.py`:

`routes/pipeline.py`:
- `api_pipeline_new_client()` (line 2321)
- `api_pipeline_replacement()` (line 2350)
- `api_pipeline_new_acquisition()` (line 2355)
- `api_pipeline_active()` (line 2400)
- `api_pipeline_detail()` (line 2440)
- `api_pipeline_retry()` (line 2448)
- `api_pipeline_skip_step()` (line 2486)
- `build_pipeline_config()` (line 4078)
- `cleanup_stuck_pipelines()` (line 4641)

`routes/replacements.py`:
- `api_get_replacements()` (line 1682)
- `api_create_replacement()` (line 1686)
- `api_update_replacement()` (line 1721)
- `api_delete_replacement()` (line 1764)

- [ ] **Step 2: Update routing & verify & commit**

```bash
git add routes/pipeline.py routes/replacements.py dashboard.py
git commit -m "refactor: extract routes/pipeline.py and routes/replacements.py from dashboard.py"
```

---

### Task 13: Extract API `api/routes/` modules

**Files:**
- Create: `api/routes/__init__.py`
- Create: `api/routes/overview.py`
- Create: `api/routes/groups.py`
- Create: `api/routes/domains.py`
- Create: `api/routes/wizard.py`
- Create: `api/routes/replacements.py`
- Modify: `api/index.py` — keep Flask app + auth + static serving, import route handlers

**Interfaces:**
- Consumes: `clients/*`

- [ ] **Step 1: Create `api/routes/__init__.py`** (empty)

- [ ] **Step 2: Create `api/routes/overview.py`**

Move from `api/index.py`:
- `crm_clients()` (line ~85)
- `overview()` (line ~100)
- `health_history()` (line ~180)
- `trigger_sync()` (line ~200)
- `refresh_stats()` (line ~220)
- `sync_progress()` (line ~355)
- `_refresh_warmup_days()` (line ~240)
- `_refresh_campaigns()` (line ~280)

These remain Flask route handlers. Use Blueprint:
```python
from flask import Blueprint, request, jsonify
overview_bp = Blueprint('overview', __name__)

@overview_bp.route('/api/overview')
def overview():
    ...
```

- [ ] **Step 3: Create `api/routes/groups.py`**

Move from `api/index.py`:
- `swap_group()` (line ~447)
- `assign_group()` (line ~520)
- `unassign_group()` (line ~600)
- `assign_generic_to_client()` (line ~680)
- `update_forwarding()` (line ~800)
- `_resolve_group_account_ids()` (line ~425)
- `_update_cache_campaigns()` (line ~390)
- `_get_campaign_name()` (line ~410)

Use Blueprint: `groups_bp = Blueprint('groups', __name__)`

- [ ] **Step 4: Create `api/routes/domains.py`**

Move from `api/index.py`:
- `subscriptions()` (line ~889)
- `domain_renewals()` (line ~930)
- `domains_inventory()` (line ~960)
- `domains_sync_one_registrar()` (line ~1060)
- `domains_set_auto_renew()` (line ~1090)

Use Blueprint: `domains_bp = Blueprint('domains', __name__)`

- [ ] **Step 5: Create `api/routes/wizard.py`**

Move from `api/index.py` (the largest chunk, ~1400 lines):
- All domain purchase functions: `find_available_domains()`, `check_domains()`, `purchase_domains()`, `purchase_one_domain()`, `available_domains()`
- All group creation functions: `create_generic_group()`, `group_connect_domains()`, `group_setup_domain()`, `group_fix_photos()`
- All finalization functions: `group_check_mailbox_status()`, `group_export_smartlead()`, `group_find_smartlead_accounts()`, `group_setup_tags()`, `group_finalize_account()`, `finalize_generic_group()`
- State management: `group_save_state()`, `group_wizard_state()`
- Helpers: `_add_generic_group_to_cache()`, `_gen_domain_name()`

Use Blueprint: `wizard_bp = Blueprint('wizard', __name__)`

- [ ] **Step 6: Create `api/routes/replacements.py`**

Move from `api/index.py`:
- `get_replacements()`, `create_replacement()`, `update_replacement()`, `delete_replacement()`

Use Blueprint: `replacements_bp = Blueprint('replacements', __name__)`

- [ ] **Step 7: Update `api/index.py`**

Keep: Flask app creation, `_check_auth()`, `_cors()`, `_get_cache()`, static file serving, healthz, auth_check, catch_all.

Register blueprints:
```python
from api.routes.overview import overview_bp
from api.routes.groups import groups_bp
from api.routes.domains import domains_bp
from api.routes.wizard import wizard_bp
from api.routes.replacements import replacements_bp

app.register_blueprint(overview_bp)
app.register_blueprint(groups_bp)
app.register_blueprint(domains_bp)
app.register_blueprint(wizard_bp)
app.register_blueprint(replacements_bp)
```

- [ ] **Step 8: Verify**

```bash
python3 -c "from api.index import app; print(app.url_map)" | head -20
```

Confirm all routes are registered.

- [ ] **Step 9: Commit**

```bash
git add api/ 
git commit -m "refactor: decompose api/index.py into Flask Blueprints"
```

---

### Task 14: Final cleanup and line count verification

**Files:**
- Modify: `setup.py` — remove any remaining dead code
- All files — remove unused imports

- [ ] **Step 1: Verify final line counts**

```bash
wc -l dashboard.py api/index.py setup.py clients/*.py health.py cache.py routes/*.py api/routes/*.py
```

Expected:
- `dashboard.py`: ~500 lines (routing only)
- `api/index.py`: ~350 lines (Flask app + auth + static)
- `setup.py`: ~1500 lines (pipeline + CLI)
- `clients/smartlead.py`: ~400 lines
- `clients/zapmail.py`: ~350 lines
- `clients/registrars.py`: ~250 lines
- Route modules: 100-500 lines each

- [ ] **Step 2: Run import verification across all files**

```bash
for f in dashboard.py sync.py marsha.py setup.py audit.py pipeline.py pipeline_engine.py zapmail_ops.py create_generic_groups.py; do
    python3 -c "import ${f%.py}" && echo "$f OK" || echo "$f FAIL"
done
python3 -c "from api.index import app; print('api OK')"
```

- [ ] **Step 3: Start dashboard server and test key endpoints**

```bash
python3 dashboard.py 8888 &
sleep 3
curl -s http://localhost:8888/api/overview | python3 -c "import sys,json; d=json.load(sys.stdin); print(f'clients: {len(d.get(\"clients\", []))}')"
curl -s http://localhost:8888/api/acquisition | python3 -c "import sys,json; print('OK')" 
curl -s http://localhost:8888/api/domains | python3 -c "import sys,json; print('OK')"
kill %1
```

- [ ] **Step 4: Remove unused imports from all modified files**

Scan each file for imports that are no longer used after the refactor.

- [ ] **Step 5: Final commit**

```bash
git add -A
git commit -m "refactor: final cleanup — remove dead code and unused imports"
```
