# Email-Infra Codebase Refactor

## Problem

Three monolith files with massive duplication:

- `dashboard.py` (4714 lines) — local HTTP server, 60+ endpoints, 9+ concerns
- `api/index.py` (3064 lines) — Vercel serverless Flask API, overlapping endpoints
- `setup.py` (2503 lines) — pipeline orchestration, owns API clients others duplicate

SmartLead client code exists in all 3 files. Zapmail client in 3 files. Registrar ops in 3 files. Rate limiters instantiated 8+ times. SRP/DRY grades: F.

## Design

### Layer 1: Shared API Clients (`clients/`)

Extract three modules. All servers import from here. Single source of truth.

#### `clients/smartlead.py`
- `_RateLimiter` class (currently in `setup.py:341`, imported by dashboard/marsha/scripts)
- `sl_url()`, `sl_list_accounts()`, `sl_get_account()`, `sl_update_account()`
- `sl_create_tag()`, `sl_find_or_create_tag()`, `sl_tag_account()`, `sl_tag_accounts_bulk()`
- `sl_get_all_tags()`, `sl_pick_unique_color()`, `sl_dedup_check()`
- `sl_gql()`, `sl_internal_headers()`
- `sl_set_warmup()`, `sl_verify_warmup()`
- `sl_create_email_account()`
- REST and GQL rate limiter instances (one each, shared)

#### `clients/zapmail.py`
- `zm_headers()`, `zm_get()`, `zm_post()`, `zm_put()`
- `zm_list_workspaces()`, `zm_list_domains()`, `zm_find_domain()`
- `zm_connect_domains()`, `zm_connect_domain_single()`
- `zm_buy_addon_mailboxes()`, `zm_create_mailboxes()`, `zm_list_mailboxes()`, `zm_update_mailbox()`
- `zm_set_forwarding()`, `zm_export_mailboxes()`
- `zm_create_domain_tag()`, `zm_assign_domain_tag()`, `zm_list_domain_tags()`
- `zm_ai_domain_finder()`, `zm_check_domain_availability_batch()`
- `zm_get_workspace_id()`, `zm_wait_for_domains_active()`
- Rate limiter instance

#### `clients/registrars.py`
- `class Porkbun` — register, check availability, manage DNS, list domains, set auto-renew
- `class Spaceship` — same interface
- `get_registrar()`, `get_configured_registrars()`
- `set_nameservers_for_domain()`
- `porkbun_list_domains()`, `spaceship_list_domains()` (dashboard versions)
- `porkbun_set_auto_renew()`, `spaceship_set_auto_renew()`

#### `clients/__init__.py`
Re-exports for convenience: `from clients.smartlead import ...` etc.

### Layer 2: Shared Logic Modules

#### `health.py`
- `parse_rate()`, `calculate_health_score()`, `group_accounts_by_domain()`
- `get_health_metrics()`, `get_warmup_start_dates()`
- Pure functions, no state

#### `cache.py`
- Owns the mutable in-memory cache (currently globals in dashboard.py)
- `get_cached_overview()`, `set_cached_overview()`, `invalidate_cache()`
- `patch_campaign_cache()` — single place for campaign cache mutations
- `_sync_loop()`, `start_sync_thread()`
- All route modules read/write cache through this module, never own state directly

### Layer 3: Dashboard Route Decomposition

`dashboard.py` becomes a thin HTTP router (~500 lines). Route handlers move to:

#### `routes/overview.py` (~300 lines)
- `api_overview()` — reads from `cache.py`
- `_compute_overview()` — the 350-line aggregation function
- `_compute_client_accounts()`
- `_check_inbox_group_drift()`
- CRM client helpers: `get_crm_client_names()`, `is_crm_client()`

#### `routes/campaigns.py` (~300 lines)
- `api_acquisition()`, `_compute_acquisition()`
- `api_acquisition_assignments()`, `api_acquisition_campaigns()`
- `api_assign_group_campaign()`, `api_remove_from_campaign()`, `api_remove_from_all_campaigns()`
- `_find_empty_acquisition_campaigns()`
- Campaign cache patch calls go through `cache.py`

#### `routes/domains.py` (~400 lines)
- `api_zapmail()`, `api_domains()`, `api_zapmail_sync()`
- `api_domain_inventory()`, `api_domains_list()`
- `api_aging_pool()`, `api_aging_pool_add()`, `api_aging_pool_activate()`
- `api_subscriptions()`, `api_domain_renewals()`, `sync_domain_renewals()`
- `api_wallet()`, `api_placement_tests()`
- `sync_spaceship_to_sheet()`

#### `routes/groups.py` (~350 lines)
- `api_inbox_groups()`, `_compute_group_stats()`
- `api_generic_groups()`, `next_generic_name()`
- `swap_client_group()`
- `api_rotation_status()`
- `_load_sr_groups()`, `_warmup_days()`, `_enrich_groups_with_campaigns()`

