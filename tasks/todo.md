# SEO and AI-search (GEO) audit and fixes — 2027-01-01

Method: crawled all 136 live sitemap URLs, read them as the AI crawlers do (no
JavaScript), and compared every stated fact with the production rows.

Wrong facts being published
- [x] `llms-full.txt` priced 23 products "AED 0.00" (`base_price`, not sizes)
- [x] Delivery fees: "free anywhere in Sharjah" and four other figures were the old
      map's. Now read from `GET /delivery/coverage`; no surface types a fee
- [x] Opening hours: late opening published on Sunday, it is Friday. Now the
      branch's own schedule
- [x] Two WhatsApp numbers across the site. Now one, the console contact page's
- [x] Arabic contact page said Dubai; structured data had no street and a pin 260 m off
- [x] `ai-plugin.json` pointed at an API document that does not exist

Invisible or broken to crawlers
- [x] Category pages sent their products after `</main>` in a hidden block
- [x] A category 404'd whenever its last item sold out (Eggless is one product)
- [x] Login, signup and password pages were indexable, three under the home title
- [x] `og:url` on no page, `og:locale` and `og:type` missing or wrong on many
- [x] Home `<h1>` was whichever hero slide was showing
- [x] Titles: "All", "Brownies"; English brand on Arabic pages; 86-character posts
- [x] Arabic pages: English breadcrumbs, labels, alt text and product descriptions
- [x] Links that left the reader's language; no post linked to a product
- [x] Blog printed `**bold**` with its asterisks

- [x] Content migration `341`: tried on a copy of production's copy, every write
      applied, rollback exact
- [x] Verified: re-crawled the new build (138 URLs), all checks pass

Names and claims that needed care
- [x] "Lemon Rasberry Cake Slice" is spelt right on the website only
      (`translations.en.name`). Marketplace orders match on `products.name`, so that
      stays until the portals are renamed
- [x] Two Arabic names corrected, old ones kept as approved aliases. The real matcher
      resolved all 40 old and new names across the five marketplaces
- [x] "Handwritten notes, no charge" now points at the AED 5 card customers buy

- [x] One number everywhere: +971 50 486 5186, the Sharjah branch's, confirmed by the
      owner on 2 January 2027 (migration `342`)
- [x] One email everywhere on the site: fatema_f@hotmail.co.uk (migration `343`)

# Website loyalty programme — 2026-12-31

Every 4th website order takes AED 20 off the items. Counted by phone number,
no expiry, counting from 31 Dec 2026, never beside a promo code. Terms are one
row (`loyalty_settings`), edited under Promotions in the console.

- [x] `loyalty_service`: standing is counted off `orders`, never stored. Each
      order that counts adds 1, each reward spends what it cost
      (`loyalty_orders_required`), so cancelling reverses itself and a reward
      skipped for a promo code waits
- [x] Counts: accepted website orders not cancelled or undelivered. Delivered then
      refunded still counts, read off `delivered_at` (a full refund moves a
      delivered order to `cancelled`)
- [x] Reward sits inside `discount_amount`; CHECK forbids it beside a promo code
- [x] Same `quote()` for basket, preview and order; per-phone advisory lock at
      creation; order refused (`loyalty_changed`) if the reward shown has gone
- [x] Free delivery is judged without the reward, or AED 20 off could bring back
      a AED 20 delivery fee
- [x] Storefront: scrolling strip, cart, checkout, confirmation, `/loyalty` terms,
      footer; four happy emails; English and Arabic
- [x] SEO/GEO: JSON-LD offer, meta, sitemap, FAQ, `llms*.txt`, `ai-plugin.json`
- [x] Console: settings, orders list (with filter) and detail, customers list and
      history, CSV export
- [x] `ConflictError` accepts `code=`. It did not, so the branch-busy and
      item-unavailable refusals in `create_order` were 500s
- [x] Verified: real-Postgres tests, and five orders placed through the browser

By decision: an unpaid card order does not hold the reward (a customer who
abandons the payment page keeps it). Two paid at once are both honoured and the
second is earned back before the next.

# Lalamove bike as the last resort for bike zones — 2026-12-29

Lalamove rents bikes in Dubai and Sharjah now (`MOTORCYCLE`, 40 cm cube, 20 kg,
AED 14 + ~0.65/km). Owner's rule: **Lalamove is never the first choice, in any
zone, even where its bike is cheaper** than a Slider car.

- [x] noon Send and Slider bike zones fall back to a Lalamove bike, not a car
- [x] Slider car zones, unzoned and hand-moved orders keep the car
- [x] No bike to quote, or a bike booking that ended undelivered: a car
- [x] `price_breakdown.vehicle` records which one went
- [x] Tests: routing, the request on the wire, never a second booking

Not done, by decision: pricing Lalamove against Slider cars; the pooling tier.

# MM-20261229-001: noon Send 403 went to Lalamove, Slider never asked — 2026-12-29

- [x] RCA: Slider zone, noon Send won the checkout comparison, one non-JSON 403,
      dispatcher fell back off the row instead of the map
- [x] `_zone_couriers`: in a noon Send / Slider-bike zone each is the other's first
      stand-in, ahead of Lalamove, both directions, no loop; hand-moved orders excluded
- [x] One retry (after 2s, same idempotency key) of a booking blocked by a non-JSON 403
- [x] Keep noon's response (server, type, text) in `fallback_reason` and the log
- [x] `order_deliveries.quote_comparison` (migration 339): both checkout quotes
- [x] Fallback log and Sentry tag name the map's courier as well as the row's
- [x] Tests: routing, comparison, provider, zone query on Postgres

