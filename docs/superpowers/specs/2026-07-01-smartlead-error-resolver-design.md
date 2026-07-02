# SmartLead Error Resolver — Design Spec

**Date:** 2026-07-01
**Status:** Approved (design); pending implementation plan
**Owner:** Aidan Hutchinson

## Purpose

An on-demand Claude Code skill (`/fix-smartlead`) that systematically resolves
every SmartLead "needs attention" email-account error in a fixed order. It
auto-fixes what it can safely repair and escalates anything ambiguous or
destructive to Aidan for a human decision. Goal: **run it and walk away** — the
fixable cases resolve autonomously; the irreversible/uncertain cases come back to
Aidan as a clean approval batch.

This design is the codification of the manual run performed on 2026-07-01, which
cleared 236 flagged accounts (60 Rock Pave/Jim Robinson deletes, 33 orphan
deletes, 24 empty-shell deletes, 122 reconnects, 124 warmup re-saves in flight).

## Scope

**In scope — connection/warmup failures only** (the "needs attention" set):
- SMTP/IMAP connection failures (`is_smtp_success` / `is_imap_success` = false)
- `Failed to refresh Google token: invalid_grant` (stale OAuth grant)
- `Mail service not enabled` (Google-side warmup block)
- Warmup `blocked_reason` set
- `mailbox_does_not_exist` / hard bounces

**Out of scope:** soft health issues (low warmup reputation, spam/bounce-rate
drift, deliverability tuning). Any error outside the taxonomy below is **escalated**,
never guessed at.

## Run model

Two entry points share one engine:

**A. On-demand skill** (`/fix-smartlead`) — invoked by Aidan in a Claude Code
session; presents escalations in-session via an approval prompt. Built first.

**B. Autonomous cron via Marsha** (the target end-state, decided 2026-07-02) —
Marsha is the watchdog/voice, the resolver is its "hands":
- Marsha's scan detects flagged inboxes → resolver classifies idle vs live
  (via the fail-safe endpoints).
- **Auto-fix lane (no approval):** idle/unused inboxes only — stale-warmup swaps
  and OAuth reconnects where the Zapmail source is healthy. Zero live-client risk.
- **Approval lane (async 👍/❌ in #marsha):** every LIVE-campaign swap (briefly
  removes an inbox from an active campaign), all deletions (source-gone / suspended
  / abuse domains), and any unknown error type. Approved items execute on the next
  run — mirrors the reaction-approval pipeline already proven in the CRM Support and
  Money Ops agents.
- **Report:** each run posts a crisp outcome to #marsha ("fixed N, reconnected M,
  K awaiting approval, C campaigns need reallocation") — replacing Marsha's current
  low-signal reporting. This is effectively a **Marsha reboot around action +
  reporting**, not a bolt-on; Marsha stays paused until rebuilt.

**Blocking gaps for full autonomy (no working API yet — capture from the UIs):**
lead **reallocation** and **Zapmail mailbox-deprovision**. Until captured, the
report nudges Aidan to do these manually rather than closing the loop.

## Autonomy boundary

- **Deletes are NEVER automatic.** Every deletion — even a provably-dead orphan —
  is queued for Aidan's in-session approval.
- **Reconnect and warmup repair ARE automatic** (non-destructive).
- The skill operates **only on existing SmartLead rows**. It never creates a new
  account. If a duplicate row is ever detected, that is an anomaly and is escalated.

## Decision tree (classification)

For each flagged account, cross-reference the SmartLead error with Zapmail state:

| # | Condition | Root cause | Action | Autonomy |
|---|-----------|-----------|--------|----------|
| 1 | Domain **not in Zapmail**, OR in Zapmail with **0 mailboxes** | Source deleted/expired | Queue for deletion | **Escalate** (never auto-delete) |
| 2 | `invalid_grant` / SMTP fail, but domain + mailbox **ACTIVE in Zapmail** | Stale OAuth grant | Re-export existing mailbox from Zapmail → verify SMTP recovers | **Auto-fix** |
| 3 | `Mail service not enabled`, mailbox **ACTIVE & healthy** in Zapmail | **Stale warmup record** (created at setup, permanently stuck `is_warmup_blocked:true`; old word-word key) — NOT a Google-side block | Delete SmartLead row → re-export from Zapmail (fresh account, no warmup record) → enable warmup fresh (new unblocked record) → restore tags; **campaign-preserving** if live | **Auto-fix** (destructive; campaign-safe path for live) |

**Root cause of `Mail service not enabled` (established 2026-07-01):** The block lives on the warmup record, not the Google mailbox. Verified: (a) affected accounts send client campaigns fine — it's warmup-only; (b) toggling warmup off/on reuses the same stuck record (block persists); (c) no REST `delete-warmup` or GraphQL warmup mutation exists; (d) a *fresh* account via delete+re-export, then `sl_set_warmup`, gets a new record with `is_warmup_blocked:false`. So the only fix is to recreate the account+warmup record. Plain re-export alone does NOT fix it (it reconnects the same row + keeps the stale warmup).
| 4 | Any error **not in this taxonomy** | Unknown | Do not guess | **Escalate** |

## Per-inbox repair ladder (exhaust, then escalate)

The engine is a per-account state machine, not global stages. For each flagged
inbox, walk the ladder in order, re-verifying after each rung. Stop as soon as the
inbox is healthy. Escalate only when all applicable rungs are exhausted.

1. **Snapshot tags** (keyed by `from_email`, for the post-condition assert).
2. **Rung 1 — Reconnect:** re-export the *existing* mailbox from Zapmail
   (`zm_export_mailboxes(apps=["SMARTLEAD"], contains=domain)` or by mailbox id).
   Reconnects OAuth on the same row. Verify `is_smtp_success` recovers. Assert tags.