#### `routes/client_ops.py` (~500 lines)
- `delete_client_infra_sse()`, `transition_client_sse()`, `assign_client_sse()`
- `api_clients_list()`
- `api_client_trends()`, `debug_client_trends()`
- SSE functions receive a `write_fn` callback (not the handler object)

#### `routes/pipeline.py` (~250 lines)
- `api_pipeline_new_client()`, `api_pipeline_replacement()`, `api_pipeline_new_acquisition()`
- `api_pipeline_active()`, `api_pipeline_detail()`
- `api_pipeline_retry()`, `api_pipeline_skip_step()`
- `build_pipeline_config()`
- `cleanup_stuck_pipelines()`

#### `routes/replacements.py` (~100 lines)
- `api_get_replacements()`, `api_create_replacement()`
- `api_update_replacement()`, `api_delete_replacement()`

#### `dashboard.py` (remains, ~500 lines)
- `DashboardHandler` class with `do_GET`/`do_POST` routing table
- `_check_auth()`, `_serve_file()`, `_json_response()`, `_error()`
- `_deferred_init()`, `main()`
- All routing is dispatch: `path -> route_module.handler_fn(params)`

### Layer 4: API Route Decomposition

`api/index.py` stays as the single Vercel entry point. Route handlers move to:

#### `api/routes/overview.py` (~200 lines)
- `overview()`, `health_history()`, `crm_clients()`
- `trigger_sync()`, `refresh_stats()`, `sync_progress()`
- `_refresh_warmup_days()`, `_refresh_campaigns()`

#### `api/routes/groups.py` (~400 lines)
- `swap_group()`, `assign_group()`, `unassign_group()`
- `assign_generic_to_client()`, `update_forwarding()`
- `_resolve_group_account_ids()`, `_update_cache_campaigns()`, `_get_campaign_name()`

#### `api/routes/domains.py` (~250 lines)
- `subscriptions()`, `domain_renewals()`, `domains_inventory()`
- `domains_sync_one_registrar()`, `domains_set_auto_renew()`

#### `api/routes/wizard.py` (~1400 lines)
- Domain purchase: `find_available_domains()`, `check_domains()`, `purchase_domains()`, `purchase_one_domain()`
- Group creation: `create_generic_group()`, `group_connect_domains()`, `group_setup_domain()`
- Finalization: `group_export_smartlead()`, `group_setup_tags()`, `group_finalize_account()`, `finalize_generic_group()`
- State: `group_save_state()`, `group_wizard_state()`

#### `api/routes/replacements.py` (~130 lines)
- `get_replacements()`, `create_replacement()`, `update_replacement()`, `delete_replacement()`

#### `api/index.py` (remains, ~350 lines)
- Flask app, `_check_auth()`, `_cors()`, `_get_cache()`
- Static file serving
- Route decorators importing from `api/routes/*`

### Layer 5: Setup.py Cleanup

`setup.py` loses its API client code (moved to `clients/`). Keeps:
- `load_env()`, `log()`, `save_config()`, `load_config()`
- `calculate_infra()`, `generate_mailbox_specs()`, `generate_domain_names()`
- `run_pipeline()` — the 12-step orchestration
- CLI entry points: `interactive()`, `dns_only()`, `just_math()`

Shrinks from 2503 to ~1500 lines.

## Import Rules

1. `clients/*` imports nothing from the project (only stdlib + requests)
2. `health.py` imports from `clients/` only
3. `cache.py` imports from `clients/` and `health.py`
4. `routes/*` imports from `clients/`, `health.py`, `cache.py`, `db`, `tag_utils`, etc.
5. Routes NEVER import from each other
6. `dashboard.py` imports from `routes/*` (dispatch only)
7. `api/index.py` imports from `api/routes/*` and `clients/*`
8. `setup.py` imports from `clients/*`

No circular dependencies possible with this DAG.

## Migration Strategy

1. Extract `clients/` first — all existing code keeps working via re-imports
2. Extract `health.py` and `cache.py`
3. Extract dashboard `routes/` one module at a time, updating `DashboardHandler` routing
4. Extract `api/routes/` one module at a time, updating Flask decorators
5. Clean up `setup.py` imports last
6. Each step: extract, update imports, verify server starts, commit

## Risks & Mitigations

| Risk | Mitigation |
|------|-----------|
| Vercel can't resolve `api/routes/` imports | `sys.path.insert` already adds project root; `api/routes/` is plain Python, not Vercel functions. Verified: Vercel bundles entire `api/` dir. |
| Cache mutation from multiple routes | `cache.py` owns all mutable state. Routes call `cache.patch_campaign_cache()` etc., never mutate directly. |
| SSE handlers need HTTP socket access | SSE functions take a `write_fn` callback: `def delete_client_infra_sse(params, write_fn)`. Handler passes `lambda chunk: self.wfile.write(chunk)`. |
| Rate limiter instances duplicated | Single instances in `clients/smartlead.py` and `clients/zapmail.py`. All consumers import the same object. |
| Scripts that `from setup import _RateLimiter` | Update to `from clients.smartlead import RateLimiter`. Backwards compat alias in setup.py during migration only, deleted at end. |