Not known: why noon's edge returned 403. The next one will be on the row.

# Melting Moments MCP (admin + POS) — 2026-12-12

Ask: an MCP server with every ability the admin console has, plus the POS API;
easy and secure to connect; it acts *as a user* (like the console or the
register); CLAUDE.md rules keep it in sync with the admin/POS APIs.

## Design
- **Remote MCP inside the API process** at `https://api.<domain>/mcp`
  (Streamable HTTP, stateless JSON responses). No new container, no nginx
  change, no new env var.
- **OAuth 2.1 so connecting is "paste the URL, click Allow"**: protected-resource
  + authorization-server metadata, open dynamic client registration, PKCE S256
  only, public clients, refresh rotation with replay detection. The
  authorization page is the **admin console** (`/mcp/authorize`), so sign-in is
  whatever the console already does (password or passkey) — no second login.
- **It is the user**: an MCP grant belongs to one staff account. Every tool call
  is an in-process HTTP request to the real admin/POS route, carrying a
  freshly minted 5-minute access token for that user. Same validation, same
  `require(...)` permission checks, same audit rows. Nothing is reimplemented.
- **Opaque, revocable tokens** stored hashed (`mcp_grants`). Cut off at once by:
  revoking in Security → Connected apps, deactivating the user, a password
  change, or removing the new `mcp.connect` permission from their role.
- **Scopes `read` / `write`**: the user can connect read-only; `api_mutate` is
  refused without `write`.
- **Tools (progressive disclosure, scales to ~700 routes)**: `whoami`,
  `search_operations`, `describe_operation`, `api_get` (readOnlyHint),
  `api_mutate` (destructiveHint). Surfaces: `admin` (main app) and `pos`
  (register app, built in-process from a shared factory).
- **The surface is derived from the route tables**, not a hand list: staff-gated
  routes + public reads are exposed; device-bound, credential (`/auth/*`) and
  MCP's own routes are excluded by rule; anything else needs an explicit,
  reasoned entry. A test fails when the admin console calls a route the MCP
  does not expose (CLAUDE.md rule 12).

## Backend
- [x] `app/pos_app.py` factory; `pos_main` uses it
- [x] models `mcp_clients`, `mcp_authorization_codes`, `mcp_grants` + migration 336
- [x] `mcp.connect` permission
- [x] `app/services/mcp/`: oauth_service, catalogue, dispatch, protocol
- [x] routers: `/mcp`, `/oauth/{register,token,revoke}`, `/.well-known/*`,
      `/api/v1/mcp/{authorize,connections}`
- [x] tests: OAuth flow on real Postgres, protocol, catalogue policy, admin sync
## Admin
- [x] `/mcp/authorize` consent page; Security → Connected apps (list/revoke)
- [x] regenerate `@mm/types`
## Docs
- [x] CLAUDE.md rule 12; `docs/mcp.md` (how to connect); no corrections, so no lessons

## Review
- Catalogue today: ~535 admin + ~243 POS operations exposed. Refused only by
  rule: `/auth/*` and `/mcp/*` (credentials/consent), device-paired and
  push-token routes, and 34 pinned customer/webhook/public writes.
- `test_mcp_catalogue` proved itself during the build: when the console gained
  the consent screen's calls, it failed until `/mcp/*` was classed as
  credentials. A mutation (hiding `GET /branches`) also fails it, method-aware.
- Verified: full API suite 5765 passed / 6 skipped on real Postgres; migration
  336 up/down/up; ruff + format; OpenAPI + `@mm/types` fresh; admin tsc, lint
  (no new warnings), 277 vitest, `next build`; a live uvicorn smoke of
  discovery, registration and the 401 challenge.
- Nothing to deploy beyond the normal pipeline: no env var, no nginx change
  (`location /` already proxies `/mcp`, `/oauth`, `/.well-known`).
- To turn on: grant `mcp.connect` to the roles that should connect (none by
  default), then add the connector in Claude.
- Known limit: files over ~7 MB can't go through MCP (nginx 10 MB body cap
  after base64).

## Deep audit before main (three independent reviewers + fixes)
Fixed:
- [x] Path smuggling: encoded `/`, dot segments and `#` let `resolve()` approve
  one route while another ran (proved reaching `POST /devices/pair`).
  `dispatch.canonical_path`, fuzzed on ~15k paths.
- [x] Console `PUT /staff` password change / `is_active=false` left sessions and
  MCP connections alive (pre-existing for sessions). Now ends both; role edits
  end connections that lost `mcp.connect`.
- [x] Revocation was a pause: restoring the permission revived old connections.
  Ended now means `revoked_at`.
- [x] Refresh reuse detection only saw one rotation back → `mcp_spent_refresh_tokens`;
  a 30 s grace window so two parallel refreshes don't revoke (RFC 9700 §4.14.2).
- [x] Code exchange after a password change; code replay revoking forever;
  optional audience binding; missing `iss` (RFC 9207); `public_origin` scheme.
- [x] Credential minting through exposed routes (staff password/PIN, pairing
  codes): `act` claim + `ensure_person`, pairing codes masked, audit `via`, and
  a catalogue test that fails on a new credential-accepting route without it
  (mutation-tested).