3. **Rung 2 — Warmup re-save:** if still blocked, `sl_set_warmup(id)` to force a
   warmup re-check. Wait a warmup cycle; verify `blocked_reason` clears.
4. **Rung 3 — Source-gone branch:** if Zapmail shows source gone/empty, no repair is
   possible → straight to escalation (delete-approval).
5. **Escalate:** any inbox still unhealthy after its applicable rungs goes to Aidan
   with its full attempt history (what was tried, current error, Zapmail state,
   recommended next step — e.g. Zapmail ticket).

## Tag-preservation subsystem

**Invariant:** after any re-export, every reconnected inbox carries **exactly** the
tag set it had before the issue — captured, restored, and asserted.

1. **Snapshot before** — capture the exact tag set per account via GraphQL tag
   mappings (`sync.fetch_tag_mappings` → `email_account_id → [{tag_id, name}]`),
   keyed by `from_email`.
2. **Re-export.**
3. **Re-fetch & diff after** — pull tags again for the same emails; compare to snapshot.
4. **Restore if drifted** — re-apply the exact prior **tag IDs** via
   `sl_tag_account(id, tag_ids, client_id)`. Restoring by existing tag ID never
   creates a new tag, never duplicates, never changes colors — automatically honoring
   the fuzzy-match / no-duplicate / unique-color / max-2-groups rules (nothing new is
   ever created; only what already existed is re-attached).
5. **Post-condition assert** — verify each account's tag set == its snapshot. If any
   account still can't be made to match, **escalate it** rather than leave it wrong.

## Safety gates

- **FAIL-SAFE ENDPOINTS (critical).** The `/email-accounts/` list fields
  `campaign_count`, `is_connected_to_campaign`, and `warmup_details.total_sent_count`
  are UNRELIABLE — on 2026-07-01, **72/72** accounts reading `campaign_count==0` were
  actually in ACTIVE campaigns. NEVER gate a destructive action on those fields.
  Authoritative sources: `sync.fetch_campaign_accounts()` (enumerates `/campaigns` +
  `/campaigns/{id}/email-accounts`) for membership, and `sync.fetch_health_metrics()`
  (name-wise-health-metrics) for real send activity. Classify idle-vs-live from these
  before deleting/re-exporting anything.
- **Warmup must ALWAYS be on**, even for accounts actively sending campaigns. A warmup
  block is never acceptable to leave. So the `Mail service not enabled` fix
  (delete+re-export+enable-warmup) runs even on live accounts — via the
  campaign-preserving path.
- **Campaign-preserving re-export (live accounts):** snapshot authoritative membership
  + tags → delete → re-export → enable warmup → restore tags → re-add to original
  campaign(s) → reallocate inboxes (so lead threads transfer). Small batches so each
  inbox is out of its campaign only briefly. Idle accounts skip re-add/reallocate.
- **Rate limits:** SmartLead enforces a 600 req/min account-wide cap; 429 is normal.
  All API loops cool down and retry, never abort. Pace bulk operations.
- **Tags:** never touched except by the preservation subsystem above.
- **No duplicates:** operate only on existing rows; escalate any duplicate anomaly.

## Architecture (Approach B — thin skill + tested engine)

- **`resolver.py`** — the engine. Reuses `clients/smartlead.py`, `clients/zapmail.py`,
  `sync.py`. Components:
  - `diagnose(accounts, zapmail_domains, tag_map) -> list[Finding]` — pure
    classification into buckets with a recommended action. Unit-testable.
  - Repair-ladder executor — runs the per-inbox ladder with verification + 429 handling.
  - Tag-preservation helpers — snapshot / diff / restore / assert.
  - Structured escalation report (deletes, persistent-MNE, unknowns, tag-assert
    failures, duplicate anomalies).
  - Kept under ~500 lines; split into a `resolver/` package if it grows.
- **`.claude/skills/fix-smartlead/SKILL.md`** — thin orchestrator: load env, fetch
  state, run `diagnose`, print summary, run the ladder with live progress, present the
  escalation batch via approval prompt, execute approved deletes, print final report.
- **`--dry-run`** flag — full diagnosis + planned actions, zero mutations.

## Escalation report (in-session)

A single batch presented after auto-fixes complete, grouped by reason:
- **Delete approvals** — dead orphans / empty-shells (email, domain, why source is gone).
- **Persistent warmup blocks** — tried reconnect + warmup re-save, still blocked;
  Zapmail shows mailbox ACTIVE → needs Aidan / Zapmail ticket.
- **Unknown errors** — error type not in taxonomy.
- **Tag-assert failures / duplicate anomalies** — could not guarantee correct tags.

## Testing

- Unit tests on `diagnose()` using 2026-07-01 real cases as fixtures: orphan
  (domain gone), empty-shell (domain ACTIVE, 0 mailboxes), invalid_grant-live,
  MNE-healthy, unknown-error.
- Tag snapshot/restore/assert logic tested against mock tag maps (drift → restore,
  unrestorable → escalate).
- Dry-run integration check against live SmartLead/Zapmail (read-only) before first
  real run.

## Open questions / future

- Whether Rung 2 (warmup re-save) actually clears `Mail service not enabled` is being
  validated by the 2026-07-01 background run. If it does not clear on the next warmup
  cycle, Rung 2 collapses into "escalate to Zapmail" and the ladder skips straight
  from Rung 1 to escalation for MNE.
- Future cron entry point reusing the same engine (not built now).
