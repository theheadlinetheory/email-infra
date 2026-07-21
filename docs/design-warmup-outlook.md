# Design: Editable Warmup Settings + Outlook Acquisition Setup (Infra Dashboard)

**Goal:** Let Tim, from the dashboard UI, (1) edit warmup settings per provider, and
(2) create acquisition inbox groups on **Outlook (Microsoft)** as easily as Google.

Confirmed feasibility: Zapmail = one workspace, `x-service-provider: MICROSOFT` works
(64 Microsoft domains already connected, 0 inboxes). `sl_set_warmup` already posts the
full field set to SmartLead `save-warmup` — values are just hardcoded. Acquisition
provisioning exists (`api_pipeline_new_acquisition`, Aidan/Lars personas) but has no UI.

---

## Part 1 — Editable warmup settings (per provider)

**Storage:** `state` table, key `warmup_settings` → JSON `{ google: {...}, microsoft: {...} }`.
Seed:
- **google** (current): `maxEmailPerDay:15, isRampupEnabled:true, rampupValue:5, warmupMinCount:10, warmupMaxCount:15, replyRate:40, dailyReplyLimit:15, autoAdjustWarmup:false, sendWarmupsOnlyOnWeekdays:false`
- **microsoft** (from Aidan's screenshot): `maxEmailPerDay:20, isRampupEnabled:true, rampupValue:5, warmupMinCount:3, warmupMaxCount:20, replyRate:35, dailyReplyLimit:10, autoAdjustWarmup:false, sendWarmupsOnlyOnWeekdays:true`

**Backend:** `sl_set_warmup(account_id, provider="google")` loads the profile from the DB
(fallback to constants) and builds the save-warmup body + public-warmup body from it.

**API:** `GET /api/warmup-settings` → both profiles; `POST /api/warmup-settings` `{provider, settings}` → save.

**UI:** Maintenance tab → **Warmup Settings** card, two sub-cards (Google, Outlook), each
with editable fields (number inputs + yes/no toggles) + Save → POST + toast.

## Part 2 — Outlook acquisition setup

**Zapmail client:** `zm_headers(workspace_key=None, provider="GOOGLE")` sets the header from
the param; thread `provider` through `zm_get/post/put` + connect/mailbox helpers. Replace
the 4 hardcoded `x-service-provider:"GOOGLE"` spots (clients/zapmail.py, api/routes/domains.py,
api/routes/groups.py ×2) to accept the provider.

**Acquisition pipeline:** `api_pipeline_new_acquisition(body)` gains `provider` (GOOGLE|MICROSOFT),
threaded into the pipeline + setup steps. Infra math uses provider per-inbox rate
(Google 15, Outlook 20 = `maxEmailPerDay` from the warmup profile).

**Outlook domain flow:** pull available aging-pool domains → set CloudNS NS → **connect to
Zapmail as MICROSOFT** → create 3 Outlook inboxes/domain (Aidan/Lars persona) → photos →
export to SmartLead → apply **microsoft** warmup profile.

**UI:** Maintenance tab → **New Acquisition Group** form: name, persona (Aidan/Lars), daily
volume, provider toggle (Google/Outlook) → Create → POST to the acquisition endpoint.

## Test
Small Outlook group (~2 domains) end-to-end from the UI; verify Microsoft inboxes appear in
Zapmail and the Outlook warmup profile is applied in SmartLead.

## Deploy
Local test: `python3 dashboard.py 8888`. Deploy: sync `public/index.html` →
`web/public/index.html`, then `cd web && npx vercel --prod`.
