# The ten rules

Ten statements that are either true of the sending fleet or not. Each one is
here because it was false at some point in September 2026 and cost money or
broke a client's sending while every dashboard showed green.

They are written to be **checked by a script, not by judgement**. Where a rule
says "verify", it means read it back from the source of truth — never trust an
API's own success reply, and never trust a cache.

**Source of truth, in order:**

| Question | Ask | Never ask |
|---|---|---|
| Who owns this inbox? | the Smartlead **tag** | `health_status.client` — it lags and omits idle inboxes |
| Does this mailbox exist? | Zapmail `/v2/domains` | Smartlead — it keeps dead accounts |
| Is this domain renewing? | the **registrar** (Spaceship/Porkbun) | Zapmail `autoRenew` — it reads `false` on all 897 |
| What are we billed for? | Zapmail subscriptions, `ACTIVE` only | the total across all subscriptions |
| What is this client's term? | CRM `initial_term_length` + `_unit` | a 3-month assumption |

---

## 1. Every active client has exactly 42 inboxes — 27 for landscaping, 57 for holiday lighting and snow

**Why.** A client at 44 is paying for two inboxes nobody planned; at 54 they are
short of the capacity they bought. Both happened: Northstar sat at 44 after two
strays were re-tagged in, Merry & Bright read 57 while three of their mailboxes
had already expired at Zapmail, so they were really at 54.

**Check.** Count Smartlead accounts per client (tags like "X Group A" roll up
into "X"). Compare to 27 for a landscaping client (name or CRM services mention
lawn / mowing / landscape / grounds / turf; Tim, 2026-12-07), 57 for a client on
the seasonal list (holiday lighting, snow — this wins over landscaping, so GM
and Kinsley stay on 57), else 42.

Not counted: the contact@ cold-call inbox (never on a campaign), and mailboxes
already cancelled at Zapmail that are waiting for their removal date (the
zapmail-watch registry). Those are still billed, so the Inboxes view shows them
as "+N cancelled, awaiting removal" next to the count.

**Exempt.** Free accounts (no retainer AND monthly updates off) — Landy Rose
Media is at 18 by design.

**Fix.** Over: cancel the excess at Zapmail (mailbox-level), re-tag to the
current Cleanup bucket. Under: allocate from the reserve, one whole domain at a
time, and set that domain's forwarding before it sends.

---

## 2. Every inbox carries exactly one client tag. Zero untagged

**Why.** An untagged inbox is invisible to every per-client rollup, so it is
billed forever and belongs to nobody. On 2026-09-18 there were 26 — eighteen of
them Landy Rose's entire allocation, which is why she simultaneously read as
"active client with no inboxes".

**Check.** For every Smartlead account, count tags that are not `Zapmail` and
not an `M/D/YY` warm-up date. Must be exactly 1.

**Fix.** Read the other mailboxes on the same domain — an untagged inbox almost
always belongs where its siblings do. Only use a pool tag when the domain has no
other owner.

**No Group A/B.** One tag per client, no rotation suffix.

---

## 3. Every domain belongs to exactly one client

**Why.** Forwarding is a property of the **domain**, allocation is a property of
the **mailbox**. A domain shared by two clients cannot forward correctly for
both. 53 domains were shared three ways, which is how one client's prospects
were redirected to another client's website.

**Check.** Group Smartlead accounts by domain; the set of client tags on each
domain must have size 1.

**Fix.** Move whole domains, never individual mailboxes, when reallocating.

---

## 4. Every domain forwards to its owning client's website

**Why.** A prospect who types the domain into a browser lands somewhere. On
2026-09-14, 38 live domains pointed at the wrong company — Clear Heating's
prospects landed on Quantum's site, a direct competitor in the same trade, and
Northstar had **zero** domains pointing at northstarhvacr.net.

**Check.** Join Zapmail `forwardTo` against the owning client's website. Pull
domains from BOTH `x-service-provider` values — a GOOGLE-headed call cannot see
MICROSOFT inventory and returns 200 either way.

