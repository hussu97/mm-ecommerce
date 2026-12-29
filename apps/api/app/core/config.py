from __future__ import annotations

import json
from typing import Annotated, Union

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Sentinel values that must NOT reach production
_DEV_DATABASE_URL = (
    "postgresql+asyncpg://mm_user:mm_password@localhost:5432/mm_ecommerce"
)
_DEV_SECRET_KEY = "change-me-in-production-use-a-long-random-string-here"

__all__ = [
    "Settings",
    "settings",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # ── App ──────────────────────────────────────────────────────────────────
    APP_ENV: str = "development"
    USE_SSL: bool = False

    # ── Database ─────────────────────────────────────────────────────────────
    DATABASE_URL: str = _DEV_DATABASE_URL
    #: SQLAlchemy baseline connections kept alive. Defaults match production
    #: before this was a setting (5). Compose sets the register lower (2) so
    #: the till does not sit on the same idle pool as the storefront.
    DATABASE_POOL_SIZE: int = 5
    #: Burst connections above the pool. 5 in production since the 2026-09-07
    #: reallocation (was 8): 3 overflow slots moved to the scheduler pool, which
    #: carries the real load (the aggregator/background loops), leaving the
    #: storefront request path at 5+5=10 — see the connection-budget note in
    #: database.py. Compose sets the register to 3. Secret-tunable (raise
    #: DATABASE_MAX_OVERFLOW) if the storefront ever needs the slots back.
    DATABASE_MAX_OVERFLOW: int = 5

    # ── Security ─────────────────────────────────────────────────────────────
    SECRET_KEY: str = _DEV_SECRET_KEY
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    PASSWORD_RESET_EXPIRE_MINUTES: int = 60

    # ── CORS ─────────────────────────────────────────────────────────────────
    CORS_ORIGINS: list[str] = ["http://localhost:3000", "http://localhost:3001"]
    ALLOWED_HOSTS: list[str] = ["*"]

    @field_validator("ALLOWED_HOSTS", mode="before")
    @classmethod
    def parse_allowed_hosts(cls, v: Union[str, list]) -> list[str]:
        if isinstance(v, str):
            try:
                return json.loads(v)
            except json.JSONDecodeError:
                return [h.strip() for h in v.split(",")]
        return v

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors(cls, v: Union[str, list]) -> list[str]:
        if isinstance(v, str):
            try:
                return json.loads(v)
            except json.JSONDecodeError:
                return [origin.strip() for origin in v.split(",")]
        return v

    # ── The register API ─────────────────────────────────────────────────────
    #: Hostnames the POS app answers to. Kept separate from ALLOWED_HOSTS so
    #: the storefront's host list and the terminal's cannot drift into each
    #: other: a bug that exposed the register on the public API host would
    #: otherwise be one careless edit away.
    #: `NoDecode` because pydantic-settings JSON-decodes a list field in the
    #: env source *before* any validator runs, so a plain
    #: "pos.example.com,localhost" would raise on boot rather than reach the
    #: parser below. The other list settings only survive because production
    #: happens to feed them JSON.
    POS_ALLOWED_HOSTS: Annotated[list[str], NoDecode] = ["*"]
    #: A native iPad app sends no Origin, so this is normally empty. It exists
    #: for a browser-based terminal or a local development console.
    POS_CORS_ORIGINS: Annotated[list[str], NoDecode] = []
    #: Once the register has its own hostname, refuse device tokens anywhere
    #: else. Off by default because turning it on before pos.* resolves would
    #: strand every terminal with nowhere to authenticate — the cutover has to
    #: be a deliberate flip after DNS is live, not a side effect of a deploy.
    POS_REQUIRE_POS_HOST: bool = False

    @field_validator("POS_ALLOWED_HOSTS", "POS_CORS_ORIGINS", mode="before")
    @classmethod
    def parse_pos_lists(cls, v: Union[str, list]) -> list[str]:
        if isinstance(v, str):
            if not v.strip():
                return []
            try:
                return json.loads(v)
            except json.JSONDecodeError:
                return [item.strip() for item in v.split(",") if item.strip()]
        return v

    # ── Stripe (card gateway) ─────────────────────────────────────────────────
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    STRIPE_PUBLISHABLE_KEY: str = ""

    # ── Ziina (card gateway) ─────────────────────────────────────────────────
    #
    # The second processor for card payments. Which of the two a given order
    # goes through is decided at runtime from the `payment_gateways` table, not
    # from here — see `payment_gateway_router`. These are only the credentials.
    #
    # **Production runs on Stripe.** Ziina exists so that a Stripe incident is a
    # row update rather than a deploy, and until it has been signed off it must
    # not take live traffic. Three independent things have to be true before it
    # can: the `payment_gateways` row is active (it ships inactive),
    # `ZIINA_ENABLED` is true (it defaults false, everywhere), and a key is
    # present. Any one of them false and the router will not pick it.
    #
    #: The master switch. Deliberately separate from the API key: keys turn up
    #: on a VM for all sorts of reasons and none of them is a decision to start
    #: charging real cards through a new processor.
    ZIINA_ENABLED: bool = False
    ZIINA_API_KEY: str = ""
    #: The secret we registered with `POST /webhook`. Ziina signs the raw body
    #: with it as a hex SHA-256 HMAC in `X-Hmac-Signature`. Without it the
    #: webhook endpoint refuses every push rather than trusting an unsigned one.
    ZIINA_WEBHOOK_SECRET: str = ""
    ZIINA_API_URL: str = "https://api-v2.ziina.com/api"
    #: Sends `test: true` on every payment intent, which takes test cards and
    #: charges nothing. The `payment_gateways` row can also ask for this
    #: per-gateway; either one turning it on is enough.
    ZIINA_TEST_MODE: bool = False
    ZIINA_TIMEOUT_SECONDS: int = 10

    # ── Paymob (card gateway) ────────────────────────────────────────────────
    #
    # The third processor for card payments (and Apple Pay). As with Ziina,
    # which gateway an order goes through is decided at runtime from the
    # `payment_gateways` table — see `payment_gateway_router`. These are only
    # the credentials.
    #
    # **Production runs on Stripe.** Paymob ships built and switched off, and
    # the same three locks hold it: the `payment_gateways` row is active (it
    # ships inactive), `PAYMOB_ENABLED` is true (it defaults false, everywhere),
    # and every credential below that the money path needs is present. Any one
    # of them false and the router will not pick it.
    #
    #: The master switch. Deliberately separate from the keys, for the same
    #: reason `ZIINA_ENABLED` is: keys turn up on a VM for all sorts of reasons
    #: and none of them is a decision to start charging real cards through a
    #: new processor.
    PAYMOB_ENABLED: bool = False
    #: A staged rollout. Comma-separated account emails; when set, Paymob is
    #: offered ONLY to a signed-in (non-guest) account on the list — and offered
    #: to them first, whatever the row's priority — and skipped for everyone
    #: else, who carry on through the next gateway as if Paymob were off. Empty
    #: means no restriction. It narrows selection only: webhooks, the signed
    #: return and the reconcile sweep settle a Paymob payment whoever made it.
    PAYMOB_ALLOWED_EMAILS: str = ""
    #: The API host (intentions, refunds, transaction reads).
    PAYMOB_API_URL: str = "https://uae.paymob.com"
    #: The hosted Unified Checkout page the customer is sent to.
    PAYMOB_CHECKOUT_URL: str = "https://uae.paymob.com/unifiedcheckout"
    #: Sent as `Authorization: Token …` to create intentions and refunds.
    PAYMOB_SECRET_KEY: str = ""
    #: Public; rides on the checkout URL alongside the intention's client secret.
    PAYMOB_PUBLIC_KEY: str = ""
    #: Exchanged at `POST /api/auth/tokens` for the Bearer token the
    #: transaction reads (inquiry, refund read-back) take. Not the secret key.
    PAYMOB_API_KEY: str = ""
    #: Paymob signs each processed callback (and the customer's redirect) as an
    #: HMAC-SHA512 over a fixed field list, passed as `?hmac=`. Without it the
    #: webhook endpoint refuses every push rather than trusting an unsigned one.
    PAYMOB_HMAC_SECRET: str = ""
    #: The card integration the hosted page offers. Test and live integration
    #: ids differ, and a callback from one this environment does not own is
    #: ignored — so this is also what tells a test payment from a live one.
    PAYMOB_CARD_INTEGRATION_ID: int = 0
    #: Optional. Zero means no Apple Pay through Paymob.
    PAYMOB_APPLE_PAY_INTEGRATION_ID: int = 0
    #: This API's public origin (e.g. https://api.meltingmomentscakes.com).
    #: Paymob is told per intention where to send the callback
    #: (`notification_url`) and where to bounce the customer (`redirection_url`),
    #: and both are built from this.
    PAYMOB_CALLBACK_BASE_URL: str = ""
    PAYMOB_TIMEOUT_SECONDS: int = 10
    #: How long the hosted page accepts a payment. Matches Stripe's 24h session
    #: and sits inside the 48h `expire_stale_checkouts` sweep.
    PAYMOB_CHECKOUT_EXPIRY_SECONDS: int = 86400

    # ── Resend (email) ────────────────────────────────────────────────────────
    RESEND_API_KEY: str = ""
    FROM_EMAIL: str = "noreply@meltingmomentscakes.com"

    # ── Google Cloud Storage (object storage) ────────────────────────────────
    # Public-read bucket serving product images at
    # https://storage.googleapis.com/{bucket}/{key}.
    GCS_IMAGE_BUCKET: str = "mm-product-images"
    # Private bucket (uniform access, public-access-prevention) for invoices and
    # other finance/data documents. Access is via ADC (the VM service account).
    GCS_INVOICE_BUCKET: str = "melting-moments-data"

    # ── Google Maps Geocoding (aggregator address enrichment) ───────────────
    #: Billing/quota project for OAuth calls made as the VM service account.
    #: Empty keeps address enrichment off; aggregator ingestion still succeeds.
    GOOGLE_GEOCODING_BILLING_PROJECT: str = ""
    GOOGLE_GEOCODING_TIMEOUT_SECONDS: float = 5.0

    # ── Tabby (BNPL) ─────────────────────────────────────────────────────────
    TABBY_API_KEY: str = ""
    TABBY_PUBLIC_KEY: str = ""
    TABBY_MERCHANT_CODE: str = ""

    # ── Tamara (BNPL) ────────────────────────────────────────────────────────
    TAMARA_API_KEY: str = ""
    TAMARA_API_URL: str = "https://api.tamara.co"

    # ── Lalamove (courier) ───────────────────────────────────────────────────
    #: Leave the key and secret empty to run without a courier: zones marked
    #: `lalamove` then behave exactly like third-party ones — priced the same,
    #: dispatched by hand — so a missing credential degrades to today's flow
    #: instead of stalling orders.
    LALAMOVE_API_KEY: str = ""
    LALAMOVE_API_SECRET: str = ""
    #: "production" or "sandbox". Sandbox has no working AE pricing engine and
    #: an unfunded wallet, so it is only useful against another market.
    LALAMOVE_ENV: str = "production"
    LALAMOVE_MARKET: str = "AE"
    #: Validated by Lalamove to be exactly this for the UAE.
    LALAMOVE_LANGUAGE: str = "en_AE"
    #: The default vehicle: 50 cm cube, 80 kg. Orders from a zone served by bike
    #: ask for Lalamove's bike first and fall back to this one; see
    #: `courier_service._book_lalamove`.
    LALAMOVE_SERVICE_TYPE: str = "CAR"
    #: Comma-separated `specialRequests`. Empty by design: `DOOR_TO_DOOR` was
    #: sent until Aug 2026 at a flat +5 AED per order, and the AED 5 buys a
    #: promise the driver already keeps in practice. Dropping it takes 5 AED off
    #: every Lalamove booking. Set it back here if that turns out to be wrong.
    LALAMOVE_SPECIAL_REQUESTS: str = ""
    #: Signing covers the path only, and it must match the path Lalamove is
    #: configured to POST to, byte for byte, or every webhook fails validation.
    LALAMOVE_WEBHOOK_PATH: str = "/api/v1/webhooks/lalamove"
    LALAMOVE_TIMEOUT_SECONDS: float = 8.0
    #: Checkout re-quotes on every pin move, so identical points inside this
    #: window reuse the last answer rather than spending the 100/min budget.
    LALAMOVE_QUOTE_CACHE_SECONDS: int = 120
    #: Cloudflare Turnstile, on signup and password reset. Empty disables the
    #: check entirely — see `turnstile_service` for why that is the deliberate
    #: default rather than a locked door.
    # ── Firebase phone verification ───────────────────────────────────────
    #: The Firebase/GCP project whose ID tokens we accept. **Not a secret** —
    #: it is in the browser bundle already — but it is the entire audience
    #: check, so a wrong value accepts tokens minted by somebody else's project.
    #: Empty disables phone verification rather than opening it.
    FIREBASE_PROJECT_ID: str = ""
    #: How long a phone proof stays reusable, in seconds. Firebase ID tokens
    #: refresh hourly and carry `auth_time` from the original sign-in, so
    #: without this a months-old session still presents as freshly verified.
    #: Zero disables the age check.
    FIREBASE_MAX_AUTH_AGE_SECONDS: int = 3600
    FIREBASE_TIMEOUT_SECONDS: float = 5.0
    #: How long a completed phone proof stays good for, in seconds. Separate
    #: from the token's own freshness: that is about replay, this is about not
    #: making a customer re-verify between saving an address and paying.
    #: 30 days by default.
    PHONE_VERIFICATION_TTL_SECONDS: int = 2592000

    TURNSTILE_SECRET_KEY: str = ""
    TURNSTILE_TIMEOUT_SECONDS: float = 5.0

    #: The storefront's on-demand purge (`storefront_cache`): after a committed
    #: write to the catalogue, a promo, CMS, blog or translations, the API POSTs
    #: the affected cache tags here and the web app calls `revalidateTag`. The
    #: full URL of the route, e.g. `https://meltingmomentscakes.com/api/revalidate`.
    #: Both halves or neither: empty skips the purge, and the storefront — which
    #: keys its longer TTL on having the same secret — stays on its one-minute one.
    STOREFRONT_REVALIDATE_URL: str = ""
    STOREFRONT_REVALIDATE_SECRET: str = ""

    #: The in-process loop that finishes what checkout starts — dispatch and its
    #: retries, arrivals to the register, driver tracking, the daily sales email,
    #: abandoned-checkout expiry. There is no queue in this stack, so this is the
    #: only thing that runs them. Turning it off stops all of that until someone
    #: acts by hand — useful for a maintenance window, dangerous as a default,
    #: which is why it is on. The register app never runs it.
    STOREFRONT_SCHEDULER_ENABLED: bool = True

    #: The once-a-day sales report email (`daily_sales_email`), sent after the
    #: last branch closes. It rides inside the storefront scheduler above but has
    #: its own switch so the report can be turned off without stopping dispatch.
    #: On by default in code; production sets it off (see docker-compose.prod.yml
    #: and the deploy workflow), so a normal deploy sends nothing until the
    #: `DAILY_SALES_EMAIL_ENABLED` secret is set to `true`. The manual
    #: "send report" endpoint is unaffected.
    DAILY_SALES_EMAIL_ENABLED: bool = True

    #: Abandoned-cart recovery email. Two kinds of abandonment, one reminder each:
    #: an online order left at `created` (checkout started, never paid), and a
    #: basket with a real email that never became an order. Sent once,
    #: `ABANDONED_CART_AFTER_MINUTES` after the last add, linking to the gateway's
    #: still-live hosted payment page when there is one and the storefront
    #: checkout otherwise. At most one per address per day; see
    #: `abandoned_checkout_service`. Rides in the storefront scheduler, own switch.
    #: The VAT ledger refresh loop (`vat_ledger`). Rebuilds the derived
    #: `vat_ledger_entries` cache — output VAT on sales and input VAT on fees,
    #: courier costs and raw goods, per legal entity — as a trailing window each
    #: hour (plus a one-time full backfill when the cache is empty). Rides in the
    #: storefront scheduler with its own switch; when off the loop never starts and
    #: the report shows the last computed values.
    VAT_LEDGER_REFRESH_ENABLED: bool = True
    #: How many trailing days each refresh tick recomputes, so a late-settling
    #: marketplace fee is absorbed once it lands. Wide enough for monthly-settling
    #: commissions.
    VAT_LEDGER_WINDOW_DAYS: int = 45

    ABANDONED_CART_EMAIL_ENABLED: bool = True
    #: How long after the customer last added to their basket to wait before the
    #: reminder — for an unpaid order, after it was written, since its basket was
    #: emptied then. Long enough that it reads as a nudge, not a race with the
    #: customer still paying.
    ABANDONED_CART_AFTER_MINUTES: int = 120
    #: Upper bound on an abandonment's age to still remind: past this a gateway
    #: session has usually expired, and a day-old basket is not a nudge any more.
    #: Kept under Stripe's ~24h expiry.
    ABANDONED_CART_MAX_AGE_HOURS: int = 23
    #: How often the sweep looks for newly-abandoned carts. `0` disables the loop.
    ABANDONED_CART_SWEEP_MINUTES: int = 15

    # ── noon Send / Rider-on-Demand (courier) ────────────────────────────────
    #: Same contract as Lalamove above: an empty key means a `noon_send` zone
    #: prices and sells exactly as it does today and simply dispatches through
    #: Lalamove instead, so a missing credential is a fallback, not an outage.
    NOON_SEND_API_KEY: str = ""
    #: "production" or "staging". Which fleet a task is created against, and so
    #: whether a real rider is dispatched at all: a staging task is created,
    #: tracked and cancelled for real, and collected by nobody.
    #:
    #: This defaulted to `staging` while the integration was proved, with a
    #: named allow-list deciding who was routed there. Both are gone — every
    #: order in a `noon_send` zone goes to noon Send, so the value here is now
    #: the only thing standing between a customer's cake and a real rider.
    #: `NOON_SEND_API_KEY` must be the matching key for whichever it names.
    NOON_SEND_ENV: str = "production"
    #: Whether an incoming noon Send webhook must present the key we configured.
    #:
    #: Off, because turning it on blind is the failure it is meant to prevent.
    #: noon Send does not sign requests and their staging side sends a key no
    #: screen of ours produced, so enforcing a match once dropped every status
    #: update for the trial — `assigned` and `picked_up` both arrived and both
    #: were discarded. Until the fingerprint they send matches the fingerprint
    #: we hold (both are recorded on every `webhook_logs` row for exactly this
    #: comparison), refusing on a mismatch loses live deliveries.
    #:
    #: Compare the two in `webhook_logs`, then set this to `true`. Verified
    #: 2026-09-07: the fingerprint noon sends matches the key we hold
    #: (len=43, ve-6…dwBA), so enforcement is now on by default.
    NOON_SEND_ENFORCE_WEBHOOK_KEY: bool = True
    #: Sent on every call. `en-ae` or `en-sa`; only the UAE fleet concerns us.
    NOON_SEND_LOCALE: str = "en-ae"
    #: `noon_food` or `nownow` — which side of noon owns the pickup point.
    NOON_SEND_CLIENT_CODE: str = "noon_food"
    #: Their hard cap on pickup-to-drop-off distance, and the belt to the zone
    #: map's braces: a task that would be rejected is never sent.
    #:
    #: Must not be tighter than the circle `Sharjah Central` is drawn to, or the
    #: outer ring of that zone is refused by us before noon Send ever sees it and
    #: falls back to Lalamove — invisibly, and on exactly the addresses the zone
    #: exists to serve. It was 15000 against a 20 km zone for one release, which
    #: silently excluded Al Zahia and University City. `test_noon_send_service`
    #: now ties the two together. `GET /public/v1/configurations` reports the
    #: real per-partner limit if commercial ever raise ours.
    NOON_SEND_MAX_DISTANCE_M: int = 20000
    #: Straight-line to road-distance multiplier, fitted across the sixteen
    #: Sharjah areas the Lalamove rate card was measured over. Only used to
    #: estimate what a run costs us — noon Send has no quotation API, so this is
    #: the only cost figure that will ever exist for one of their tasks.
    NOON_SEND_DETOUR_FACTOR: float = 1.49

    # ── routing ───────────────────────────────────────────────────────────────
    #
    #: Mapbox Directions, for "how far is the driver from the kitchen" — the one
    #: question the counter asks that neither courier answers.
    #:
    #: Optional by design. Without it `driver_proximity` falls back to the
    #: straight-line estimate above, which is the behaviour that shipped first
    #: and is still correct to within a detour factor. A missing token must cost
    #: precision, never a blank screen or a failed webhook.
    #:
    #: A `pk.` public token: the Directions API needs no scope, and any secret
    #: scope would make this an `sk.` token with a much larger blast radius.
    #: Deliberately **not** URL-restricted — Mapbox enforces those on the HTTP
    #: `Referer` header, which a server request does not send, so a restricted
    #: token would reject every call we make with an error that reads like a bad
    #: key. It is a server secret and never reaches a browser.
    MAPBOX_ACCESS_TOKEN: str = ""
    #: Seconds between route refreshes for one delivery.
    #:
    #: noon Send pushes a position every 15-30 seconds and the sweep ticks every
    #: minute, so without a floor a single order could ask Mapbox four times a
    #: minute to re-answer a question whose answer has not changed. A driver does
    #: not cross a meaningful amount of Sharjah in sixty seconds.
    MAPBOX_MIN_ROUTE_INTERVAL_S: int = 60
    #: How long to wait on Mapbox before giving up and using the estimate.
    #:
    #: Short: this runs inside the batch sweep, which has cakes waiting on it.
    MAPBOX_TIMEOUT_S: float = 5.0
    #: The published rate card, which has a vehicle tier. AED 12 on a bike is
    #: what makes this courier worth having — on a bike they beat Lalamove at
    #: every distance in range; in the bulky car product at AED 25 they lose at
    #: every distance in range. Standard cakes go by bike.
    NOON_SEND_BASE: float = 12.0
    NOON_SEND_BULKY_BASE: float = 25.0
    #: Added across all bands during 12:00–15:00 and 19:00–22:00 Dubai time.
    NOON_SEND_SURGE_AED: float = 1.0
    #: A flat per-order add-on for noon Send's customer SMS, an extra service they
    #: bill on top of the carriage rate card. It is a real cost of every noon Send
    #: run, so it is folded into the cost the live noon-vs-Slider-bike comparison
    #: ranks on (Slider carries no such fee) and into the recorded margin figure —
    #: never into the customer's delivery fee, which is polygon-level.
    NOON_SEND_SMS_AED: float = 0.50
    #: The key noon Send presents on the status and tracking webhooks. They have
    #: no request signing, so this shared secret is the only thing separating a
    #: real status update from anyone who guesses the URL.
    NOON_SEND_WEBHOOK_API_KEY: str = ""
    NOON_SEND_TIMEOUT_SECONDS: float = 8.0

    # ── GrubOps (GrubTech aggregator console) ─────────────────────────────────
    #: Mirrors "mark out of stock" from the terminal onto the aggregators, so
    #: that a counter that has run out of pistachio says so once instead of
    #: twice. One way only: this app is the source of truth and GrubOps is told.
    #:
    #: Off by default and meant to stay off until the item map has been seeded
    #: and approved — a sync with a half-built map would take the wrong things
    #: off Talabat. See `services/grubops_reconcile.py`.
    GRUBOPS_SYNC_ENABLED: bool = False
    #: GrubTech publish no partner API, so the integration signs in as a console
    #: user against their Cognito pool. A real login, with a real password, and
    #: the reason the whole feature sits behind one provider and one flag.
    GRUBOPS_USERNAME: str = ""
    GRUBOPS_PASSWORD: str = ""
    #: The account's own identifiers. Defaulted to this shop's rather than left
    #: blank because they are not secret, they are stable, and a missing one is
    #: a silent no-op that takes an afternoon to find.
    GRUBOPS_PARTNER_ID: str = "6922fe267f5b1c6d208c634f"
    #: The GrubOps 2.0 **console** app client (pool eu-west-2_Lp8Eb8HmS) — not the
    #: integration client `2d8lmtmc…` (pool eu-west-2_CKectL0Mu) we used first.
    #: Same user, same USER_PASSWORD_AUTH, same `permissionValues: ALL` — but
    #: `order-management/order-force-complete` authorises on the token's `aud` and
    #: 403s ("Force completed unsuccessful") every client but the console's. The
    #: console client is a superset — verified serving every read the sync makes
    #: (orders, locations, catalogue, availability) — so the whole sync uses it.
    #: Do not "tidy" this back to the integration client; see
    #: docs/integrators-and-aggregators.md.
    GRUBOPS_COGNITO_CLIENT_ID: str = "75n3em3l16kvhnf6c512680vm9"
    GRUBOPS_COGNITO_REGION: str = "eu-west-2"
    GRUBOPS_API_BASE: str = "https://internal-api.grubtech.io"
    #: The catalogue lives on a different host from the availability service.
    #: `serving-brands` and the menu listing answer here; the availability
    #: writes answer on `GRUBOPS_API_BASE`. Two bases rather than one because
    #: GrubTech split them, not because we wanted the choice.
    GRUBOPS_CATALOG_API_BASE: str = "https://api-grubone.grubtech.io"
    #: Stamped on every availability record we write, and deliberately the same
    #: string their own console stamps — it is the GrubOps app name, and every
    #: record on the account already carries it.
    #:
    #: The alternative was a marker of our own, which would have made our writes
    #: identifiable. It also would have made them *different*: a source nothing
    #: else in their system produces, on a private API with no contract, sitting
    #: in a field their UI renders. Blending in is the smaller risk, and nothing
    #: here needed the marker — the reconcile loop takes desired state from our
    #: database and never from theirs, so it cannot mistake their writes for
    #: ours whatever they are labelled.
    GRUBOPS_SOURCE: str = "grubOps 2.0"
    GRUBOPS_TIMEOUT_SECONDS: float = 8.0
    #: How often the reconcile loop recomputes. Availability changes are
    #: human-paced, and a shorter tick would only spend somebody else's quota.
    GRUBOPS_RECONCILE_TICK_SECONDS: int = 120

    # ── Direct-portal availability (non-Foodics branches: DSO) ────────────────
    #: The GrubOps reconcile's twin for a branch with no Foodics behind it: its
    #: Careem / noon / Keeta outlets are written portal by portal, so MM's
    #: availability there (`branch_products` / `branch_modifier_options`) is
    #: pushed to each portal directly, diffed against the portal's ACTUAL state.
    #: Off by default. On, it reads every portal and logs the plan each tick.
    #: See `services/aggregators/portal_availability.py`.
    PORTAL_AVAILABILITY_RECONCILE_ENABLED: bool = False
    #: Comma-separated channels allowed to WRITE (`careem,noon,keeta`). Empty =
    #: dry run everywhere, which is how it ships. Careem *options* (sizes) take
    #: their own token, `careem:options` (a separate write, verified live
    #: 2026-12-16), so they can be held back on their own.
    PORTAL_AVAILABILITY_LIVE_CHANNELS: str = ""
    #: `both` pushes MM's answer either way; `off_only` only ever takes things
    #: off sale, for while a branch's MM availability is not yet trusted to put
    #: things back on.
    PORTAL_AVAILABILITY_DIRECTION: str = "both"
    #: Ten minutes, not two: Careem has no bulk read, so a tick walks every
    #: product's size groups one call at a time.
    PORTAL_AVAILABILITY_RECONCILE_TICK_SECONDS: int = 600

    # ── GrubOps orders (aggregator order ingest) ──────────────────────────────
    #: The other direction from the OOS sync: pull Talabat/Noon/Careem/Deliveroo/
    #: Keeta orders out of GrubOps and land them in `orders` as `source=aggregator`.
    #: Off until the ingest has been watched once in production — a wrong branch
    #: map or a bad status mapping writes into the book of record. See
    #: `services/grubops_orders.py`. Reuses the OOS credentials and token cache.
    GRUBOPS_ORDERS_ENABLED: bool = False
    #: Orders answer on the console host, which is a third GrubTech host distinct
    #: from the availability (`GRUBOPS_API_BASE`) and catalogue
    #: (`GRUBOPS_CATALOG_API_BASE`) ones. Their split, not ours.
    GRUBOPS_ORDERS_API_BASE: str = "https://api-grubops.grubtech.io"
    #: How often the ingest loop polls. Orders are time-sensitive to a customer
    #: waiting on a cake, so this is far shorter than the availability tick; the
    #: cheap `getOrderCount` probe keeps an unchanged tick close to free.
    GRUBOPS_ORDERS_TICK_SECONDS: int = 60
    #: How long an aggregator order sits at `packed` before the ingest loop closes
    #: it to `delivered` itself. The aggregator gives us no on-the-way or delivered
    #: signal once its rider is called (Foodics dispatch), so from our side the order
    #: is done a few minutes later; this is that few minutes. Resolved at the poll
    #: tick, so the effective delay is this rounded up to the next tick. The same
    #: `packed -> delivered` move also fires the Foodics **Close** (see below).
    AGG_AUTO_CLOSE_SECONDS: int = 300

    # ── Foodics (aggregator order write-back, via the console) ────────────────
    #: MM drives the aggregator order forward through **Foodics** — the POS behind
    #: GrubTech — rather than through GrubOps's blunt force-* overrides. When the
    #: shop presses Packed we *dispatch* the Foodics order (its "ready to deliver",
    #: which GrubTech cascades to the aggregator rider via the normal flow,
    #: verified 2026-08-25 on Noon order 4961); five minutes later the auto-close
    #: move *finalises* it (delivery_status=delivered); a cancel *declines* it.
    #: Reads still come from the GrubOps ingest loop, which is where we learn each
    #: order's Foodics id.
    #:
    #: **This is the console integration, not the Foodics developer/OAuth API.** We
    #: sign in as the business the way `console.foodics.com` does and call its
    #: private `core-api` — the same approach as the GrubOps provider. Auth is a
    #: session cookie + CSRF token the provider obtains at runtime by logging in
    #: with the account number + email + password below, presenting as Chrome in
    #: the UAE the way a person at the console does.
    #:
    #: Off by default: a bad login or status mapping would drive real orders.
    #: Independent of `GRUBOPS_ORDERS_ENABLED` (ingest) so the read side can run
    #: without the write side.
    FOODICS_ORDER_PUSH_ENABLED: bool = False
    FOODICS_CONSOLE_BASE: str = "https://console.foodics.com"
    #: The account (business reference) + owner login the console signs in with.
    #: Not secret in themselves; the password is.
    FOODICS_ACCOUNT_NUMBER: str = "862261"
    FOODICS_EMAIL: str = ""
    FOODICS_PASSWORD: str = ""
    FOODICS_TIMEOUT_SECONDS: float = 8.0

    # ── Aggregator ingestion (Careem/Deliveroo/Talabat/Noon/Keeta) ────────────
    #: The hourly sales sweep and daily finance/reconciliation sweep that mirror
    #: each marketplace's own ledger into `aggregator_*` and reconcile it against
    #: MM orders. Off until a session has been bootstrapped and the ingest
    #: watched once — a wrong outlet map writes nonsense into the reconciliation.
    #: Storefront only, like the GrubOps loops; the register never runs it.
    AGGREGATOR_INGEST_ENABLED: bool = False
    #: Fernet key that encrypts the derived session blobs (cookies, tokens, the
    #: captured header fingerprint) at rest in `aggregator_session`. Empty means
    #: no session can be stored or read — the ingest stays inert rather than
    #: holding a marketplace's credentials in plaintext. Generate with
    #: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
    AGGREGATOR_CONFIG_ENCRYPTION_KEY: str = ""
    #: Bearer the bootstrap/warmer worker presents to `POST /aggregators/session`
    #: when it pushes a freshly captured session in. The one write path into
    #: `aggregator_session`, so an empty token closes it.
    AGGREGATOR_SESSION_PUSH_TOKEN: str = ""
    #: The hour (Asia/Dubai, 0–23) of the once-daily pass that mirrors sales +
    #: finance and runs reconciliation/promotion for every aggregator in one go.
    #: Wall-clock anchored so a redeploy cannot shift it; a slot missed while the
    #: process was down is caught up on next boot. 23:00 keeps the pull after the
    #: trading day has closed and off the marketplaces' busy hours.
    AGGREGATOR_RUN_HOUR_DXB: int = 23
    #: The daily pass's window, in whole Dubai calendar days ending at the start of
    #: today — so 1 means "yesterday's date" exactly (sales, statements and
    #: payments for yesterday), and consecutive days tile with no gap or overlap.
    #: The finance discovery widens this per marketplace where settlement is not
    #: daily (see AGGREGATOR_NOON_PUBLICATION_LOOKBACK_DAYS), and promotion reaches
    #: back further still (AGGREGATOR_PROMOTE_LOOKBACK_DAYS) to link late statements
    #: to the orders they settle. Writes are idempotent, so widen this freely.
    AGGREGATOR_LOOKBACK_DAYS: int = 1
    #: How far back promotion (and the mm-order / statement-line linkage it fills)
    #: reaches, SEPARATE from the sales lookback. Settlement statements post days
    #: to weeks after the sale, and a statement line can only link to its MM order
    #: once that order has been promoted — so promotion must cover at least the
    #: statement publication window, not just the 1-day sales window, or the
    #: payout→statement→line→order→mm chain never closes for anything older than a
    #: day. Idempotent, so a wider window only re-touches rows. 30 days comfortably
    #: covers every marketplace's settlement cadence.
    AGGREGATOR_PROMOTE_LOOKBACK_DAYS: int = 30
    #: On a GrubOps branch (Barsha/Sharjah) the GrubOps/Foodics order is the source
    #: of truth and promotion must only ever LINK to it — never file a competing
    #: standalone. But the two ingests race: promotion can run before GrubOps has
    #: created the order, or before the shared short code (`display_ref`) has landed
    #: to converge on. Building a standalone in that window is exactly how a Barsha
    #: Noon order ended up filed twice. So on a GrubOps branch with no GrubOps order
    #: yet found, promotion DEFERS (skips, retries next tick) for this many hours,
    #: giving GrubOps time to ingest and `display_ref` time to arrive. Only past the
    #: grace — GrubOps genuinely never took the order — does promotion file a
    #: standalone as recovery (and log it). Aggregator-only branches (DSO/Karama)
    #: are unaffected: they have no GrubOps writer to collide with.
    AGGREGATOR_GRUBOPS_ADOPT_GRACE_HOURS: int = 12
    #: Trigger-based re-auth. When an ingest pass needs a channel's data but its
    #: session is dead/expired, it flags the session (the signal the worker's
    #: `serve-reauth` daemon watches) and WAITS this many seconds for the daemon
    #: to drive a headed re-login and push a fresh session, then RETRIES — instead
    #: of silently skipping the channel until the once-a-day warm. The API cannot
    #: re-login itself (no headed Chrome); the daemon does, and this is how the
    #: request path waits on it. A headed re-login is ~60-120s, so the default
    #: leaves room for one. 0 disables the wait (flag-and-skip, the old behaviour).
    AGGREGATOR_REAUTH_WAIT_SECONDS: int = 360
    #: How often the waiting ingest pass re-checks whether the daemon has brought
    #: the session back live.
    AGGREGATOR_REAUTH_POLL_SECONDS: float = 5.0
    #: Noon publishes wallet statements ~weekly, so its finance discovery widens
    #: the shared 1-day lookback to at least one publish cycle (else a nightly
    #: finance pass almost always lands on a day with no statement publication and
    #: looks empty). Marketplace-cadence knob, not a per-run dial.
    AGGREGATOR_NOON_PUBLICATION_LOOKBACK_DAYS: int = 14
    #: The rolling sales-only refresh cadence, in minutes. SEPARATE from the daily
    #: pass: it re-scrapes only sales (not finance) over a short rolling window and
    #: re-promotes, so values that settle AFTER an order is first seen (a Talabat
    #: commission landing hours later) are picked up within the hour rather than at
    #: the nightly run. Shares the daily pass's sales advisory lock. 0 disables it.
    #:
    #: Re-enabled at 60 after the 2026-08-30 incident once its cause was fixed: the
    #: sweep used to hold a DB connection idle-in-transaction across the up-to-360s
    #: per-channel reauth wait, so a dead Careem session pinned connections each
    #: tick and exhausted the pool, taking the API down. `_sweep_channel` /
    #: `_run_range_channel` now COMMIT (or roll back) before every `_await_reauth`,
    #: releasing the connection for the wait. See rolling-sales-refresh-pool-deadlock.
    AGGREGATOR_SALES_REFRESH_MINUTES: int = 60
    #: The rolling refresh's window, in hours back from now. 36 covers all of
    #: yesterday plus today across the Dubai/UTC offset, so a late-settling value on
    #: a late-yesterday order is still in range. Idempotent upserts, so widen freely.
    AGGREGATOR_SALES_ROLLING_HOURS: int = 36
    #: Standing multi-day coverage backfill. The daily pass looks back only
    #: `AGGREGATOR_LOOKBACK_DAYS` and the rolling refresh only
    #: `AGGREGATOR_SALES_ROLLING_HOURS`, so an outage longer than either window
    #: leaves the business dates it spanned permanently uncovered — they age out of
    #: every window before a headed re-login recovers the session, and the nightly
    #: pass never looks back far enough to re-pull them. That is the recurring
    #: "2-3 aggregator orders short vs the portal" hole (Careem sat dead
    #: 2026-09-02..04; Keeta since 09-01). This pass re-pulls any still-uncovered
    #: date in the last N days once the session is live again, turning a long outage
    #: into a delay instead of a loss. Idempotent; SALES only. `0` disables it.
    AGGREGATOR_COVERAGE_BACKFILL_DAYS: int = 7
    #: How often the coverage backfill checks for gaps. The gap query is cheap and
    #: the re-pull is idempotent, so hourly is ample. `0` disables it — the safety
    #: valve for this autonomous re-scrape.
    AGGREGATOR_COVERAGE_BACKFILL_MINUTES: int = 60
    #: Safety net for orders stranded in `out_for_delivery`. The `delivered` rung
    #: for an aggregator order comes ONLY from the channel scrape (the GrubOps live
    #: push stops at `out_for_delivery` — GrubTech emits no delivered signal); so if
    #: the scrape never carries the order — e.g. Talabat's Report Builder export
    #: silently dropped a contiguous block of real orders (2026-09-17) — the order
    #: sits `out_for_delivery` forever with no self-heal. This sweep books any
    #: aggregator order that has been `out_for_delivery` longer than N hours to
    #: `delivered` through the same lifecycle door the scrape uses. 8h is well past
    #: any real delivery (they complete in 1-2h), so a still-open order that old was
    #: delivered and never carried. `0` disables it. A channel that later scrapes a
    #: `cancelled` for such an order cannot walk it back (delivered→cancelled is not
    #: in `VALID_TRANSITIONS`), but a post-dispatch cancellation is vanishingly rare.
    AGGREGATOR_AUTODELIVER_STALE_HOURS: int = 8
    AGGREGATOR_TIMEOUT_SECONDS: float = 20.0
    #: Ceiling on outbound calls to each marketplace. PerimeterX/Akamai score
    #: bursts; the sales sweep is hourly so 1 req/s is ample. 0 disables it.
    AGGREGATOR_REQUESTS_PER_SECOND: float = 1.0

    # ── Catalog & hours sync (menu/hours push to the aggregators + Foodics) ────
    #: The other direction from the ingest: manage the catalogue and branch
    #: hours/holidays ONCE in MM and reconcile them out to each marketplace —
    #: menu via the Foodics `Grubtech` group + price tag for the two integrated
    #: branches (Sharjah, Barsha) and via each portal's own tool for the
    #: non-Foodics outlets (Al Karama, Silicon Oasis); hours per portal for every
    #: outlet (Foodics never carries aggregator hours). See
    #: `services/aggregators/catalog_sync.py` and
    #: `docs/integrators-and-aggregators.md`.
    #:
    #: TWO flags, both off by default, because the read side and the write side
    #: carry very different risk:
    #:
    #: `CATALOG_SYNC_READ_ENABLED` gates the read/diff: fetching each integrator's
    #: live menu + hours and computing the drift against MM. Read-only against the
    #: portals, but it still opens marketplace sessions and spends the headed
    #: worker's quota, so it stays off until watched once. With it off, the drift
    #: report serves the last stored snapshot and the refresh endpoints 503.
    CATALOG_SYNC_READ_ENABLED: bool = False
    #: `CATALOG_SYNC_ENABLED` is the master gate for every WRITE — the Foodics
    #: group/price-tag edits, the per-portal menu edits, and the hours/holiday
    #: fan-out. Off means the push endpoints 503 and the sync service refuses to
    #: mutate anything; a wrong map or a bad diff would otherwise change a live
    #: menu or close a branch on a marketplace. Even with it ON, writes default
    #: to **dry-run** (`plan_push` always; `create_menu_item` / `hours_writers`
    #: unless the caller passes `dry_run=False`).
    CATALOG_SYNC_ENABLED: bool = False
    #: Enrich direct-Talabat orders with real per-line prices from the marketplace
    #: order detail. The Report Builder CSV (the sales-sweep source) omits per-line
    #: money, so a MULTI-item Talabat order lands with every line at 0 while the
    #: header total is right — losing per-line/product attribution. When on, the
    #: sales sweep fetches `ListOrders` (for the exact placed timestamp) then
    #: `GetOrderDetails` for each unpriced order and overlays the true prices,
    #: guarded by a reconciliation to the order total. Read-only against the portal
    #: and fail-soft (any error keeps the CSV line), but it adds per-order GraphQL
    #: calls to the sweep, so it can be switched off without a revert. Foodics
    #: branches (Sharjah/Barsha) are unaffected in practice — their lines are
    #: rebuilt from the GrubOps push — so this effectively only touches Al Karama.
    TALABAT_ORDER_DETAIL_ENRICH: bool = True
    #: Read the Talabat **return PIN** for orders cancelled after the rider
    #: collected them: on demand when the GrubOps cancellation lands, and on the
    #: hourly sales refresh for any row the CSV says went out and never arrived
    #: (`marketplace_returns`). Read-only, a handful of calls a week, fail-soft —
    #: switchable off without a revert.
    TALABAT_RETURN_PIN_ENABLED: bool = True
    #: Take the **hours** fan-out live independently of the broader catalog write.
    #: `CATALOG_SYNC_ENABLED` stays the master gate (the writers refuse when it is
    #: off), but even with it on the hours push stays **dry-run** — it logs and
    #: persists the payload it would send and mutates no portal — until this is
    #: also true. That split lets the weekly hours mirror go live on its own,
    #: without also enabling menu/price writes, and lets us dry-run first on the
    #: VM (enumerate every branch/channel payload), audit it, then flip. It sets
    #: `dry_run = not BRANCH_HOURS_SYNC_LIVE` for `branch_hours_sync`'s fan-out and
    #: is echoed to the headed worker's Keeta hours job the same way.
    BRANCH_HOURS_SYNC_LIVE: bool = False
    #: Aggregator price policy (audit finding): the Foodics `Grubtech` price-tag
    #: price MUST equal the product's own price — a reprice updates both in
    #: lockstep. When true the diff flags any price-tag ≠ product price as a
    #: drift to reconcile (no seasonal-uplift exceptions). Kept as a dial so the
    #: policy is one edit, not scattered through the diff.
    CATALOG_SYNC_ENFORCE_PRICE_PARITY: bool = True
    #: Cadence (minutes) of the autonomous catalog-sync sweep — the unattended
    #: read → mapping-propose → drift pass, mirroring the rolling sales refresh.
    #: `<= 0` disables it (the default), so the feature is opt-in even once reads
    #: are on. The sweep is still separately gated: it no-ops unless
    #: `CATALOG_SYNC_READ_ENABLED`, and only approves mappings when
    #: `CATALOG_SYNC_ENABLED`. Runs on the leader API slot only.
    CATALOG_SYNC_SWEEP_MINUTES: int = 0

    # ── Slider (courier) ──────────────────────────────────────────────────────
    #: The third courier, and the same contract as the other two: an empty key
    #: means a `slider` zone prices and sells exactly as it does today and
    #: dispatches through somebody else, so a missing credential is a fallback
    #: rather than an outage.
    #:
    #: Slider is here for dispatch accuracy rather than for price. Across the
    #: Ajman, Dubai and Umm al-Quwain zones its car costs about AED 0.94 an
    #: order more than Lalamove; Ajman alone is cheaper on every measured area,
    #: because Lalamove's 17 AED base is high and Ajman is close.
    #:
    #: Sent as `X-Slider-Key`. A Bearer token is ignored by their API. Swap it
    #: and `SLIDER_ACCOUNT_ID` together — the production account is not the
    #: sandbox one they were proved against.
    SLIDER_API_KEY: str = ""
    #: The account the deliveries are booked against. Sent in the request
    #: **body** as `account_id` — an `X-Account-Id` header is ignored.
    SLIDER_ACCOUNT_ID: str = ""
    #: The one host is `slider_provider.BASE_URL`
    #: (`https://api.slider-app.com/v1`), confirmed live on 2026-08-21. The
    #: sandbox and the `SLIDER_ENV` override were removed when the pilot moved to
    #: production; a moved hostname is now a code change and a deploy.
    SLIDER_TIMEOUT_SECONDS: float = 8.0
    #: The vehicle rule, and the whole of it: **a bike may not cross an emirate
    #: boundary**, so from the Sharjah kitchen the bike tier is usable inside
    #: Sharjah and only there. Both conditions, not just distance — same emirate
    #: as the pickup *and* no more than this many **road** kilometres.
    #:
    #: ⚠️ This contradicts what Slider's API says. `/deliveries/fare` returned
    #: `bike: is_available: true` for Sharjah→Ajman at 12 km and for nine
    #: Sharjah→Dubai routes out to 34.4 km. Either they do allow cross-emirate
    #: bikes, or their API is offering a vehicle they cannot dispatch. Until
    #: somebody at Slider answers that in writing, we assume the stricter
    #: reading — it is worth roughly AED 5 an order across Ajman and Dubai, and
    #: the wrong guess in this direction costs money while the wrong guess in
    #: the other strands a cake.
    #:
    #: Road kilometres. Never compare this against a straight-line figure: the
    #: fare survey measured the real ratio at 1.44 mean, so 35 road km is about
    #: 24 km crow-flies.
    SLIDER_BIKE_MAX_KM: float = 35.0
    #: Straight-line to road-distance multiplier, measured across the 97 areas
    #: of the Slider fare survey: 1.44 mean, 1.24 median. Used only when Slider
    #: has not told us a distance themselves — their fare response carries the
    #: road distance they bill against, and that is always preferred.
    SLIDER_DETOUR_FACTOR: float = 1.44
    #: The static token Slider presents on the production webhook, and the
    #: header they present it in. They do not sign requests, so this pair is the
    #: entire check — which is why it is enforced here rather than merely
    #: recorded. (Like `NOON_SEND_ENFORCE_WEBHOOK_KEY`, now enforced in
    #: production once the noon fingerprints were verified to match.)
    #:
    #: Both halves matter. A token with no header name may not be sent at all,
    #: or may arrive in a header nobody is reading.
    SLIDER_WEBHOOK_TOKEN: str = ""
    SLIDER_WEBHOOK_HEADER: str = "X-Slider-Token"

    # ── Apple Push (the POS registers) ────────────────────────────────────────
    #: The APNs auth key, as `.p8` PEM. Team-scoped and account-wide: one key
    #: serves every app in the Apple team and both the sandbox and production
    #: hosts, and Apple caps an account at two — so this is the same key the
    #: other apps use, not a new one.
    #:
    #: Written by the deploy workflow as a single line with literal `\n`,
    #: because a multi-line GitHub secret does not survive a `printf` into
    #: `.env`. The provider puts the newlines back.
    #:
    #: Empty means no push at all: orders still arrive and the register still
    #: shows them when it polls, so a missing key is a quieter shop, not a
    #: broken one.
    APNS_KEY_P8: str = ""
    #: The ten-character Key ID shown next to the key in the Apple portal.
    APNS_KEY_ID: str = ""
    #: The Apple Team ID. This is the `OU` of a signing certificate, not the
    #: ten characters in a certificate's common name.
    APNS_TEAM_ID: str = ""
    #: Sound file bundled in the app, played for a new order. The repeating
    #: alarm is the app's own doing — iOS will not loop a notification sound.
    APNS_ORDER_SOUND: str = "new-order.caf"
    APNS_TIMEOUT_SECONDS: float = 10.0

    # ── Frontend URLs (email templates & CORS) ────────────────────────────────
    WEB_URL: str = "http://localhost:3000"
    ADMIN_URL: str = "http://localhost:3001"

    # ── Log retention ─────────────────────────────────────────────────────────
    #: How long `webhook_logs`, `email_logs` and `webhook_events` are kept.
    #:
    #: These are debugging output, and the question they answer — "did this
    #: arrive, did that send" — is asked within hours. `webhook_logs` is also
    #: the fastest-growing table in the database by an order of magnitude: noon
    #: Send push a rider position every 15-30 seconds per live task, and every
    #: one is stored at full payload. The bound is what makes that affordable.
    #: Swept hourly by `app/services/log_retention.py`.
    LOG_RETENTION_DAYS: int = 7
    #: How long `audit_logs` is kept, and deliberately far longer.
    #:
    #: Different in kind from the three above: not debugging output but the
    #: record of who changed what, wanted precisely when somebody disputes a
    #: change weeks after it happened. Seven days would mean a question raised a
    #: fortnight later has no answer.
    AUDIT_RETENTION_DAYS: int = 90

    # ── Backups ───────────────────────────────────────────────────────────────
    BACKUP_GCS_BUCKET: str = ""

    # ── Redis (optional — leave empty to disable caching) ────────────────────
    REDIS_URL: str = ""

    # ── Umami Cloud analytics (optional — leave empty to disable) ────────────
    UMAMI_API_KEY: str = ""
    UMAMI_WEBSITE_ID: str = ""

    # ── Sentry (optional — leave empty to disable error tracking) ────────────
    SENTRY_DSN: str = ""
    SENTRY_ENVIRONMENT: str = "development"
    SENTRY_TRACES_SAMPLE_RATE: float = 0.02

    # ── Production guard ──────────────────────────────────────────────────────
    @model_validator(mode="after")
    def validate_production_secrets(self) -> "Settings":
        """Fail fast on startup if any required secret is missing in production."""
        if self.APP_ENV != "production":
            return self

        errors: list[str] = []

        # Core — app cannot function without these
        if self.DATABASE_URL == _DEV_DATABASE_URL:
            errors.append(
                "DATABASE_URL is still the dev default — set a real production URL"
            )
        if self.SECRET_KEY == _DEV_SECRET_KEY:
            errors.append(
                "SECRET_KEY is still the placeholder — generate one with: "
                "openssl rand -hex 32"
            )

        # Host and origin allow-lists must be explicit in production. Both
        # default to a wildcard/empty that is right for development and unsafe in
        # production: `ALLOWED_HOSTS=["*"]` turns off the Host check that stops
        # DNS-rebinding and Host-header poisoning, and `CORS_ORIGINS=""` parses to
        # `[""]`, a bogus origin that credentialled CORS must never carry. Fail on
        # boot — while the previous container still serves — rather than come up
        # wide open.
        real_hosts = [h for h in self.ALLOWED_HOSTS if h.strip()]
        if not real_hosts or "*" in self.ALLOWED_HOSTS:
            errors.append(
                "ALLOWED_HOSTS must be an explicit host list in production "
                "(not empty and not '*') — set it to the API hostnames"
            )
        real_origins = [o for o in self.CORS_ORIGINS if o.strip()]
        if not real_origins or "*" in self.CORS_ORIGINS:
            errors.append(
                "CORS_ORIGINS must be an explicit origin list in production "
                "(not empty and not '*') — set it to the storefront/admin origins"
            )

        # Integrations — required for a functioning storefront
        required: dict[str, str] = {
            "STRIPE_SECRET_KEY": self.STRIPE_SECRET_KEY,
            "STRIPE_WEBHOOK_SECRET": self.STRIPE_WEBHOOK_SECRET,
            "RESEND_API_KEY": self.RESEND_API_KEY,
        }
        for name, value in required.items():
            if not value:
                errors.append(f"{name} is required in production but is not set")

        # Turning Ziina on in production is a deliberate act, and a half-done
        # one is worse than not doing it: a gateway with a key and no webhook
        # secret takes real money and then refuses every event telling us it
        # did, leaving paid orders sitting in `created`. Fail on boot instead,
        # while the previous container is still serving.
        if self.ZIINA_ENABLED:
            for name in ("ZIINA_API_KEY", "ZIINA_WEBHOOK_SECRET"):
                if not getattr(self, name):
                    errors.append(
                        f"ZIINA_ENABLED is set but {name} is empty — a gateway "
                        "that can charge and cannot be told what it charged"
                    )

        # The same deliberate act for Paymob, and more of it has to be present:
        # the secret key charges, the HMAC secret verifies the callback, the API
        # key reads a refund back before sending another, the integration id is
        # what the hosted page offers and what tells our payments from someone
        # else's, and the callback base is where Paymob is told to send the
        # news. Any one missing is a gateway that takes money and cannot settle
        # the order it took it for.
        if self.PAYMOB_ENABLED:
            for name in (
                "PAYMOB_SECRET_KEY",
                "PAYMOB_PUBLIC_KEY",
                "PAYMOB_API_KEY",
                "PAYMOB_HMAC_SECRET",
                "PAYMOB_CARD_INTEGRATION_ID",
                "PAYMOB_CALLBACK_BASE_URL",
            ):
                if not getattr(self, name):
                    errors.append(
                        f"PAYMOB_ENABLED is set but {name} is empty — a gateway "
                        "that can charge and cannot be told what it charged"
                    )

        if errors:
            formatted = "\n  • ".join(errors)
            raise ValueError(
                f"Production configuration errors — fix these before starting:\n"
                f"  • {formatted}"
            )

        return self

    # ── Helpers ───────────────────────────────────────────────────────────────
    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"

    @property
    def is_development(self) -> bool:
        return self.APP_ENV == "development"

    @property
    def cookie_secure(self) -> bool:
        """Cookies must be Secure in production (HTTPS-only)."""
        return self.is_production

    @property
    def cookie_samesite(self) -> str:
        """Use 'lax' for same-site browsing; works for cross-port localhost and same-domain prod."""
        return "lax"


settings = Settings()
