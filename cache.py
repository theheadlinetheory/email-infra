"""Background sync and Supabase cache management for the THT dashboard.

Runs a daemon thread that calls SmartLead + Spaceship APIs every _SYNC_INTERVAL
seconds and writes the results to Supabase via db.cache_set().

Callbacks are wired up once at startup by calling configure_sync().
"""

import threading
import time
from datetime import datetime

import db as store

# --- Sync state ---

_SYNC_INTERVAL = 120  # seconds between sync cycles
_sync_running = False

# --- Callbacks (set by configure_sync at startup) ---

_compute_overview_cb = None
_compute_acquisition_cb = None
_compute_client_accounts_cb = None
_spaceship_sync_cb = None
_check_drift_cb = None


def configure_sync(
    compute_overview_fn,
    compute_acquisition_fn,
    compute_client_accounts_fn,
    spaceship_sync_fn,
    check_drift_fn,
):
    """Register the callbacks needed by the sync loop. Call once at startup."""
    global _compute_overview_cb, _compute_acquisition_cb, _compute_client_accounts_cb
    global _spaceship_sync_cb, _check_drift_cb
    _compute_overview_cb = compute_overview_fn
    _compute_acquisition_cb = compute_acquisition_fn
    _compute_client_accounts_cb = compute_client_accounts_fn
    _spaceship_sync_cb = spaceship_sync_fn
    _check_drift_cb = check_drift_fn


# --- Supabase cache helpers ---

def get_cached_overview():
    """Return the cached overview dict from Supabase, or None if not set."""
    data, _ = store.cache_get("overview_v2")
    return data


def set_cached_overview(data):
    """Write the overview dict to Supabase cache."""
    store.cache_set("overview_v2", data)


# --- Core sync ---

def _sync_smartlead_data():
    """Fetch all SmartLead data and write to Supabase cache."""
    global _sync_running
    if _sync_running:
        return
    _sync_running = True
    try:
        print(f"[sync] Starting SmartLead → Supabase sync at {datetime.now().strftime('%H:%M:%S')}")
        overview = _compute_overview_cb()
        clients = overview.get("clients", [])
        new_count = len(clients)

        # Merge acquisition groups into overview
        try:
            acq_data = _compute_acquisition_cb()
            if acq_data.get("total_groups", 0) > 0:
                overview["acquisition_groups"] = acq_data.get("groups", [])
                store.cache_set("acquisition", acq_data)
                print(f"[sync] Cached {acq_data['total_groups']} acquisition groups")
        except Exception as e:
            print(f"[sync] Error computing acquisition: {e}")
        if "acquisition_groups" not in overview:
            overview["acquisition_groups"] = []
        if "generic_groups" not in overview:
            overview["generic_groups"] = []

        existing, _ = store.cache_get("overview_v2")
        existing_count = len((existing or {}).get("clients", [])) if existing else 0

        should_cache = (new_count >= 8 and new_count >= existing_count) or (existing_count == 0 and new_count > 0)
        if should_cache:
            store.cache_set("overview_v2", overview)
            print(f"[sync] Cached overview — {new_count} clients (was {existing_count})")
        else:
            print(f"[sync] SKIPPING cache write — only {new_count} clients vs {existing_count} in cache (need >= 8, likely partial sync)")

        # Pre-cache client accounts for each client
        for cl in overview.get("clients", []):
            cl_id = cl.get("id")
            if not cl_id:
                continue
            try:
                cl_data = _compute_client_accounts_cb(cl_id)
                store.cache_set(f"client_accounts_{cl_id}", cl_data)
            except Exception as e:
                print(f"[sync] Error caching client {cl.get('name')}: {e}")

        print(f"[sync] Sync complete at {datetime.now().strftime('%H:%M:%S')} — "
              f"{len(overview.get('clients', []))} clients cached")

        # Drift detection: compare Supabase inbox_groups against live SmartLead state
        try:
            _check_drift_cb(overview)
        except Exception as e:
            print(f"[sync] Drift check error: {e}")
    except Exception as e:
        print(f"[sync] Sync error: {e}")
    finally:
        _sync_running = False


def _sync_loop():
    """Background loop that syncs SmartLead data every _SYNC_INTERVAL seconds."""
    while True:
        try:
            _sync_smartlead_data()
        except Exception as e:
            print(f"[sync] Loop error: {e}")
        # Also sync Spaceship → Sheet on each cycle
        try:
            _spaceship_sync_cb()
        except Exception as e:
            print(f"[sync] Spaceship sync error: {e}")
        time.sleep(_SYNC_INTERVAL)


def start_sync_thread():
    """Start the background sync as a daemon thread."""
    t = threading.Thread(target=_sync_loop, daemon=True, name="smartlead-sync")
    t.start()
    return t


def invalidate_cache():
    """Force an immediate re-sync (call after mutations like delete/add)."""
    threading.Thread(target=_sync_smartlead_data, daemon=True, name="cache-invalidate").start()


# --- Optimistic campaign cache patching ---

def patch_campaign_cache_assign(campaign_id, campaign_name, group_accounts,
                                 campaign_counts, campaign_details):
    """Optimistically add accounts to campaign cache after successful assign.

    Mutates the campaign_counts and campaign_details dicts in place to avoid
    a slow full re-fetch after an assign operation.
    """
    camp_info = {"id": campaign_id, "name": campaign_name, "status": "ACTIVE"}
    for a in group_accounts:
        email = a.get("from_email", "")
        if not email:
            continue
        campaign_counts[email] = campaign_counts.get(email, 0) + 1
        campaign_details.setdefault(email, []).append(camp_info)


def patch_campaign_cache_unassign(campaign_id, group_accounts,
                                   campaign_counts, campaign_details):
    """Optimistically remove accounts from campaign cache after successful unassign.

    Mutates the campaign_counts and campaign_details dicts in place to avoid
    a slow full re-fetch after an unassign operation.
    """
    for a in group_accounts:
        email = a.get("from_email", "")
        if not email:
            continue
        if email in campaign_counts:
            campaign_counts[email] = max(0, campaign_counts[email] - 1)
        if email in campaign_details:
            campaign_details[email] = [
                c for c in campaign_details[email] if c["id"] != campaign_id
            ]