**Fix.** `POST /api/v2/domains/forwarding`, then read it back.

**Trigger.** Any bulk re-tag or domain re-point must be followed by a forwarding
sweep. Moving mailboxes does not move forwarding, and nothing else reveals it.

---

## 5. Every client with live infrastructure has a CRM row with a launch date and a term

**Why.** No CRM row means no launch date, so no term, so no decision date and no
hard stop — the client is **absent** from the renewal countdown rather than
overdue in it. LightDMV ran 57 inboxes for two days in exactly this state, and
Wonderly did the same in August.

**Check.** Every Smartlead client tag maps to a CRM row with `launch_date` and
`initial_term_length`. And the reverse: every active CRM client has inboxes.

**Fix.** Create the row. `launch_date` is the day of the **first email sent**,
not the contract date — confirmed on the 2026-09-10 call.

**Never ship an assumed term.** If `end_basis` starts with "assumed", the
deadline is one nobody agreed to. Wonderly's real 2-month agreement had been
guessed as 3, putting their decision date a month late.

---

## 6. No domain carrying a live sender expires within 45 days

**Why.** The domain lapses, every mailbox on it dies, and the campaign silently
stops. 8 domains carrying 22 live senders were days from this for the sake of
$244 in renewals.

**Check.** Join registrar expiry + auto-renew against "this domain has a mailbox
on an ACTIVE campaign".

**Fix.** Turn auto-renew ON at the **registrar**. Zapmail's `autoRenew` field is
inert — it reads `false` on all 897 domains and setting it changes nothing.

---

## 7. No empty domain is auto-renewing

**Why.** A domain with zero mailboxes sends nothing and costs $11–31/yr. 186 of
them were renewing after their clients churned — $3,692/yr for nothing.

**Check.** Zapmail domains with zero mailboxes, intersected with registrar
auto-renew ON.

**Fix.** Auto-renew OFF at the registrar, then read it back.

⚠️ **Porkbun's envelope lies.** The response says `{"status":"SUCCESS"}` at the
top level while the per-domain result inside says
`{"status":"ERROR","message":"Domain is not opted in to API access"}`. Reading
the envelope caused 52 silent failures. Read the inner result.

---

## 8. Zapmail's billed mailbox quantity equals the mailboxes that actually exist

**Why.** Cancelling a mailbox stops it existing. **It does not stop the
billing.** Zapmail reduces the subscription quantity only when asked, every
time. 72 phantom slots were billing at $2,592/yr.

**Check.** Sum `totalMailboxQuantity` over subscriptions with
`subscriptionStatus == "ACTIVE"` — including CANCELLED ones overstates it by
hundreds — and compare to the live mailbox count, per provider.

**Fix.** Message Zapmail with the numbers and ask them to reduce the quantity.
The daily alert carries the ready-to-send text. Ask for confirmation: a previous
batch was told "we'll optimise" and the quantity never moved.

---

## 9. The reserve holds at most 84 inboxes; the replacement pool at most 42

**Why.** This is the rule whose absence caused everything else. Off-boarding a
client **recycled** its inboxes into the reserve instead of cancelling them, so
the bill never moved and the spend simply stopped being attributable to anyone.
The pool went 40 → 453 inboxes in five weeks while every client row stayed
correct.

**The numbers.** Reserve = `Generic Landscaping 1` + `Generic Landscaping 2`, 42
each, held for the next two clients we sign. Replacement = a separate
`Replacement Group`, for swapping burned inboxes. They are not the same pool and
are counted separately.

**Acquisition is excluded.** Our own prospecting is a deliberate spend with its
own budget, not idle stock. Counting its ~277 inboxes makes the ceiling
meaningless.

**Check.** Count each pool tag. Over the ceiling means cancel the excess or
raise the ceiling deliberately — never let it drift.

---

## 10. Every mailbox that has expired at Zapmail is gone from Smartlead