- [x] Consent: write never pre-ticked and only offered/granted when requested;
  "approve only if you just clicked Connect"; loopback redirects get their own
  warning (`redirect_kind`, was counted as Claude); preview sends the exact
  query decide sends.
- [x] Registration growth: GC of unused clients, hourly cap, ≤5 redirect URIs.
- [x] Transport: protocol-version check, batch rules, 240/min per connection,
  60 s timeout, JSON-safe truncation at ~40k chars, Idempotency-Key passthrough,
  non-ASCII client names, POS surface needs `pos.register.access`,
  catalogue built off the event loop; `sentry-debug` and `counter/promote` excluded.
- [x] Search ranking, `describe_operation` (schema expansion, cycles), JSON-RPC
  conformance.

Accepted / open (route-level, not MCP's to fix — rule 12):
- [x] `open_till` (fixed 2026-12-12): the caller must be assigned to the branch
  and the device must be one of its paired registers, both checked before the
  handover. Prod check first: all 93 tills of the last 30 days met both rules,
  and no active register user lacks a branch, so nobody is locked out.
  `tests/integration/test_till_open_scope.py`, mutation-tested.
- [x] `open_order` (fixed 2026-12-13): caller assigned to the branch; till,
  terminal and table must be the branch's. All 763 counter sales of the last 30
  days already met every rule (they arrive through counter sync, which was
  already device-scoped). `tests/integration/test_pos_order_open_scope.py`,
  mutation-tested.
- [x] Remaining register routes that trusted a branch (2026-12-13), via
  `access_service.branch_filter` (named branch must be the caller's; none =
  estate for admins/super-admins, own branches for everyone else):
  product + modifier availability (not waived for `catalogue.manage`, which
  the cashier role holds), `/pos/counter/promote` (branch, till, device),
  employee-code check, order list, dispatch board, open checks, terminals and
  stock dashboards, sales forecast. `tests/integration/test_pos_branch_scope.py`
  fails on the old code. Left estate-wide by design: console configuration
  routes (branches, devices, printers, kitchen flows, promotions, staff,
  settings, menu groups); menu/promotion reads; `/tills` (already per-user);
  `/pos/counter/sales` (device-authenticated).
- Open: routes that take an order/till id (not a branch id) — e.g. `GET
  /pos/orders/{id}` and the check mutations — do not check the order's branch
  against the caller.
- Some GETs write (stamps, lazy creation); a read-only connection can trigger them.
- OAuth endpoint rate limits are per address, and every Claude user shares the
  connector egress.
- No admin screen to revoke another user's connections (deactivate or remove
  the permission does it).
- Roles POST/PUT are exposed, bounded by `assert_no_escalation`.
- First catalogue build costs ~64 MB per process.

# Employee discount codes (POS only) — 2026-12-10

Ask: every staff member who signs in to the POS gets their own code (first
name + 3 digits). At the register it is an opt-in chip in the coupon tray (like
"Counter 15% Off" at Barsha); tapping it asks for the code, which can then be
edited or removed. 20% off the whole check (all POS categories), capped at 30
AED, 10 uses per code per calendar month. Input lowercased + trimmed. Create
for everyone and share the list.

