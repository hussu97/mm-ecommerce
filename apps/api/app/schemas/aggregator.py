"""What the bootstrap/warmer worker sends when it hands a session to the API,
and what the reconciliation dashboard reads back."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class AggregatorSessionPush(BaseModel):
    """A freshly captured marketplace session, pushed in for the ingest to replay.

    The worker that runs the browser sends the bundle here; the API seals it
    and stores it. The cookies carry the load-bearing anti-bot cookie,
    `header_profile` the exact request fingerprint, `storage_state` the
    Playwright blob a restarted worker hydrates.
    """

    channel: str
    account_ref: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    tokens: dict = Field(default_factory=dict)
    header_profile: dict[str, str] = Field(default_factory=dict)
    #: Playwright storage_state + origin-scoped sessionStorage. Optional so an
    #: older worker that only captured cookies still pushes; the API then keeps
    #: whatever blob it already has rather than wiping it.
    storage_state: dict | None = None
    token_expires_at: datetime | None = None
    cookie_expires_at: datetime | None = None


class AggregatorReauthBackoffPush(BaseModel):
    """The worker publishing when it will next re-drive a channel's login.

    Sent on a reauth failure (with the backoff's next-attempt time) so the ingest
    can skip a wait the worker will not honour in time; `backoff_until=None` clears
    it. Same push-bearer auth as the session push.
    """

    channel: str
    account_ref: str = ""
    backoff_until: datetime | None = None


class AggregatorWorkerSession(BaseModel):
    """The decrypted session a worker hydrates from after a deploy/restart.

    Secrets on the wire, authenticated with the same push bearer as POST
    `/session`. The admin health read (`GET /sessions`) never returns this.
    """

    channel: str
    account_ref: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    tokens: dict = Field(default_factory=dict)
    header_profile: dict[str, str] = Field(default_factory=dict)
    storage_state: dict | None = None
    token_expires_at: datetime | None = None
    cookie_expires_at: datetime | None = None
    status: str
    last_warmed_at: datetime | None = None
    #: The API's authoritative "why this session is dead", or None when it is
    #: healthy. The worker's heal loop honours this instead of re-deriving the
    #: rule — its own copy drifted and missed that Talabat's rotating cookie
    #: expiry is advisory, which cost ~6x the re-logins it should have run.
    unusable_reason: str | None = None
    #: The API can renew this channel without a headed browser. Published from
    #: the channel policy so every worker path makes the same decision.
    server_refreshable: bool = False


class AggregatorWorkerHealChannel(BaseModel):
    """Status-only row for worker heal checks — never cookies, tokens, or blobs.

    `token_expired` / `cookie_expired` are cheap column comparisons against now
    (a NULL expiry is unknown, not expired). `needs_heal` is the authoritative
    policy result consumed by the always-on worker daemon and one-shot VM gate.
    """

    channel: str
    status: str
    token_expired: bool = False
    cookie_expired: bool = False
    #: The API's authoritative liveness verdict. Keeping this server-side means
    #: advisory cookie-expiry rules cannot drift into a second implementation in
    #: the worker.
    needs_heal: bool = False
    #: A dead session may still need no browser: Deliveroo, for example, is
    #: re-minted by the API immediately before its sweep.
    server_refreshable: bool = False


class AggregatorSessionResponse(BaseModel):
    """The stored session's health, echoed back to the worker."""

    model_config = ConfigDict(from_attributes=True)

    channel: str
    account_ref: str
    status: str
    token_expires_at: datetime | None = None
    cookie_expires_at: datetime | None = None
    last_bootstrap_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error: str | None = None


class AggregatorMailboxWrite(BaseModel):
    """OTP mailbox for one aggregator, written sealed at rest.

    Two providers share this object so each channel can have its own recipe:

    - `imap` — host/user/password (legacy).
    - `graph` — that channel's own Microsoft app (`client_id` + `client_secret`)
      plus, after `mailbox-auth`, a `refresh_token`. Secrets may be omitted on
      a later save to keep the stored value.

    `sender_filter` / `subject_filter` narrow which mail is treated as the
    code (Talabat `no reply` / Noon `verify`).
    """

    provider: str | None = None
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = None
    password: str | None = None
    folder: str | None = None
    sender_filter: str | None = None
    subject_filter: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    tenant: str | None = None
    redirect_uri: str | None = None
    refresh_token: str | None = None


class AggregatorMailboxPublic(BaseModel):
    """Admin view of a linked OTP mailbox — never secrets."""

    provider: str = "imap"
    host: str = ""
    port: int = 993
    username: str = ""
    folder: str = "INBOX"
    sender_filter: str = ""
    subject_filter: str = ""
    client_id: str = ""
    tenant: str = "consumers"
    redirect_uri: str = ""
    has_password: bool = False
    has_client_secret: bool = False
    has_refresh_token: bool = False


class AggregatorAccountPush(BaseModel):
    """A durable login recipe for one channel, stored sealed at rest.

    Distinct from the session cookie jar: this is the email/password, the
    login method (including OTP vs no OTP), and the OTP mailbox the worker
    reads a code from (per-channel Microsoft Graph app, or IMAP). `password` /
    `mailbox.password` / `mailbox.client_secret` may be omitted on a later
    save to keep the stored secret. `extras` is non-secret portal config
    (Deliveroo `org_id`).
    """

    channel: str
    account_ref: str = ""
    login_method: str | None = None
    email: str | None = None
    password: str | None = None
    mailbox: AggregatorMailboxWrite | None = None
    clear_mailbox: bool = False
    extras: dict | None = None


class AggregatorAccountPublic(BaseModel):
    """Admin health for one login recipe — never a password."""

    channel: str
    account_ref: str = ""
    login_method: str
    otp_required: bool = False
    email: str = ""
    has_password: bool
    has_mailbox: bool = False
    mailbox: AggregatorMailboxPublic | None = None
    extras: dict = Field(default_factory=dict)
    updated_at: datetime | None = None


class AggregatorWorkerAccount(BaseModel):
    """Decrypted login recipe for the worker. Secrets on the wire, on purpose.

    Authenticated with the same push bearer as POST `/session`. The admin
    health read never returns portal or mailbox secrets.
    """

    channel: str
    account_ref: str = ""
    login_method: str
    otp_required: bool = False
    email: str = ""
    password: str = ""
    mailbox: dict = Field(default_factory=dict)
    extras: dict = Field(default_factory=dict)


class KeetaOrdersPush(BaseModel):
    """A batch of in-page-fetched Keeta order payloads, pushed in for ingest.

    Keeta cannot be swept over httpx (its `mtgsig` request signing lives in the
    page), so the bootstrap worker fetches each `getOrders` response in-page and
    hands the raw payloads here. Each payload is parsed by `keeta_provider` into
    channel-neutral orders and upserted, exactly as the httpx sweep does for the
    other four channels — this endpoint is simply Keeta's transport.
    """

    payloads: list[dict] = Field(default_factory=list)


class KeetaOrdersResult(BaseModel):
    """How many orders the pushed Keeta payloads upserted."""

    ingested: int


class KeetaMenuPush(BaseModel):
    """The in-page-fetched Keeta menu (one payload per shop), pushed for the
    catalog sync. Keeta's menu API is mtgsig-signed in-page, so the worker reads it
    and pushes it here; it is stored as the keeta menu snapshot."""

    payloads: list[dict] = Field(default_factory=list)


class KeetaMenuResult(BaseModel):
    """Confirmation the pushed Keeta menu was stored."""

    stored: bool
    shops: int


class DeliverooMenuPush(BaseModel):
    """The in-page-captured Deliveroo menu + opening hours (one payload per
    restaurant: `{rst_id, menu, hours}`), pushed for the catalog sync. Deliveroo's
    menu is behind Cloudflare + a webrom token, so the worker captures it in the
    browser and pushes it here; stored as the deliveroo menu + hours snapshots."""

    payloads: list[dict] = Field(default_factory=list)


class DeliverooMenuResult(BaseModel):
    """Confirmation the pushed Deliveroo menu + hours were stored."""

    stored: bool
    restaurants: int


class KeetaFinancePush(BaseModel):
    """A batch of in-page-fetched Keeta finance payloads, pushed in for ingest.

    The bootstrap worker fetches the finance data in-page (where the portal's JS
    signs the request), then hands the raw payloads here. Each is parsed by
    `keeta_provider.parse_finance` into channel-neutral statements and payouts
    and upserted. When the payload contains only download-task metadata (the
    actual figures live in PDF invoices), the parse returns empty lists and
    records a truncation note — the response still returns 200 with zero counts
    so the worker can surface the note.
    """

    payloads: list[dict] = Field(default_factory=list)


class KeetaFinanceResult(BaseModel):
    """How many statements and payouts the pushed Keeta finance payloads upserted."""

    statements: int
    payouts: int
    truncation_note: str | None = None


class DeliverooFinancePush(BaseModel):
    """A batch of in-page-fetched Deliveroo invoice payloads, pushed in for ingest.

    Deliveroo's invoice list replays over httpx, but the invoice download 403s
    behind Cloudflare, so the bootstrap worker downloads each statement CSV and
    PDF in-page (carrying the browser's `cf_clearance`) and hands the raw
    payloads here. Each payload is one invoice:
    `{"invoice": <raw dict>, "statement_csv": <text|None>,
    "statement_pdf_b64": <b64|None>}`. `deliveroo_provider.parse_pushed_finance`
    turns it into a statement with per-order lines and an archived VAT PDF.
    """

    payloads: list[dict] = Field(default_factory=list)


class DeliverooFinanceResult(BaseModel):
    """How many statements and lines the pushed Deliveroo invoice payloads upserted."""

    statements: int
    lines: int
    truncation_note: str | None = None


class AggregatorBranchMapIn(BaseModel):
    """An outlet↔branch mapping to create or update from the admin.

    The mapping lives in the DB (seeded by migration 152, edited here) rather
    than in code, so a re-onboarded outlet or a new branch is a row change, not
    a deploy. Keyed on `(channel, branch_id)`; posting the same pair updates it.
    """

    channel: str
    branch_id: UUID
    external_outlet_id: str | None = None
    external_brand_id: str | None = None
    external_company_id: str | None = None
    channel_ref: str | None = None
    is_active: bool = True


class AggregatorBranchMapOut(BaseModel):
    """One outlet↔branch mapping row, with the branch name for display."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    channel: str
    branch_id: UUID
    branch_name: str | None = None
    external_outlet_id: str | None = None
    external_brand_id: str | None = None
    external_company_id: str | None = None
    channel_ref: str | None = None
    is_active: bool


class AggregatorReconciliationOut(BaseModel):
    """One reconciliation row for the dashboard — the maker-checker's output.

    `branch_name` is joined from `branches`; `flags` is the list of issue codes
    raised (never null on the wire — an unflagged order carries `[]`).
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    channel: str
    external_order_id: str
    branch_id: UUID | None = None
    branch_name: str | None = None
    mm_order_id: UUID | None = None
    match_status: str
    item_flag: bool
    refund_flag: bool
    refund_agg: Decimal | None = None
    refund_mm: Decimal | None = None
    commission_actual: Decimal | None = None
    commission_rate_effective: Decimal | None = None
    total_agg: Decimal | None = None
    total_mm: Decimal | None = None
    amount_variance: Decimal | None = None
    flags: list[str] = Field(default_factory=list)
    reconciled_at: datetime | None = None


class AggregatorReconciliationList(BaseModel):
    """A page of reconciliation rows, plus the unpaginated total for the filter."""

    items: list[AggregatorReconciliationOut]
    total: int


# ── sync runs (the ingest trail the admin Runs table shows) ───────────────────
class AggregatorSyncRunOut(BaseModel):
    """One recorded ingest run — a channel×trigger, with its outcome and stats.

    `stats` is the run's JSON blob verbatim (what was retrieved and the promotion
    split); the flat fields lift the figures the table columns show so the UI does
    not have to know the blob's shape. `error` is the failure reason (or the
    per-mode partial reasons), null on a clean run."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    channel: str
    mode: str
    status: str
    from_date: str | None = None
    to_date: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    stats: dict | None = None
    # Lifted from stats for the table columns (null when a run recorded none).
    orders_retrieved: int | None = None
    orders_promoted: int | None = None
    orders_promoted_new: int | None = None
    orders_promoted_existing: int | None = None
    orders_not_promoted: int | None = None
    pct_promoted: float | None = None
    statements_total: int | None = None
    payouts_total: int | None = None
    invoices_total: int | None = None


class AggregatorSyncRunList(BaseModel):
    """A page of sync-run rows, newest first, plus the unpaginated total."""

    items: list[AggregatorSyncRunOut]
    total: int


class BranchHoursSyncRunOut(BaseModel):
    """One recorded working-hours push for one (branch, channel).

    `planned` is the payload the writer would send (endpoint + a compact
    day→window summary), captured even on a dry run so the enumeration is
    auditable without touching a portal. `dry_run` says which mode wrote it;
    `error` is the failure reason, null on a clean push."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    branch_id: UUID
    branch_name: str | None = None
    channel: str
    status: str
    dry_run: bool
    planned: dict | None = None
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime


class BranchHoursSyncRunList(BaseModel):
    """A page of hours-sync rows, newest first, plus the unpaginated total."""

    items: list[BranchHoursSyncRunOut]
    total: int


class KeetaHoursShop(BaseModel):
    """One Keeta shop's whole weekly schedule, MM's source of truth, for the
    worker's in-page write. `weekly` keys are `sun`..`sat` (MM Sunday-first),
    each a list of `{startTime,endTime,option}` slots in seconds-from-midnight;
    a closed day is `[{startTime:0,endTime:0,option:1}]`."""

    shop_id: str
    branch_id: UUID
    weekly: dict[str, list[dict]]


class KeetaHoursScheduleOut(BaseModel):
    """The MM hours the Keeta worker job applies in-page. `dry_run` echoes the
    API's live flag so the worker builds the body but does not POST when false-
    for-live, keeping the live decision on the API side."""

    dry_run: bool
    shops: list[KeetaHoursShop] = Field(default_factory=list)


class KeetaHoursOutcome(BaseModel):
    """One shop's result from the worker's in-page hours write."""

    shop_id: str
    ok: bool
    error: str | None = None
    dry_run: bool = True
    planned: dict | None = None


class KeetaHoursResultPush(BaseModel):
    """The worker's per-shop outcomes from the Keeta hours job, to record as
    `branch_hours_sync_run` rows (shop_id → branch via the keeta map)."""

    outcomes: list[KeetaHoursOutcome] = Field(default_factory=list)


class KeetaHoursResult(BaseModel):
    """How many `branch_hours_sync_run` rows the pushed outcomes recorded."""

    recorded: int


class WorkerCommandOut(BaseModel):
    """One write the headed worker is asked to make (busy mode on Keeta).

    `desired` is `closed` (Keeta's "rest" — a same-day close the portal lifts at
    midnight) or `open`. `dry_run` echoes the API's live flag.
    """

    id: UUID
    shop_id: str
    branch_id: UUID
    desired: str
    dry_run: bool
    #: `keeta_shop_status` (busy mode) or `keeta_item_status` (availability).
    kind: str = "keeta_shop_status"


class WorkerCommandsWaitingOut(BaseModel):
    waiting: int


class WorkerCommandClaimOut(BaseModel):
    commands: list[WorkerCommandOut] = Field(default_factory=list)


class KeetaAvailabilityPlanIn(BaseModel):
    """The worker's fresh in-page read of one Keeta shop, to plan against."""

    shop_id: str
    spus: list[dict] = Field(default_factory=list)
    choice_groups: list[dict] = Field(default_factory=list)


class KeetaChoiceSkuStatus(BaseModel):
    group_id: str
    sku_id: str
    status: int


class KeetaAvailabilityPlanOut(BaseModel):
    """What the worker should write to make the shop match MM.

    `spu` maps spuId → 1 (on shelf) / 0 (off); `choice_skus` are the size
    statuses. `dry_run` true = report only. `report` is the plain-text plan for
    the command's result trail."""

    dry_run: bool
    spu: dict[str, int] = Field(default_factory=dict)
    choice_skus: list[KeetaChoiceSkuStatus] = Field(default_factory=list)
    summary: dict = Field(default_factory=dict)
    report: str = ""


class WorkerCommandResultIn(BaseModel):
    ok: bool
    error: str | None = None
    dry_run: bool = False
    #: What the worker read back (e.g. Keeta `businessStatus`), for the trail.
    result: dict | None = None


class WorkerCommandResultOut(BaseModel):
    recorded: bool


class AggregatorRunTriggerIn(BaseModel):
    """What "Run now" asks for. Omit the dates for the standard recent pass; give
    both to backfill an explicit Dubai business-date range (inclusive) — e.g. to
    re-pull days scraped before a fix landed. `channels` narrows the range run to a
    subset (default: every channel); it is ignored for a dateless recent pass, which
    always covers all of them."""

    from_date: date | None = None
    to_date: date | None = None
    channels: list[str] | None = None


class AggregatorSessionHealthOut(BaseModel):
    """One channel's run-readiness, surfaced on "Run now" so an operator sees
    which channels will actually run and which need a headed re-login BEFORE the
    pass — instead of reading it out of a failed sync-run row afterwards."""

    channel: str
    status: str
    #: Live and not past a stored token/cookie expiry — the run will use it.
    usable: bool
    #: Why not, when `usable` is false ("needs_bootstrap", "token expired", …).
    reason: str | None = None
    token_expires_at: datetime | None = None
    cookie_expires_at: datetime | None = None


class AggregatorRunTriggerOut(BaseModel):
    """The answer to a manual "Run now" — did the pass start, and a line to show.

    The pass runs in the background (it takes minutes), so this only reports that
    it was accepted; the Runs table shows the outcome as each channel's row lands.
    `started` is False when the ingest is disabled or unconfigured.

    `session_health` is the pre-run readiness of each channel that will run, so a
    dead session (the usual cause of an empty pass) is visible immediately rather
    than after the fact."""

    started: bool
    detail: str
    session_health: list[AggregatorSessionHealthOut] = []


class ReconSummaryRow(BaseModel):
    """The reconciliation tallies for one channel (or the `all` total row).

    Counts are over the filtered set; `commission_actual_sum` and
    `avg_rate_effective` are the money aggregates the couriers grammar is
    validated against.
    """

    channel: str
    total: int
    matched: int
    unmatched_agg: int
    no_maker_side: int
    unmatched_mm: int
    item_flags: int
    refund_flags: int
    commission_actual_sum: Decimal | None = None
    avg_rate_effective: Decimal | None = None


class ReconSummaryOut(BaseModel):
    """The summary read: per-channel rows and one combined total."""

    by_channel: list[ReconSummaryRow]
    totals: ReconSummaryRow


class AggregatorPeriodChargeRow(BaseModel):
    """One non-order charge a marketplace billed over a period, not per order.

    The recurring cost of being on the platform — Deliveroo's monthly admin fee,
    an invoice-correction credit, the VAT on either — arrives on a settlement line
    with NO `external_order_id`, so it never reaches the per-order reconciliation
    (which is one row per order). These rows surface those lines verbatim: the
    signed `amount` is the merchant's net effect (negative is a charge, positive a
    credit), and a VAT line appears as its own row rather than being split back
    onto the charge, so nothing here is derived. `charge_date` is the line's date.
    """

    channel: str
    charge_date: str | None = None
    line_type: str | None = None
    fee_category: str | None = None
    amount: Decimal
    lines: int = 0


class AggregatorPeriodChargesOut(BaseModel):
    """The period-charges read: the non-order settlement lines over a date range,
    newest first, with the net effect summed across them."""

    from_date: str | None = None
    to_date: str | None = None
    rows: list[AggregatorPeriodChargeRow]
    total_amount: Decimal | None = None


# ── Layer A: settlement reconciliation (sales↔statement↔payout) ───────────────
class SettlementPayoutInfo(BaseModel):
    """The transfer that settled a statement, as far as the payout feed knows."""

    model_config = ConfigDict(from_attributes=True)

    transfer_id: str
    transfer_amount: Decimal | None = None
    transfer_date: str | None = None
    transfer_status: str | None = None


class SettlementStatementRecon(BaseModel):
    """One statement reconciled across its sales, settlement and payout sides.

    `sales_total` sums the orders that settled on this statement;
    `settled_total` sums its order-grain lines; `statement_net_payable` is the
    statement's own declared figure (null for talabat file-rows, which then
    carry a `no_statement_total` flag instead of a false variance). Each
    variance is null when a side is unknown, never a misleading 0.
    """

    model_config = ConfigDict(from_attributes=True)

    channel: str
    statement_id: str
    period_start: str | None = None
    period_end: str | None = None
    payment_due_date: str | None = None
    currency: str | None = None
    sales_total: Decimal | None = None
    settled_total: Decimal | None = None
    statement_net_payable: Decimal | None = None
    orders_count: int
    lines_count: int
    orders_promoted: int
    payout_transfer_id: str | None = None
    payout: SettlementPayoutInfo | None = None
    sales_vs_settled: Decimal | None = None
    sales_vs_settled_flag: bool
    settled_vs_statement: Decimal | None = None
    settled_vs_statement_flag: bool
    flags: list[str] = Field(default_factory=list)


class SettlementPayoutRollup(BaseModel):
    """One transfer against the statements it settled — the batch-payout check.

    `statements_net_total` is the summed declared net payable of the member
    statements; `variance` is `transfer_amount − statements_net_total`, ~0 when
    one payout exactly clears its batch of statements.
    """

    model_config = ConfigDict(from_attributes=True)

    channel: str
    transfer_id: str
    transfer_amount: Decimal | None = None
    transfer_date: str | None = None
    transfer_status: str | None = None
    statement_ids: list[str] = Field(default_factory=list)
    statements_count: int
    statements_net_total: Decimal | None = None
    variance: Decimal | None = None
    variance_flag: bool
    flags: list[str] = Field(default_factory=list)


class SettlementReconOut(BaseModel):
    """The Layer A read: per-statement rows plus the per-payout rollup."""

    model_config = ConfigDict(from_attributes=True)

    channel: str
    from_date: str | None = None
    to_date: str | None = None
    statements: list[SettlementStatementRecon]
    payouts: list[SettlementPayoutRollup]


# ── Invoices (settlement documents) + fees/VAT summary ────────────────────────
class AggregatorStatementOut(BaseModel):
    """One settlement statement for the Invoices screen.

    A statement is a marketplace's published settlement summary for a period. Some
    carry an archived invoice/CSV document (`has_invoice`), downloaded on demand
    through a short-lived signed URL — the row only reports whether one exists and
    its filename, never the key. Money fields are Decimals (strings on the wire),
    absent rather than 0 when the marketplace never declared them.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    channel: str
    statement_id: str
    period_start: str | None = None
    period_end: str | None = None
    payment_due_date: str | None = None
    currency: str | None = None
    gross_sales: Decimal | None = None
    total_fees: Decimal | None = None
    total_vat: Decimal | None = None
    net_payable: Decimal | None = None
    external_outlet_id: str | None = None
    has_invoice: bool = False
    invoice_original_filename: str | None = None
    invoice_fetched_at: datetime | None = None
    attachment_count: int = 0
    created_at: datetime | None = None


class AggregatorStatementList(BaseModel):
    """A page of statements, plus the unpaginated total for the filter."""

    items: list[AggregatorStatementOut]
    total: int


class AggregatorInvoiceUrl(BaseModel):
    """A short-lived signed download URL for one statement's archived invoice."""

    url: str
    filename: str | None = None
    content_type: str | None = None
    expires_seconds: int


class AggregatorFeesRow(BaseModel):
    """One channel's fee/VAT roll-up over the requested date range.

    Sourced from `aggregator_statement_line` bucketed by the provider's own
    line/fee vocabulary, over `line_date`. Every figure is a positive MAGNITUDE
    (providers disagree on the sign of a fee — noon books it positive, the rest
    negative), so `fees`/`vat` read as "what they charged". `fees` is the whole
    charge the marketplace took — commission and every other fee, together, no
    longer split — while `vat` is the tax the marketplace itemises on top of it.
    `effective_rate` is the full take: `(fees + vat) / gross_sales`, so it
    reflects everything deducted, not commission alone. `refunds` is the money
    that left the SALE (a customer refund / vendor-liability reversal) — NOT a
    marketplace fee, so it is kept out of `fees` and `effective_rate` and shown
    separately, because it too moves gross toward net (gross − fees − vat − refunds
    ≈ net_payable). `orders` counts the distinct settled orders contributing.
    """

    channel: str
    gross_sales: Decimal | None = None
    fees: Decimal | None = None
    vat: Decimal | None = None
    refunds: Decimal | None = None
    net_payable: Decimal | None = None
    orders: int = 0
    effective_rate: float | None = None


class AggregatorFeesSummaryOut(BaseModel):
    """The Fees & VAT read: per-channel rows plus one combined total."""

    from_date: str | None = None
    to_date: str | None = None
    by_channel: list[AggregatorFeesRow]
    totals: AggregatorFeesRow