**Why.** A Smartlead account whose mailbox no longer exists can never
authenticate. It sits in the "needs attention" backlog forever, still counts
toward its client's total, and can still be recruited onto a campaign.

**Check.** Smartlead accounts whose address has no live Zapmail mailbox.

**Exclude** the externally-hosted domains — `headlinetheory{go,hq,hub,info,now,
one,online,plus,pro,world,yes}.com` were never in Zapmail, so their absence
means nothing.

**Fix.** Purge via `health_replace.purge_removed_accounts(..., force=True)`.
Delete only after the mailbox has actually expired at Zapmail, never on the
strength of a scheduled cancellation.

---

## Two traps that break any check above

**A truncated read looks exactly like a small table.** PostgREST caps an
unbounded `select` at **1000 rows** and returns it as an ordinary 200. A count
of exactly 1000 is the tell. Page every read, or ask for `Content-Range` first.
This bit twice in one day, including inside `inbox-sync`'s own prune, which
therefore measured its safety guard against a table smaller than the real one.

**A paused fleet makes every usage check answer "no".** On 2026-09-17 all 39
live campaigns were paused at one timestamp because the Smartlead account ran
out of credits. Any gate that asks "is this inbox on a live campaign?" then
fails open across the whole fleet and reports everything as safe to delete.

> **Assert `live_campaigns > 0` and `scan_failures == 0` before believing any
> answer derived from campaign membership.** An empty scan is not evidence of
> absence.

---

## Rule 12 — every inbox is sending or warming

An inbox is either on an ACTIVE campaign sending, or warming in a replacement
or generic pool. There is no third state. Idle and cold is a fault: it costs
$3/month, loses sender reputation while it sits, and is invisible — a cold
inbox does nothing, so nothing draws attention to it.

Retirement buckets (Cleanup, Retired, Burnt) are exempt. They are on their way
out and should not be warming; demanding it would fire 337 times and train
everyone to ignore the rule.

Deliberately exempt, and never warmed by any path (`check_invariants.is_warmup_exempt`):
Landy Rose (by tag), and every `contact@` mailbox — the cold-calling inboxes,
which carry their client's tag. Tim, 2026-10-31: warm-up off on all contact@
inboxes, now and in future. `cold_call_inbox.enforce_warmup_off` switches it
back off hourly if anything turns it on.

**Why it exists.** 42 service inboxes sat six weeks with warm-up never switched
on. Provisioning stalls at `forwarding` and `warmup` is the step AFTER it, so a
missing forwarding target silently meant no warm-up. The order's journal read
`step=forwarding` the whole time — the fact was recorded and never surfaced. A
fleet sweep then found 71 in that state, 33 of them on LIVE client tags, where
warm-up being off is a deliverability problem rather than idle stock.

Checked daily by `/api/warmup-alert`, which posts to #infra-renewals on the
transition into failure and again when it clears — not every run, because a
daily message that always says the same thing stops being read.

A SKIP is not a pass: if the fleet cannot be read the alert says so, because
"all good" on an unread fleet is exactly how those 42 stayed cold.

### Deliberate exemptions

`WARMUP_EXEMPT_TAG_HINTS` in `check_invariants.py` names inbox groups the rule
does not ask to warm. Each entry carries its reason in a comment; an exemption
without a stated reason becomes a place where real problems hide, so the rule
also prints the exempt count and the list in its detail line rather than
dropping them silently.

Currently exempt:

| Tag contains | Why |
|---|---|
| `landy rose` | Landy Rose Media — a free, untracked account held at 18 mailboxes. Tim, 2026-10-15, after a sweep warmed them: *"don't start warm-up for Landy Rose, please do not."* |

**The writer honours the same list as the check.** `scripts/warmup_sweep.py`
calls `check_invariants.is_warmup_exempt`, so a group the rule tolerates is a
group the sweep will not touch. An exemption respected by the check but ignored
by the writer is not an exemption, it is a race.

### Why enabling warm-up is not automatic