Decisions (asked): the server checks every code (codes never reach an iPad;
offline = can't apply); at an auto-15% branch the employee coupon replaces it;
"everyone" = staff `users` with a POS PIN, not the HR `employees` table.

## Design
- ONE promotion row "Employee 20%" carries the discount (reward, cap, monthly
  limit, branches); codes only identify the person. New promotion columns:
  `max_discount_amount`, `requires_employee_code`, `employee_code_monthly_limit`.
- `users.employee_code` (unique, CHECK `^[a-z]+[0-9]{3}$`), generated when a
  staff member gets a PIN.
- `orders.employee_code_user_id` — whose code the check used (usage counting,
  reporting). `order_discounts.maximum_amount` — the cap, so a re-price from
  the rows caps exactly as the engine did.
- Wire mode `employee` (bundle + /pos/promotions/available): old register
  builds ignore an unknown mode, so they can never apply it without a code,
  and the server can ship before the app. Gated by mode, not ENGINE_VERSION.
- Cap = `pos_pricing.DiscountInput.maximum_amount`. Whole-check percentage only;
  API refuses a cap without `requires_employee_code` or with categories.
- Code checked by `POST /pos/promotions/employee-code`, again on `PUT /coupon`
  (server mode) and at ingest (local mode; unknown code → flagged mismatch).

## API (mm-ecommerce)
- [x] migration 335: columns + CHECKs, promotion row, codes for 8 PIN staff
- [x] promotion_rules / counter_pricing: cap + `employee` mode; 11 new vectors
- [x] auto_promotion_service: employee eligibility (code on order, monthly use)
- [x] employee_code_service: normalise, generate, check, monthly usage
- [x] endpoints: check; PUT coupon takes `employee_code`; ingest + promote carry it
- [x] bundle + available list carry cap + mode
- [x] staff create/update generates a code; admin staff table shows it;
      promotion form fields (needs code, cap, uses/month)
- [x] regenerate @mm/types; tests

## Register (mm-pos)
- [x] bundle/AvailablePromotion: cap, `employee` mode
- [x] engine: cap in amountOn; choose accepts employee coupon; vectors re-pinned
- [x] chip + code sheet (enter / edit / remove), both apps, local + server
- [x] sale request, promote body + coupon body carry the code; tests

## Review
- API: full suite 5722 passed / 6 skipped; new integration tests (cap 200→170,
  under-cap, inactive staff, monthly limit, bundle, synced sale verified,
  unknown code flagged). Admin `tsc` + eslint clean.
- Register: the pure engine + vector test (1389 vectors, incl. capped/employee)
  compiled and passed with Swift 6.1 on Linux, as did the new chip/code rule
  tests and the model/payload files. **Not verified here:** the SwiftUI sheet,
  `RegisterModel` and `RegisterLocalFlowTests` (no SwiftUI/xcodebuild on
  Linux) — run `swift test` and both `xcodebuild` targets on a Mac.
- Old register builds: the employee chip is invisible until the new build
  ships; nothing can apply the promotion without a code meanwhile.

# Test suite: flakes + speed (pre-push, pr-check, deploy) — 2026-11-10

## Baseline (measured)
- CI deploy.yml, api-only push: ~12 min wall. Test API 578s (pytest 513s),
  deploy-gcp 117s (VM script 97s: backup 25s, api cutover 29s, pos-api 21s,
  git+pull 13s, migrate 6s), deploy-web +208s after deploy-gcp.
- In CI `test_replenishment_forecast.py` alone = ~308s of the 513s.
- Local (11 cores, PG17): full suite serial 237s; replenishment 121s of it.
- Pre-push: frontend tsc/lint/vitest + full serial pytest.

## Root causes / flakes
- [ ] replenishment facts built over every branch x produced good left active by
      earlier tests (144 x 52 after a full run) — scope `_build` to the file's
      own world. 121s -> 19s on a polluted DB.
- [ ] Shared mutable test DB: rows accumulate across runs (5461 had 190k rows)
      and across files (last-admin guard, VAT sums). Per-worker DB cloned from
      the migrated template at session start (`tests/conftest.py`).
- [ ] Order-dependence hunt: randomised + xdist runs, fix what surfaces.
- [ ] next/font/google network fetch at build -> next/font/local (woff2
      committed, OFL), drop `scripts/retry-build.sh` from builds.
- (already fixed on main: live_baskets clock dc64017a, memory_telemetry loop de7ff8b4)

## Speed
- [ ] pytest `-n 4 --dist loadfile` in deploy.yml test-api + pr-check (keep only if measured faster)
- [ ] pre-push: changed-path gating, web/admin in parallel, pytest -n auto, uv-sync venv if missing (no silent skip)
- [ ] deploy-web/admin: lint/test/tsc in a verify job off the critical path
- [ ] deploy-gcp: skip pre-migration pg_dump when DB already at image head (owner OK'd 2026-11-10; nightly cron remains); drop redundant buildx setup

## Verify
- [ ] Full suite green serial + xdist, 3 randomised runs; before/after timings
- [ ] PR: pr-check timings vs baseline; deploy.yml measured after merge (owner go-ahead)

# MM-20261031-003: two couriers for one order; P&L redo double count

## Incident (2026-10-31, Barsha → International City)
- 15:31:05 our Slider create (8 s timeout) → 15:31:13 Slider creates delivery
  36949736 → 15:31:16 our ReadTimeout, logged "Slider is unreachable: " →
  courier_service fell through to Lalamove (AED 40, driver assigned 15:32).
  Slider's pushes (rider 15:31:45, at pickup 15:39) named our reference 2342330
  and matched nothing: the row was Lalamove's.
- Lalamove refused an API cancel once a driver had accepted ("Cannot cancel
  order") — the shop cancels in the Lalamove app. Row switched to Slider
  36949736 (car, AED 41.56) by hand; `slider_service.refresh` moved the order
  to out for delivery and sent the customer's out-for-delivery email (15:58).
  Pre-switch row saved in the session scratchpad.
- Only Slider timeout in 30 days of logs; only stray Slider booking since
  webhook logging began (25 Oct). The one time it happened, Slider had booked.

## Fix
- [x] `SliderError.ambiguous`: a create that may have reached Slider (read/
      write timeout, dropped reply, 5xx). Connect-phase failures are not.
      Timeouts now name themselves (httpx's carry no message).
- [x] `slider_service.dispatch_order`: ambiguous → `AWAITING_CONFIRMATION`,
      a `last_error` naming the reference, committed. No fallback, no retry
      ladder, no re-dispatch (`courier_service` guards). Slider's first push
      matches by our reference and `_confirm_booking` completes it (id,
      tracking, stamp packed, clear the hold). No push → needs attention.
- [x] P&L: `order_pnl._cogs_lateral` drops a sale movement that was reversed
      and redone (the order has another consumption). Sept −227.01, Oct
      (1–30) −26.39 on prod; July unchanged; AGG-20261004-028 (reversed, no
      redo) still counted.
- [x] Tests (both fail on the old code); 4568 unit + 46 integration pass.

# P&L: purchase-order stock not yet in COGS

Owner ask (2026-10-31): below the P&L, the window's completed purchase orders —
total value, less what has already been consumed in orders (so nothing is
counted twice with COGS), and net. Misc lines excluded (already in the P&L).

- [x] Define the math. Received = stock lines of closed POs dated in the window,
      net of recoverable VAT (like COGS). Consumed = the share of each (PO,
      item)'s received quantity that orders `in_pnl_clause` counts have drawn,
      **to date**, followed physically through FIFO: layer draws, batches,
      transfers, returns, and negative stock a receipt paid back (rule 2,
      oldest debt first, read off `running_quantity`). Net = Received −
      Consumed, split into used elsewhere (counts, internal use, adjustments,
      orders no P&L counts) and in stock.
- [x] Rejected: following `priced_by_line_id`. A PO prices stock a count
      found earlier (go-live opening stock); on prod that credited one PO with
      88 kg sold against 12 kg delivered. Found-stock regression in the test.
- [x] Reversed issues (voided-order restocks) are skipped: the stock went back
      on the layer and is counted where it is drawn again.
- [x] `services/orders/pnl_purchase_orders.py`, `GET /profit-loss/purchase-orders`
      (`reports.cost`), schemas in `schemas/pnl.py`, openapi + @mm/types.
- [x] Admin: `PurchaseOrderStock` under the statement, own request; per-PO
      table on demand.
- [x] Tests; push to main.

## Review (before push)
- Integration test worked by hand (batch → transfer → sale, return, cancelled
  order, write-off, sale before the PO was keyed, found stock priced by a PO,
  misc line excluded): exact to the fil.
- Read-only run against prod: Sept 27 POs, received 14,508.54, consumed
  8,998.73, net 5,509.81 (4,754.62 used elsewhere — almost all count
  shortfalls — and 755.19 in stock); Oct 68 POs, 57,584.12 / 29,862.18 /
  27,721.94. Quantity conserved on every (PO, item) — no clamp fired. ~0.9 s.
- Found, not fixed (changes P&L figures; needs the owner's call): the P&L's
  COGS lateral counts order consumption that was later reversed by a
  `correction` (stock audits of pre-go-live backfills). Overstates COGS by
  ~4,500 in July, 227 in Sept, 26 in Oct.
- Audit of the Sept/Oct cases (22 orders): 21 are `reconsume_order` re-dos —
  the old stock record reversed and a new one posted — and the P&L counts
  both, so the old one is double-counted. 17 re-dos added an item the first
  record missed (a product with no recipe yet, e.g. Lotus Cookie Melt on
  7 orders re-run 09-19 22:15; mixed-box options not expanded, the 09-19
  combo remediation; a marketplace option not mapped). 1 swapped a wrong item
  (Red Velvet cookies → Eggless Fudge Brownie, AGG-20260920-047). 3 re-posted
  exactly the same lines (AGG-20260918-052, a race in the combo remediation;
  MM-20260921-002 and MM-20260924-001, edits that changed nothing). The 22nd,
  AGG-20261004-028 (29.01), is a late-recovered sale whose stock counts had
  already taken: its COGS is real and the P&L is right to keep it. So a fix
  must drop only the reversed half of a re-do pair (same
  `correction_group_id`), not every reversed record.

# Admin: product modifiers up top + editable; PO line cost comparison

Owner ask (2026-10-22): (1) on the admin product page, move the modifiers up
next to the product details, make them larger and editable (option prices
especially); (2) on PO creation, compare each inventory line's unit cost with
the item's latest purchase (linking that PO in a new tab) and its current
weighted average cost, as better / same / worse.

Prod shape: 62 modifiers, each linked to exactly one product, ≤16 options.
Option prices live on the modifier, so an edit reaches every linked product.

- [x] API: `PUT /products/{slug}/modifiers/{modifier_id}` — edit a link's
      min/max/free/unique without unlink + relink.
- [x] API: `POST /inventory/purchase-orders/line-cost-check` — server-quoted
      unit cost per draft line, latest received purchase of the item (scoped to
      the caller's branches), current average cost (null when no costed stock),
      and the comparison (difference, fraction, verdict). Money stays server-side.
- [x] Tests for both; regenerate openapi.json + @mm/types.
- [x] Admin: `ProductModifiers` panel right after Basic Information — option
      table with inline price + on/off, per-modifier Save/Discard, rule editing.
- [x] Admin: PO create — unit cost from the quote; a comparison row under each
      inventory line with the latest PO as a new-tab link.
- [ ] Lint / typecheck / tests; push to main; deploy; verify on prod.

## Review (before push)
- API: 5150 passed against a local Postgres 16 at head (incl. 4 new integration
  tests: latest = newest invoice date among received, non-voided POs in the
  caller's branches; unknown average stays null). ruff + format clean;
  openapi.json and generated.ts current.
- Admin: tsc, eslint (no new warnings), vitest 155 passed (8 new). Both screens
  rendered in Chromium against mocked API responses and checked by eye.
- "Same" is within ±0.5% of the reference (`SAME_WITHIN`); the % is always shown.


# P&L accuracy: marketplace net to the fil (Sept 2026 and onward)

Owner ask (2026-10-10): add Talabat's Order Compensation charges to the P&L and
make channel and order-level P&L as accurate as possible, for September and for
future orders.

Audit (prod, Sept): order-level P&L net-to-shop vs each marketplace's net payable —
Deliveroo/Keeta/noon exact, Careem −0.12 (12 orders × 0.01), Talabat −1.71
(173 × 0.01; Talabat rounds the net, we round each fee+VAT). Statement totals vs
their order lines: Careem/Keeta exact; Deliveroo 14–20 Sep +40.00; noon +0.31–0.44
per weekly statement; Talabat payouts −15.00 twice (Order Compensation).

- [x] Deliveroo: a cancelled order's settled net must include the
      `cancelled_order_value` credit (AGG-20260916-071: +26.98, booked −13.02 by
      migration 313). Fix the derivation + repair the row.
- [x] Talabat: read each payout invoice's `customerRefundCharges`
      (getInvoiceDetails) into order-less statement lines; the P&L books refund-
      type period lines as refunds (no VAT), not as fees. Sept: 2 × 15.00.
- [x] Order fees reconcile to the marketplace net: put the sub-0.05 VAT
      rounding residue on the commission so an order's P&L net equals its payout
      (Talabat, Careem). Re-promote September.
- [x] noon: book each weekly statement's rounding residue (statement net − its
      lines) as an order-less line, so the channel nets to what noon paid.
- [x] Verify: Sept P&L per channel nets to statement/payout totals; 161,060.

## Review (prod, after deploy + Talabat/noon finance re-pull + re-promotion)
- GMV 161,320 − refunds 260 (incl. Talabat Order Compensation 30.00) = 161,060.
- Order level: 0 of 2,746 statement-settled orders differ from their payout
  (Careem/Talabat rounding gone; Deliveroo AGG-20260916-071 now +26.98).
- Channel net to shop vs paid: Keeta 27,649.44, noon 21,194.42, Careem 4,643.91,
  Deliveroo 5,193.54 — all exact. Talabat 47,143.72 vs 47,143.07 paid: 0.65 of
  Talabat's own payout-level rounding across 18 payout invoices (its detailed
  statement, 47,005.12, ties to the fil).
- Hourly promotion only revisits ~30 days, so the Aug–early-Sep rows migration
  314 marked were re-promoted by a ranged promote (since 2026-08-01). 8 August
  Careem rows still read updated_at > promoted_at by microseconds (since 7 Sep).

# September aggregator GMV audit (P&L 161,090 vs accountant 161,142)

Owner ask (2026-10-10): deep-audit Sept aggregator GMV (incl. VAT) less refunds;
find who is wrong and fix every issue found.

Facts (prod, read-only): P&L reproduces 161,090.00 exactly (GMV 161,320 − refunds
230). Noon/Keeta/Careem/Deliveroo reconcile to their own statements to the fils;
Talabat to its payouts per chain/period except 12–14 Sep (15.04 short).

- [x] Reproduce the P&L figure from prod; reconcile each channel to statements/payouts.
- [x] Lock-key collisions: auto-deliver ≡ scheduler-leader (480A) so the stale
      `out_for_delivery` safety net has never run; sales ≡ daily email (4805),
      finance ≡ business-day (4806), catalog ≡ abandoned checkout (480B).
      Unique keys + a test that scans every `*LOCK_KEY` literal.
- [x] Noon/Deliveroo settled cancellations ignored by `_cancellation_net`:
      AGG-20260924-009 (noon paid +28.66) is in no P&L line; AGG-20260930-054
      (Deliveroo charged −17.90) books −0.85. Trust the figure once the order is
      on a statement.
- [x] Talabat statements never arrive by the nightly finance sweep (1-day window;
      Talabat back-dates statements). September's detailed statement and the
      23–30 Sep payouts are missing. Widen Talabat's finance window.
- [x] Keeta bills are renders frozen when requested: newest render per (shop, week)
      now wins (it was the oldest); payouts carry Keeta's Settlement date as due date.
      22–30 Sep (8,488.08) was rendered 1 Oct for a 2 Oct settlement. A fresh
      render (2026-10-10) says Settled, 2 Oct. The worker now asks Keeta for a
      fresh render itself (`w/download/task/create`, the portal's Download
      button) at day 3 and day 10 after each cycle, and for any cycle never
      rendered (22–31 Aug).
- [x] Talabat Sept finance pulled (1 Sep–9 Oct): detailed statement 1,211 orders,
      subtotal 75,785 (= our 75,320 + 465 of shop-caused cancellations Talabat
      bills as sales), net 47,005.12 (ties to the fil). Payouts for Sept periods
      47,143.07 = accountant's received 47,144. Short vs orders: 15.05 (12–14 Sep)
      + 15.11 (27–30 Sep). Attachments now download through `RequestStatements`
      (they 404'd as bare paths); all 14 Aug/Sep documents archived. Credit note
      CUAE-00114424 / the SOA: "Customer Refund (Charged to You)" 30.00 — the
      short-payment (the ~0.65 rest is per-period rounding). Not in our order
      data, so not in the P&L's refunds yet.
- [ ] After deploy: confirm auto-deliver books AGG-20260928 (noon FG9SNNLIQ25AXAA),
      migration 313 writes 9 rows, and the nightly finance pass lands Talabat's
      September statement (or run a Talabat finance range for 1–30 Sep by hand).

## Review
- Bridge: P&L 161,090.00 (GMV 161,320 − refunds 230). + 40.00 noon
  FG9ONNBM32FWXVA, a sale on noon's statement, now booked as 28.66 compensation
  (not GMV) = 161,130.00. Accountant 161,142.00: 12.00 unexplained without their
  per-channel sheet. Likely a Talabat in-transit compensation of 12.00 (3863208103
  on 1 Sep or 3914253124 on 25 Sep).
- Accountant's sheet (Online Sept Sale 26): 161,142 = Talabat 75,467 + Noon 30,085
  + Careem 6,935 + Keeta 41,050 + Deliveroo 7,605. Against ours: Talabat +147
  (counts the 5 compensated cancellations: 1,207+5 = 1,212 orders, 168.60; 21.60
  left for Talabat's Sept statement), Noon −150 (noon statement sales: net of the
  190 shop-funded discounts, plus the 40 cancelled-but-billed order), Keeta +55
  (likely 5167841430845412, gross 55, Keeta-compensated), Careem/Deliveroo exact.
- Their commission/received: Careem and Deliveroo commissions look swapped
  (Careem fees 2,181.94 ex VAT; Deliveroo 2,334.60 ex VAT); Deliveroo received
  5,423 vs 5,153.54 on its statements. Keeta 22–30 Sep payout (8,488.08) shows
  `pending` because the bill is never re-read after its first download.
- Talabat 12–14 Sep paid 15.04 less than our order data implies. Wait for the
  September detailed statement to name the order.
- 4,539 unit + P&L integration tests pass; migration 313 up/down/up on Postgres 16.

# Third-party courier cost: entered by hand, never the quote

Owner ask (2026-10-05): MM-20261003-002 went out with a third party and the P&L
booked its 49.00 checkout quote as courier cost. Remove it for third parties;
instead let a person enter what was paid once delivered (VAT inclusive by
default), counted as courier charges in the P&L.

- [x] `OrderDelivery.courier_cost` (hybrid): third party → `cost_total` only; others unchanged (invoice, else quote).
- [x] P&L, economics, delivery response, dashboard (fee total, confirmed/pending, per-courier), daily sales email, custom orders read it; a third party with no entry is not "fees pending".
- [x] Reassigning to a third party clears the previous courier's fare; migration 312 clears the two already left (guarded to exact rows/values).
- [x] `PUT /orders/{n}/delivery/courier-cost` (`orders.manage`, delivered third-party only, `vat_inclusive` grosses up 5%), audited.
- [x] Admin delivery panel: renders the API's `courier_cost`; optional editor on a delivered third-party order.
- [x] Types regenerated; tests (unit + integration on Postgres).

## Review
- Full API suite on a local Postgres: 5,093 passed. Admin type-check, lint (no new warnings), 143 tests pass.
- MM-20261003-002's P&L moves from courier 49.00 / PC3 28.29 to courier 0 / PC3 74.95 until a cost is entered.

# Foodics as the fallback when GrubOps lists an order but won't serve its detail

Owner ask (2026-10-05): a GrubTech-branch order GrubOps lists but 404s on
`getOrderInfo` must still reach the register and still be Packed/Cancelled from
it, exactly as today. Failsafe, all edge cases, no regression.

Facts established on prod data: every GrubOps-listed order is also a Foodics
order (GrubTech publishes it within a second); GrubOps line `externalId` IS the
Foodics product / modifier-option id (1:1, 43 items + 127 options over 3,218
orders, zero conflicts); Σ Foodics product totals − Foodics discount == GrubOps
`totalPrice` (incl. discounted Noon orders); Foodics `total_price` adds the
marketplace delivery charge and its `customer` is a GrubTech placeholder — use
neither. The summary carries customer name/phone, payment method and status.

- [x] Foodics client: `list_recent_orders(branch_id, page)` with products/options/branch includes.
- [x] `grubops/grubops_foodics_fallback.py`: find the one Foodics order matching the summary (mapped Foodics branch, canonical channel, exact external id, ±30 min), refuse on 0 / >1 / money disagreement / no live lines; translate Foodics ids → GrubOps recipe/modifier ids (order history, then unique exact-name on approved map); build a GrubOps-shaped `info` (publish history carries the Foodics id) marked `_fallback`.
- [x] `_ingest_one`: on 404, after a 90 s grace and within 12 h, build the info and run the unchanged `ingest` (create/adopt, register, push, stock, Foodics id). A fallback order whose summary status moves while detail still 404s re-applies status. When the real detail lands, it replaces the raw and fills any customer field the summary lacked.
- [x] Gate on `foodics_orders_service.is_enabled()`; any Foodics error → today's behaviour (wait, retry next tick).
- [x] Tests: matcher, translation, money refusal, loop wiring (grace, gate, status re-apply, detail upgrade), no change for the served-detail path.
- [x] ruff + full API unit suite; dry-run the builder against prod for Barsha 3937792428 (read-only).

## Review
- 4,500 unit tests pass (12 skipped); ruff clean. New: 33 fallback tests + 7 loop/upgrade tests.
- Read-only prod dry run, Barsha 3937792428: matched Foodics #20485, 55.00, box + 3 options all resolve to MM product/options, rider code 2663, note "No cutlery.", Foodics id cached.
- Rebuilt all 55 GrubOps-served orders of 2026-10-05 from Foodics: 55/55 identical match, total and lines (recipe + modifier ids). Only Careem's driver code differs from GrubOps' sequence number, and the stored Careem codes are already last-4, which is what the fallback produces.
- Not covered (separate): a GrubOps *listing* outage (500s, 18:53–19:37 on 2026-10-05) — no summary, so nothing to fall back from.

# Barsha Heights menu PDF → "Melting Moments Cafe" + modifier grouping

Scope confirmed with owner: **menu PDF only** (receipts stay "Attibassi Coffee" — do NOT touch the `najm` legal-entity row / no migration).

> **Superseded 2026-11-08 (owner):** the `najm` entity itself is now branded "Melting Moments Cafe" + café logo (migration 322, also the Barsha address), so receipts/invoices match and the menu override was removed.

## 1. Logo asset (GCS)
- [ ] Resize the cafe logo to 512×512 (match existing `melting-moments.png`), save as `melting-moments-cafe.png`.
- [ ] Upload to `gs://mm-product-images/logos/melting-moments-cafe.png` (public, cache 300s), same as courier-logo pattern.
- [ ] Verify the public URL serves.

## 2. Menu-PDF brand override for Barsha (najm) — no DB change
- [ ] In `menu_pdf/builder.py::_resolve_brand`, add a menu-PDF-only override keyed by legal-entity `reference`: `najm` → brand "Melting Moments Cafe", the new cafe logo URL, `MELTING_MOMENTS_THEME`. Documented as presentation-only (receipts unaffected).

## 3. Modifier grouping — one shared header per unique size signature
Replace the "single dominant tuple per section" layout with per-signature column blocks so S/M/L and Single/Double each print one header once (no repeated modifier headers).
- [ ] `view_models.py`: add `MenuColumnBlock(columns, items)`; `MenuSection` now holds `blocks: list[MenuColumnBlock]` (drop `items`/`columns`).
- [ ] `builder.py`: replace `_apply_column_layout` with `_build_blocks(items)` — cluster by exact variant signature (first-appearance order), fold a strict-subset size set into a lone superset block, single-price items → one plain block.
- [ ] `templates/menu.html.j2`: iterate `section.blocks`; colhead + price cells key off `block.columns`.
- [ ] `render.py::prepare_menu_assets`: iterate `section.blocks[].items` for image prep.
- [ ] `tests/unit/test_menu_pdf.py`: update MenuSection/blocks construction; rewrite column tests for `_build_blocks`; add mixed-signature-two-blocks test; add najm brand-override test.

## 4. Verify
- [ ] `pytest tests/unit/test_menu_pdf.py`.
- [ ] Render smoke (if WeasyPrint present locally) → eyeball Barsha PDF.
- [ ] Commit (author: Hussain Abbasi <h_abbasi97@hotmail.com>, no co-author trailer).

## Review — done
- Logo uploaded: `gs://mm-product-images/logos/melting-moments-cafe.png` (512×512, public, 200 OK).
- Menu-PDF brand override (`_MENU_BRAND_OVERRIDES`, builder.py): `najm` → "Melting Moments Cafe" + cafe logo + Melting Moments theme. **Entity row untouched → receipts stay Attibassi.** No migration.
- Modifier grouping: `_build_blocks` clusters items by exact size signature; strict-subset sizes fold into a lone superset; single-price items → one plain block. View model now `MenuSection.blocks: list[MenuColumnBlock]`. Template + render.py updated.
- Tests: `pytest tests/unit/test_menu_pdf.py` → 29 passed, 1 skipped (WeasyPrint/Pango absent). ruff check + format clean.
- Visual: rendered a Barsha-like sample to HTML and eyeballed it — MM Cafe logo + pink theme; Hot Coffee shows one S/M/L header (Mocha M/L folded), one Single/Double header, Filter Coffee plain. Correct.
- Not committed: working tree carries another session's unrelated changes (operations.py, transfers.py, recost script) and we're on `main`. Left for a deliberate branch/commit.

## Files changed
- apps/api/app/services/catalog/menu_pdf/view_models.py (add MenuColumnBlock; MenuSection.blocks)
- apps/api/app/services/catalog/menu_pdf/builder.py (brand override; _build_blocks)
- apps/api/app/services/catalog/menu_pdf/render.py (iterate blocks)
- apps/api/app/services/catalog/menu_pdf/templates/menu.html.j2 (blocks loop)
- apps/api/tests/unit/test_menu_pdf.py

---

# Customer delivery areas + address geocoding

## Plan
- [ ] Trace the customer cache, delivery-zone geometry, and aggregator address ingestion paths.
- [ ] Add a filter-aware delivery-area cache/API that aggregates valid UAE address coordinates by customers, revenue, or AOV and includes the currently live delivery polygons.
- [ ] Add a Delivery areas customer tab with the existing date/search controls shared by both tabs.
- [ ] Add guarded Google Maps geocoding for address-bearing aggregator orders that lack coordinates; never retry normal channel rows that already have coordinates and accept failed/out-of-UAE results without failing the pull.
- [ ] Add focused API/service/UI tests, regenerate OpenAPI contracts, run linters and relevant tests.
- [ ] Commit the completed feature as Hussain Abbasi.

# DSO + Karama stock audit, close of 2026-10-10

Baselines: DSO CNT-007539 (2026-10-03 03:57), Karama CNT-007693 (2026-10-03 10:51).
Every delivered order since then draws stock; box picks resolve correctly.

## Data fixes (one-time scripts)
- 4 Karama Talabat orders filed with no lines (re-cased CSV headers, fixed in cf85f09):
  lines written, consumption re-posted at revision 2.
- 3 Noon orders refunded after delivery (cancelled from `created`, never consumed):
  consumption posted at the order's own time.

## Counts posted (bulk stock audit, admin@)
- CNT-009071 DSO: 27 counted, 5 adjusted. Fudge +3 / Eggless -3 = TRF-008333 sent the
  wrong SKU; Ferrero -3 = TRR-008877's 3 Ferrero not on the shelf; Nutella/Brookie melt
  small +1/-1.
- CNT-009072 Karama: 39 counted, 20 adjusted. Sheet's "Tin" = Big/500 g (owner
  confirmed); "Red velvet cookies" = Red Velvet and Nutella Cookie. Unsold desserts
  and slices binned with no waste entry; cookie-melt sizes mixed; small bags +42.

## Review
On-hand equals the staff sheets on all 66 lines after posting. Open, proposed only:
Karama packaging recipes overdraw small bags (56 drawn vs ~14 used); DSO packaging
has never been counted (Box of 3 -78, small bags -275).