The daily job alerts; it does not switch warm-up on. A nightly unattended
blanket sweep is exactly what warmed Landy Rose, and automating it would repeat
that every night, silently. Turning warm-up on is a deliberate act:

```
python scripts/warmup_sweep.py                    # plan only, writes nothing
python scripts/warmup_sweep.py --apply            # enable, then re-read to verify
python scripts/warmup_sweep.py --apply --group "Acquisition P"
```

It verifies against a fresh read afterwards, because "the write returned 200"
is a different claim from "warm-up is on" — `save-management-details` returns
`200 {"ok":true,"data":[]}` and changes nothing when its GraphQL layer is down.

### What we could not answer, and the gap that caused it

All 304 acquisition inboxes carry a warm-up reputation of 97–100% and warm-up
records dating back to 2025-10-22, so warm-up had been configured and running
on them; on 32 it had since gone inactive. We cannot say when or by what:
`inbox_health_daily` records `warmup_reputation` but has never recorded
`warmup_enabled`, so a dormant mailbox kept reporting a healthy 100% and read
as fine, and there is no history to look back through. Nothing in this
repository disables warm-up on a live account — `setup.py` only sets
`warmup_enabled: False` at creation, before `sl_set_warmup` turns it on.

The fix for next time is the stored breakdown (`payload["warmup"]` from
`run_and_store`) plus the dashboard panel, which make the flag itself visible
daily instead of only its reputation.


## Rule 11 — a short read is not a small fleet

This is not a trap alongside the others. It is the single most common bug in
this codebase, it has appeared **six times**, and every occurrence pointed the
same way: towards deleting something we should have kept.

| What broke | What it claimed | The truth |
|---|---|---|
| `_live_account_facts` page walk | 214 acquisition inboxes | 307 |
| `inbox-sync` prune | table of 1000 rows | 1,122 |
| forwarding rule read `forwardTo` | 0 mis-forwarded domains | 38 |
| empty-domain rule read a missing key | 916 empty domains | 303 |
| `fetch_live_domains` page walk | 286 empty domains, $6,797/yr wasted | 0 |
| `health_offboard` domain walk | a domain is "not this client's" | it is |

The shape is always the same three lines:

```python
while True:
    page = fetch(...)
    if not page:      # <- a FAILED page is indistinguishable from the last page
        break
```

Rate limits make this routine rather than rare: Smartlead's limit is
account-wide and shared by every job in this repo, so any long walk competes
with the others and loses a page often.

### The rule

> **A read that can come back short must say so.** Distinguish "empty" from
> "could not read": return `None`, or raise, for the second. Never return a
> partial collection to a caller that will treat it as complete.

### What that means in practice

- **Retry the page, then fail the walk.** Not the loop — the whole walk. A
  partial roster is worse than no roster, because no roster is obviously
  unusable and a partial one is quietly wrong.
- **Sanity-check the size.** The fleet has been 1,700–1,900 Smartlead accounts
  all year; anything under 1,000 is a truncated walk, not a smaller fleet.
  `domain_expiry_alert.MIN_PLAUSIBLE_ACCOUNTS` is this check.
- **`None` and `{}` are different values.** `None` means "we did not look".
  Callers must render it as *unknown*, never as *fine* — see
  `acquisition_view.build`, where an unreadable registrar leaves every domain's
  expiry unknown rather than implying it is safe.
- **A check that cannot see its input SKIPs.** It never passes. `check_invariants`
  has three states for this reason.
- **Say which way the error points.** Every one of the six above was wrong in
  the direction of deletion. When a read fails, ask what the failure makes the
  system want to do, and make sure that is the cautious thing.

### Where the guards are

`acq_capacity._live_account_facts`, `domain_expiry_alert.fetch_live_domains`,
`health_offboard._zm_page`, `buy_provision.LiveIO.smartlead_accounts_for`,
`db.get_health_daily_bulk` (pages by rows returned, not rows requested).
`db._request` raises on a bad status, so loops built on it are safe by
construction.
