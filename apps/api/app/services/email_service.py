"""
Every email the shop sends, and the one policy for sending them.

**The policy: inline-await through the funnel — never `BackgroundTasks`.**

* **Inline-await.** A caller `await`s the send before returning its response.
  FastAPI's `BackgroundTasks` run after the response on whatever process served
  it, and on Cloud Run / serverless that process can be frozen or reaped the
  moment the response goes out — the task is silently dropped and nobody is
  told. An awaited send costs the request one Resend round-trip (pushed to a
  thread, so the event loop keeps serving) and can never be dropped without a
  trace.
* **Except inside a transaction others queue on.** A caller holding an order
  row or a branch's inventory lock to its commit — the payment webhook, a
  courier's status push — registers the send with `app.core.post_commit`
  instead: built inside the transaction, sent on a tracked task once it
  commits, dropped if it rolls back. Shutdown drains those tasks, and the
  confirmation emails have a sweep for any a crash still loses
  (`orders.confirmation_email_backstop`).
* **Through the funnel, which never raises.** Every send ends in `_send`, and
  every public coroutine here catches its own rendering failures. A typo in a
  Jinja template must cost an email, not an order — no caller needs a
  `try/except` around a send, and awaiting one inside a transaction is safe.
* **Best-effort, journalled, and watched.** Because sends never raise, the
  journal is the truth: every attempt lands in `email_logs` as
  sent/failed/skipped via `_log`, on a session of its own so the row survives
  whatever the caller's transaction does. There is no automatic resend — the
  table stores no payload, and a password-reset token or an order snapshot
  cannot be honestly reconstructed after the fact — so `report_failed_sends`
  makes failure loud instead: the retention loop calls it hourly and it logs
  an error whenever the last day's journal contains failures.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import css_inline
import resend
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import func, select

from app.core import post_commit
from app.core.config import settings
from app.core.database import AsyncSessionFactory
from app.core.trading_hours import DELIVERY_TIMEZONE
from app.models.branch import Branch, branch_joined_loads
from app.models.email_log import EmailLog, EmailTemplate
from app.models.order import OrderStatusEnum
from app.models.pos_order import OrderSourceEnum
from app.schemas.order import OrderResponse
from app.services import cart_service
from app.services.delivery import address_format
from app.services.email_copy import DIRECTION, translator
from app.services.orders import channels

__all__ = [
    "is_counter_sale",
    "locale_of",
    "notify_status_change",
    "send_order_cancelled",
    "send_order_confirmation",
    "send_abandoned_cart",
    "send_abandoned_basket",
    "basket_item_row",
    "reference_sent",
    "sent_to_recently",
    "send_order_delivered",
    "send_order_out_for_delivery",
    "send_order_packed",
    "send_order_undelivered",
    "maps_url",
    "render_email",
    "report_failed_sends",
    "send_auto_availability_change",
    "send_counter_pricing_mismatch",
    "send_custom_order_enquiry",
    "send_owner_order_notification",
    "send_password_reset",
    "send_payment_failed",
    "send_partial_refund_notification",
    "send_refund_notification",
    "send_welcome",
]

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent.parent / "templates" / "emails"
OWNER_ORDER_RECIPIENTS = (
    "fatema_f@hotmail.co.uk",
    "fahimakhtarabbasi@gmail.com",
)
#: Who is told when a shift inventory report is submitted, so the count can be
#: reviewed (and, when it needs approval, approved) from the admin console.
INVENTORY_REPORT_RECIPIENTS = ("fahimakhtarabbasi@gmail.com",)
#: Who is told when a customer sends a custom-order enquiry from the storefront.
#: This is a lead to answer, not an order to fulfil — it goes to the one person
#: who quotes and books custom cakes.
CUSTOM_ORDER_ENQUIRY_RECIPIENTS = ("fatema_f@hotmail.co.uk",)
#: Who is told when a transfer ships with a sending variance (a picker sent more
#: or fewer than requested). Kept separate from the report recipients so the two
#: notifications can be routed independently later.
TRANSFER_VARIANCE_RECIPIENTS = ("fahimakhtarabbasi@gmail.com",)
#: Who is told when the system takes a product/option off sale (or puts it back)
#: because a produced good ran out — the experimental auto-availability pilot.
#: Empty since 2026-10-27: the owner asked to stop the Barsha (the only branch
#: with the pilot on) in-stock/out-of-stock emails. The switching itself and
#: its audit trail carry on; add an address here to turn the email back on.
AUTO_AVAILABILITY_RECIPIENTS: tuple[str, ...] = ()
#: Per-branch recipients, keyed by `branches.reference`: each address hears
#: only about the branches listed for it, in its own email. Sharjah (K001)
#: since 2026-11-19, when its menu went on auto availability; Barsha stays
#: silent at the owner's request (see above).
AUTO_AVAILABILITY_BRANCH_RECIPIENTS: dict[str, tuple[str, ...]] = {
    "K001": ("fahimakhtarabbasi@gmail.com",),
}
#: Who is told when a local-first counter sale synced with totals the server's
#: re-price did not reproduce (the printed receipt was booked as the invoice,
#: and the difference kept on the order). An engineering alert, not a shop one.
COUNTER_PRICING_ALERT_RECIPIENTS = ("h_abbasi97@hotmail.com",)

#: The clock every date in an email is printed on. A customer in Sharjah reading
#: "ready at 16:30" is standing on this one, and a UTC stamp would be four hours
#: wrong in the direction that makes people arrive to a closed counter.
TZ = ZoneInfo(DELIVERY_TIMEZONE)

_jinja_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html"]),
)

#: Writes `base.html`'s stylesheet onto the elements themselves.
#:
#: A `<style>` block in `<head>` only survives in a client that renders the
#: whole document. A notification preview, an inbox snippet and Gmail's own web
#: client all render a stripped version that keeps the markup and throws the
#: head away — which is why the same message looked designed when opened and
#: naked in a notification. Inlining is the only styling every one of them
#: honours.
#:
#: `keep_at_rules` retains what cannot be inlined: an element has no `@media`,
#: so the phone breakpoint and the dark-mode block stay in a `<style>` tag and
#: keep working wherever one is honoured. Every rule in those blocks is already
#: flagged `!important`, so they still outrank the inline styles written here.
#:
#: `load_remote_stylesheets=False` matters more than it looks: `base.html` links
#: Google Fonts, and without this every send would make an outbound HTTP request
#: to fetch a stylesheet, on the send path, for no benefit. `keep_link_tags`
#: leaves the link itself alone so clients that load webfonts still do.
_inliner = css_inline.CSSInliner(
    keep_at_rules=True,
    keep_link_tags=True,
    load_remote_stylesheets=False,
)


def _inline(html: str) -> str:
    """
    The same email, styled in a way a preview pane cannot strip.

    Never raises. A malformed fragment is not a reason to drop an order
    confirmation — the uninlined HTML is exactly what we sent before this
    existed, so falling back to it is a cosmetic regression rather than a
    missing email.
    """
    try:
        return _inliner.inline(html)
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("CSS inlining failed, sending unstyled HTML: %s", exc)
        return html


#: The emails a customer receives. Their links back to the storefront carry
#: UTM parameters so a visit that starts in an inbox is attributed to the email
#: that sent it (the storefront's analytics proxy forwards `utm_*` to Umami).
#: Staff emails are deliberately absent — their readers are not traffic, and
#: tagging them would count the shop's own clicks as a campaign. Read off the
#: `EmailTemplate` registry (its `customer` flag) rather than listed here, so a
#: new customer email is tagged by being registered at all.
CUSTOMER_TEMPLATES = frozenset(f"{t.value}.html" for t in EmailTemplate if t.customer)

_HREF = re.compile(r"""href=(["'])(.*?)\1""", re.IGNORECASE | re.DOTALL)


def _site_hosts() -> set[str]:
    """The storefront's own host, with and without `www.`."""
    host = (urlsplit(settings.WEB_URL).hostname or "").lower()
    bare = host.removeprefix("www.")
    return {bare, f"www.{bare}"} if bare else set()


def _with_utm(url: str, campaign: str, hosts: set[str]) -> str:
    """*url* with UTM parameters added, if it points at the storefront.

    Anything else — a gateway's payment page, a map, a `mailto:` — is returned
    untouched, as is a link that already names its own `utm_*` values: those
    were chosen on purpose and win."""
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https")
        or (parts.hostname or "").lower() not in hosts
    ):
        return url
    query = parse_qsl(parts.query, keep_blank_values=True)
    present = {key for key, _ in query}
    for key, value in (
        ("utm_source", "email"),
        ("utm_medium", "email"),
        ("utm_campaign", campaign),
    ):
        if key not in present:
            query.append((key, value))
    return urlunsplit(parts._replace(query=urlencode(query)))


def tag_links(html: str, campaign: str) -> str:
    """Add UTM parameters to every storefront link in rendered email *html*.

    Done on the finished HTML, once, rather than in each template, so no link —
    the footer's, a macro's, a URL built in Python — can be missed. Attribute
    values are unescaped before parsing and escaped again after, so a query
    string Jinja rendered as `&amp;` survives intact."""
    hosts = _site_hosts()
    if not hosts:
        return html

    def replace(match: re.Match) -> str:
        quote, raw = match.group(1), match.group(2)
        tagged = _with_utm(html_lib.unescape(raw), campaign, hosts)
        if tagged == html_lib.unescape(raw):
            return match.group(0)
        return f"href={quote}{html_lib.escape(tagged, quote=True)}{quote}"

    return _HREF.sub(replace, html)


def _render(
    template_name: str, recipient_email: str, *, locale: str = "en", **context
) -> str:
    """
    Render one template in one language, styled for every client.

    `t`, `locale` and `direction` are injected here rather than passed by each
    caller, because every template and every macro needs all three and a
    template that renders without them renders in the wrong language silently.
    """
    template = _jinja_env.get_template(template_name)
    rendered = template.render(
        web_url=settings.WEB_URL,
        shop_url=f"{settings.WEB_URL.rstrip('/')}/{locale}",
        now=datetime.now(timezone.utc),
        recipient_email=recipient_email,
        locale=locale,
        direction=DIRECTION.get(locale, "ltr"),
        t=translator(locale),
        **context,
    )
    if template_name in CUSTOMER_TEMPLATES:
        rendered = tag_links(rendered, campaign=template_name.removesuffix(".html"))
    return _inline(rendered)


def render_email(
    template_name: str, recipient_email: str, *, locale: str = "en", **context
) -> str:
    """`_render` for a caller that sends through `send_with_attachment`, which
    takes finished HTML rather than a template name. May raise on a template
    error; the caller decides whether that fails its request."""
    return _render(template_name, recipient_email, locale=locale, **context)


def _order_tracking_url(order_number: str, email: str, locale: str = "en") -> str:
    """The tracking page, in the language the order was placed in.

    An Arabic email whose one button opens an English page has only moved the
    problem down a click.
    """
    query = urlencode({"order_number": order_number, "email": email})
    return f"{settings.WEB_URL.rstrip('/')}/{locale}/track?{query}"


def _payment_retry_url(order_number: str, locale: str = "en") -> str:
    """The checkout's payment step with this unpaid order loaded to pay again.

    The same screen a gateway's cancel URL returns to. The account order page
    has no pay button, so a "try again" link there was a dead end.
    """
    query = urlencode({"step": "payment", "order_number": order_number})
    return f"{settings.WEB_URL.rstrip('/')}/{locale}/checkout?{query}"


def _admin_order_url(order_number: str) -> str:
    return f"{settings.ADMIN_URL.rstrip('/')}/orders/{order_number}"


def _admin_enquiries_url() -> str:
    return f"{settings.ADMIN_URL.rstrip('/')}/enquiries"


def _admin_report_url(report_id: str) -> str:
    return f"{settings.ADMIN_URL.rstrip('/')}/inventory/reports/{report_id}"


def _admin_transfer_url(order_id: str) -> str:
    return f"{settings.ADMIN_URL.rstrip('/')}/inventory/transfers/{order_id}"


def _admin_purchase_order_url(po_id: str) -> str:
    return f"{settings.ADMIN_URL.rstrip('/')}/purchase-orders/{po_id}"


def _admin_inventory_transaction_url(transaction_id: str) -> str:
    return f"{settings.ADMIN_URL.rstrip('/')}/inventory/transactions/{transaction_id}"


# ─── Building the picture an order email paints ───────────────────────────────


def is_counter_sale(order: OrderResponse) -> bool:
    """
    Whether this order was rung up at a till rather than placed on the website.

    A counter sale gets none of these emails. The customer is standing at the
    counter holding the box and a printed receipt: "your order is confirmed"
    tells them something they watched happen, and "ready to collect" is a
    notification about a cake already in their hands. The shop does not want the
    owner notification for every till transaction either.

    Keyed on `source`, which is the column that exists for exactly this
    distinction and the one `/orders/admin/all` already filters its channel tab
    on. **Not** on `is_pos`: that is true for website orders too — a storefront
    order lands on a branch's register and is a POS order in every operational
    sense — so gating on it would silence every customer email the shop sends.
    """
    return order.source in (
        OrderSourceEnum.CASHIER.value,
        # An aggregator order already had its confirmation sent by the
        # aggregator — the customer ordered on Talabat, not on our site. A
        # second "your order is confirmed" from us would be a surprise about a
        # channel they did not use, so it is suppressed the same way a counter
        # sale's is.
        OrderSourceEnum.AGGREGATOR.value,
    )


def customer_email_allowed(order: OrderResponse, template: str) -> bool:
    """Whether this order's channel lets the customer be sent `template`.

    The channel decides (`orders.channels`): a counter or marketplace sale
    earns no customer email at all, a storefront order earns every one, and a
    custom order earns only courier news — and only while a courier we booked
    is carrying it, so a third-party driver or a collection stays silent.
    """
    policy = channels.policy_for(order.source)
    allowed = policy.customer_email_templates
    if allowed is not None and template not in allowed:
        return False
    if policy.customer_emails_need_booked_courier and not (
        order.fulfilment is not None and order.fulfilment.courier_managed
    ):
        return False
    return True


def _money(value: Any) -> str:
    return f"{Decimal(str(value or 0)):.2f}"


def _customer_name(order: OrderResponse) -> str:
    # A pickup order carries no address snapshot — its name is on the order
    # itself (`customer_name`, from `pickup_contact`), so reading only the
    # snapshot greeted every collection customer as "there". Prefer the order's
    # own name; fall back to the delivery snapshot's first name.
    if order.customer_name:
        first = order.customer_name.strip().split(" ")[0]
        if first:
            return first
    snapshot = order.shipping_address_snapshot or {}
    name = str(snapshot.get("first_name") or "").strip()
    return name or "there"


def _item_rows(order: OrderResponse) -> list[dict[str, Any]]:
    """
    The order's lines, flattened for a template.

    The option list becomes one string here rather than in Jinja, because
    joining names out of a list of snapshot dicts is logic and a template that
    does logic is a template nobody can read.
    """
    rows: list[dict[str, Any]] = []
    for item in order.items:
        options = ", ".join(
            str(option.get("option_name"))
            for option in (item.selected_options_snapshot or [])
            if isinstance(option, dict) and option.get("option_name")
        )
        rows.append(
            {
                "name": item.product_name,
                "options": options,
                "quantity": item.quantity,
                "unit_price": _money(item.unit_price),
                "total_price": _money(item.total_price),
                # Shown back to the customer so a typo is caught while it is
                # still ink on nobody's card, and to the kitchen so there is
                # something to copy from.
                "note": item.personalisation_note,
            }
        )
    return rows


def _totals(order: OrderResponse, *, is_pickup: bool, t) -> dict[str, Any]:
    fee = Decimal(str(order.delivery_fee or 0))
    low_order = Decimal(str(getattr(order, "low_order_fee", 0) or 0))
    return {
        "subtotal": _money(order.subtotal),
        "discount": _money(order.discount_amount) if order.discount_amount else None,
        "discount_label": (
            t("totals.loyalty")
            if getattr(order, "loyalty_discount_amount", 0)
            else t("totals.discount")
        ),
        "promo_code": order.promo_code_used,
        "fee_label": t("totals.collection") if is_pickup else t("totals.delivery"),
        # Zero reads better as the word than as 0.00 — it is the difference
        # between "we charged you nothing" and "there is a line here".
        "delivery_fee": t("totals.free") if fee == 0 else f"AED {_money(fee)}",
        # Null rather than "AED 0.00" when it does not apply, so the template can
        # drop the row entirely. A zero line invites the question it exists to
        # answer.
        "low_order_fee": (f"AED {_money(low_order)}" if low_order > 0 else None),
        "low_order_label": t("totals.low_order_fee"),
        "total": _money(order.total),
        "vat": _money(order.vat_amount),
    }


#: Arabic weekday and month names, indexed the way `datetime` counts them —
#: `weekday()` is Monday-first, `month` is 1-based. Written out rather than
#: taken from `locale`/`babel`: the C library's Arabic locale is not installed
#: in the container, and adding a dependency to print twelve words would be a
#: poor trade.
_AR_WEEKDAYS = ("الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد")
_AR_MONTHS = (
    "يناير",
    "فبراير",
    "مارس",
    "أبريل",
    "مايو",
    "يونيو",
    "يوليو",
    "أغسطس",
    "سبتمبر",
    "أكتوبر",
    "نوفمبر",
    "ديسمبر",
)
#: Arabic marks the halves of the day with single letters — صباحاً / مساءً,
#: abbreviated. "AM" in an Arabic sentence reads as a foreign object.
_AR_MERIDIEM = {"AM": "ص", "PM": "م"}


def _when(
    moment: datetime, *, precision: str, now: datetime, t, locale: str = "en"
) -> str:
    """
    A stamp as a person would say it, in their language.

    "Today" and "tomorrow" rather than a date whenever they apply, because those
    are the two answers a customer is actually looking for and a date makes them
    do the arithmetic. Beyond that it is a weekday and a date, which is
    unambiguous without being a timestamp.

    Digits stay Western in both languages. That is how prices and dates are
    written on the storefront, and Eastern Arabic numerals in a time somebody
    has to match against their phone's clock help nobody.
    """
    local = moment.astimezone(TZ)
    today = now.astimezone(TZ).date()
    delta = (local.date() - today).days

    if delta == 0:
        day = t("date.today")
    elif delta == 1:
        day = t("date.tomorrow")
    elif delta == -1:
        day = t("date.yesterday")
    elif locale == "ar":
        day = (
            f"{_AR_WEEKDAYS[local.weekday()]} {local.day} {_AR_MONTHS[local.month - 1]}"
        )
    else:
        day = local.strftime("%a %-d %b")

    if precision == "day":
        return day
    if precision == "day_by":
        # Somebody else's van: a date, bounded by an hour, and clearly a bound
        # rather than an appointment. "Wed 12 Aug before 10:00 PM" says what we
        # can actually stand behind; naming a time would borrow a precision from
        # a schedule that is not ours.
        clock = local.strftime("%-I:%M")
        meridiem = local.strftime("%p")
        if locale == "ar":
            meridiem = _AR_MERIDIEM.get(meridiem, meridiem)
        return t("date.by_time", day=day, time=f"{clock} {meridiem}")

    clock = local.strftime("%-I:%M")
    meridiem = local.strftime("%p")
    if locale == "ar":
        meridiem = _AR_MERIDIEM.get(meridiem, meridiem)
    return (
        f"{day}، {clock} {meridiem}" if locale == "ar" else f"{day}, {clock} {meridiem}"
    )


def _estimate_block(
    order: OrderResponse, *, is_pickup: bool, now: datetime, t, locale: str
) -> dict[str, str] | None:
    """
    The "when" panel, or nothing.

    Nothing is a real answer here and appears in three cases: a settled order, a
    failed handover, and a delivery on somebody else's van that has not moved
    yet. In all three the honest thing is an email with no promise on it rather
    than a panel containing a guess.
    """
    fulfilment = order.fulfilment
    if fulfilment is None or fulfilment.estimated_at is None:
        return None

    stage = fulfilment.stage
    value = _when(
        fulfilment.estimated_at,
        precision=fulfilment.precision or "day",
        now=now,
        t=t,
        locale=locale,
    )

    if stage == "collected":
        return {"label": t("estimate.collected"), "value": value, "note": ""}
    if stage == "delivered":
        return {"label": t("estimate.delivered"), "value": value, "note": ""}
    if stage == "ready" and is_pickup:
        return {
            "label": t("estimate.ready_since"),
            "value": value,
            "note": t("estimate.note_counter"),
        }
    if stage == "on_the_way":
        return {
            "label": t("estimate.arriving"),
            "value": value,
            "note": t("estimate.note_rider"),
        }

    note = ""
    if fulfilment.precision == "day":
        # An area a third party covers. Their van, their schedule; naming an
        # hour would be borrowing a precision that is not ours.
        note = t("estimate.note_day")
    elif fulfilment.precision == "day_by":
        # Same van, but the promise now carries the hour they finish. Saying
        # "we'll confirm a time" here would promise a message that never comes.
        note = t("estimate.note_day_by")
    return {
        "label": t("estimate.ready") if is_pickup else t("estimate.delivery"),
        "value": value,
        "note": note,
    }


def _timeline(
    order: OrderResponse, *, is_pickup: bool, now: datetime, t, locale: str
) -> list[dict]:
    """
    The journey this order is actually on.

    Built per order rather than from one fixed list, because the two journeys
    genuinely differ: a collection order never goes out for delivery, and greying
    out a step nobody is waiting for reads as a step that was skipped.
    """
    fulfilment = order.fulfilment
    if fulfilment is None:
        return []
    stage = fulfilment.stage
    if stage == "settled":
        return []

    if is_pickup:
        order_of = ["preparing", "ready", "collected"]
        labels = {
            "preparing": t("step.preparing"),
            "ready": t("step.pickup_ready"),
            "collected": t("step.pickup_collected"),
        }
        stamps = {"collected": fulfilment.delivered_at}
    elif fulfilment.courier_managed:
        order_of = ["preparing", "ready", "on_the_way", "delivered"]
        labels = {
            "preparing": t("step.preparing"),
            "ready": t("step.ready"),
            "on_the_way": t("step.on_the_way"),
            "delivered": t("step.delivered"),
        }
        stamps = {
            "ready": fulfilment.packed_at,
            "on_the_way": fulfilment.picked_up_at,
            "delivered": fulfilment.delivered_at,
        }
    else:
        # No courier reporting back, so there is no honest middle step: the box
        # is packed, and the next thing anybody knows is that it arrived.
        order_of = ["preparing", "ready", "delivered"]
        labels = {
            "preparing": t("step.preparing"),
            "ready": t("step.ready_handover"),
            "delivered": t("step.delivered"),
        }
        stamps = {"ready": fulfilment.packed_at, "delivered": fulfilment.delivered_at}

    reached = order_of.index(stage) if stage in order_of else 0
    return [
        {
            "label": labels[key],
            "done": index <= reached,
            "when": (
                _when(stamps[key], precision="time", now=now, t=t, locale=locale)
                if index <= reached and stamps.get(key) is not None
                else ""
            ),
        }
        for index, key in enumerate(order_of)
    ]


def locale_of(order: OrderResponse) -> str:
    """
    The language to write this order's emails in.

    The order's own, captured at checkout. Falls back to English for a response
    built before the column existed, or by hand in a test.
    """
    return order.locale if order.locale in DIRECTION else "en"


def _order_context(
    order: OrderResponse, *, locale: str | None = None
) -> dict[str, Any]:
    """Everything every order template reads, built once, in one language."""
    now = datetime.now(timezone.utc)
    locale = locale or locale_of(order)
    t = translator(locale)
    is_pickup = order.delivery_method.value == "pickup"
    fulfilment = order.fulfilment
    branch = fulfilment.branch if fulfilment else None
    ar = locale == "ar"

    return {
        "order": order,
        "name": _customer_name(order),
        "is_pickup": is_pickup,
        "items": _item_rows(order),
        "totals": _totals(order, is_pickup=is_pickup, t=t),
        "estimate": _estimate_block(
            order, is_pickup=is_pickup, now=now, t=t, locale=locale
        ),
        "steps": _timeline(order, is_pickup=is_pickup, now=now, t=t, locale=locale),
        "branch": branch,
        # Resolved here rather than in the template, so the branch card renders
        # one language instead of stacking both. The `*_ar` fields are null when
        # they would only repeat the English, which is why each one falls back.
        "branch_name": (
            (branch.name_ar or branch.name)
            if ar and branch
            else (branch.name if branch else None)
        ),
        "branch_address": (
            (branch.address_ar or branch.address)
            if ar and branch
            else (branch.address if branch else None)
        ),
        "branch_city": (
            (branch.city_ar or branch.city)
            if ar and branch
            else (branch.city if branch else None)
        ),
        "address": None if is_pickup else (order.shipping_address_snapshot or None),
        # Flattened here, by the same function the register's ticket and both
        # couriers use. The card used to lay the fields out itself and got two
        # of them wrong: `unit_number` — the flat or floor, and the only part of
        # an address a map pin cannot supply — was never rendered, and `city` is
        # not a field the checkout writes, so that line never appeared either.
        "address_line": address_format.one_line(order.shipping_address_snapshot),
        "recipient_name": address_format.recipient_name(
            order.shipping_address_snapshot
        ),
        "tracking_url": _order_tracking_url(order.order_number, order.email, locale),
        "live_tracking_url": fulfilment.tracking_url if fulfilment else None,
        # noon Send text the customer their own tracking link once a rider has
        # the box, and give us nothing to link to. Without this the email simply
        # showed no live link and said nothing about why.
        "tracking_by_sms": bool(fulfilment and fulfilment.tracking_by_sms),
        "retry_url": _payment_retry_url(order.order_number, locale),
        "loyalty": _loyalty_block(order, t=t),
        "loyalty_url": f"{settings.WEB_URL.rstrip('/')}/{locale}/loyalty",
        # The one specific line the payment-failed email adds, when the gateway
        # gave a reason worth reading. Null for every other template and for an
        # order abandoned rather than declined. A normalised code is localised
        # per bucket; a gateway that gives only a human message (Ziina) has it
        # shown verbatim — the same prefer-code-then-message fall-through the
        # storefront uses. None of the localised buckets names a reason Stripe
        # requires we keep quiet.
        "payment_reason": _payment_reason(order, t=t),
    }


def _loyalty_block(
    order: OrderResponse, *, t: Callable[..., str]
) -> dict[str, Any] | None:
    """Loyalty progress for the emails that carry good news, or None."""
    status = getattr(order, "loyalty", None)
    if status is None:
        return None
    amount = f"{Decimal(str(status.reward_amount)).normalize():f}"
    if status.reward_applied:
        key = "loyalty.applied_next" if status.orders_left == 1 else "loyalty.applied"
    elif status.orders_left == 1:
        key = "loyalty.next"
    else:
        key = "loyalty.left"
    return {
        "message": t(
            key,
            amount=amount,
            left=status.orders_left,
            saved=_money(status.discount_amount),
        ),
        "count": t(
            "loyalty.count", done=status.completed, total=status.orders_required
        ),
        "completed": status.completed,
        "required": status.orders_required,
    }


def _payment_reason(order: OrderResponse, *, t: Callable[..., str]) -> str | None:
    """The failed-payment reason line, localised, or None when there is none."""
    reason = getattr(order, "payment_failure_reason", None)
    if reason:
        return t(f"failed.reason.{reason}")
    return getattr(order, "payment_failure_message", None) or None


def _send(
    to: str,
    subject: str,
    html: str,
    attachments: list[dict] | None = None,
    *,
    cc: list[str] | None = None,
) -> dict:
    """
    Send an email via Resend. Never raises — always returns a result dict:
      {"status": "sent"|"failed"|"skipped", "resend_id": str|None, "error": str|None}
    """
    # Nobody to write to. A counter sale has no customer email — the field is
    # nullable and for a walk-in it is simply empty — so "cancel this order"
    # reaches here with nothing to send to. That is an absence, not a failure:
    # before this guard it went to Resend, came back `Invalid \`to\` field`, and
    # was logged as an error, which put five paging alerts on the board for
    # five orders that never had a customer to notify.
    if not to or not str(to).strip():
        logger.info("No recipient address — skipping email: %s", subject)
        return {"status": "skipped", "resend_id": None, "error": "no recipient address"}

    to = str(to).strip()

    # Nor anything that cannot be an address. Resend will refuse it, and a 4xx
    # we could have predicted is noise on a board that should only carry
    # surprises.
    if "@" not in to or to.startswith("@") or to.endswith("@"):
        logger.warning("Not a usable address — skipping email to %r: %s", to, subject)
        return {"status": "skipped", "resend_id": None, "error": "malformed address"}

    # Guests who decline to give an email are stored under the generated
    # `…@guest.local` address the auth layer mints. It is a placeholder, not a
    # mailbox — writing to it would only earn us bounces.
    if to.lower().endswith("@guest.local"):
        logger.info("Placeholder guest address — skipping email: %s", subject)
        return {
            "status": "skipped",
            "resend_id": None,
            "error": "placeholder guest address",
        }

    if not settings.RESEND_API_KEY:
        logger.warning("RESEND_API_KEY not set — skipping email to %s: %s", to, subject)
        return {
            "status": "skipped",
            "resend_id": None,
            "error": "RESEND_API_KEY not configured",
        }

    try:
        resend.api_key = settings.RESEND_API_KEY
        params: resend.Emails.SendParams = {
            "from": f"Melting Moments <{settings.FROM_EMAIL}>",
            "to": to,
            "subject": subject,
            "html": html,
        }
        # Resend takes attachments as base64 content beside a filename. Only
        # added when there are any, so every existing caller sends exactly the
        # payload it did before.
        if attachments:
            params["attachments"] = attachments
        # Likewise copied addresses; a malformed one would sink the whole send,
        # so only plausible addresses are passed on.
        copies = [c.strip() for c in (cc or []) if c and "@" in c.strip()]
        if copies:
            params["cc"] = copies
        response = resend.Emails.send(params)
        resend_id = response.id if hasattr(response, "id") else response.get("id")
        logger.info("Email sent: id=%s to=%s subject=%s", resend_id, to, subject)
        return {"status": "sent", "resend_id": resend_id, "error": None}
    except Exception as exc:
        error_msg = str(exc)
        logger.error(
            "Email send failed to=%s subject=%s: %s",
            to,
            subject,
            error_msg,
            exc_info=True,
        )
        return {"status": "failed", "resend_id": None, "error": error_msg}


#: Hard ceiling on one Resend call. The SDK sets no client-side timeout, so a
#: hung TCP connect could park the calling coroutine — and, for an inline-awaited
#: send, the request's open transaction and its pooled connection — for as long
#: as the socket stayed open. This is the WP5 (F-OPS-6) bound.
_SEND_TIMEOUT_SECONDS = 10


async def _send_async(
    to: str,
    subject: str,
    html: str,
    attachments: list[dict] | None = None,
    *,
    cc: list[str] | None = None,
) -> dict:
    """`_send` off the event loop with a hard timeout. Never raises.

    Runs the blocking Resend call in a worker thread and bounds it with
    `asyncio.wait_for`: a stuck send becomes a logged, journalled failure in at
    most ten seconds rather than a coroutine (and connection) pinned for the life
    of the socket. A timeout is returned as an ordinary `failed` result, so the
    funnel's "never raises" contract and the `email_logs` journal are unchanged.
    """
    # Keep the call shape the callers had: three positional args when there is no
    # attachment, four when there is. `_send` defaults `attachments=None`, but a
    # test double for it need not, so passing a trailing None unconditionally
    # would break a three-argument stub.
    # `cc` likewise travels only when there is one.
    args = (
        (to, subject, html) if attachments is None else (to, subject, html, attachments)
    )
    kwargs = {"cc": cc} if cc else {}
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_send, *args, **kwargs),
            _SEND_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.error(
            "Email send timed out after %ss to=%s subject=%s",
            _SEND_TIMEOUT_SECONDS,
            to,
            subject,
        )
        return {
            "status": "failed",
            "resend_id": None,
            "error": f"send timed out after {_SEND_TIMEOUT_SECONDS}s",
        }


async def _log(
    template: str,
    recipient: str,
    subject: str,
    result: dict,
    order_number: str | None = None,
    *,
    reference: str | None = None,
    cc: list[str] | None = None,
) -> None:
    """Persist an EmailLog row. Swallows all errors so logging never breaks email flow.

    `order_number` is for an order's emails only — the admin links it to the
    order. Anything else an email is about (an inventory report, a transfer, a
    purchase order) goes in `reference`.

    *template* must be an `EmailTemplate` key. An unregistered one is still
    journalled — the send happened, and losing its row would be worse — but it
    is named in the error log, because the admin would show it without a name.
    `test_email_template_registry` stops one reaching main in the first place."""
    try:
        template = EmailTemplate(template).value
    except ValueError:
        logger.error(
            "Email template %r is not in EmailTemplate — register it in "
            "app/models/email_log.py so the admin can name and filter it",
            template,
        )
    try:
        async with AsyncSessionFactory() as db:
            db.add(
                EmailLog(
                    template=template,
                    recipient=recipient,
                    subject=subject,
                    order_number=order_number,
                    reference=reference,
                    cc=list(cc) if cc else None,
                    status=result["status"],
                    resend_id=result.get("resend_id"),
                    error=result.get("error"),
                )
            )
            await db.commit()
    except Exception as exc:
        logger.error("EmailLog persist failed: %s", exc)


async def _send_order_email(
    order: OrderResponse,
    *,
    template: str,
    subject: str,
    **extra,
) -> None:
    """
    Render one order email, send it, log it, and never raise.

    Every order email funnels through here so the rendering failure mode is the
    same everywhere: a template that throws is logged as a failed email against
    the order rather than becoming an exception in whatever was updating the
    order's status. A cake that is baked and boxed must not be blocked by a
    typo in a Jinja file.

    It is also the one place a channel's customer-email rule is applied, for
    the same reason: the rule belongs where every caller passes rather than at
    each of them — including `repair_after_reassignment`, which sends without a
    status change.
    """
    if not customer_email_allowed(order, template):
        logger.info(
            "%s order %s — no customer email (%s)",
            order.source,
            order.order_number,
            template,
        )
        return

    locale = locale_of(order)
    try:
        html = _render(
            template,
            recipient_email=order.email,
            locale=locale,
            **_order_context(order, locale=locale),
            **extra,
        )
        result = await _send_async(order.email, subject, html)
    except Exception as exc:
        logger.error(
            "%s render/send failed for %s: %s",
            template,
            order.order_number,
            exc,
            exc_info=True,
        )
        result = {"status": "failed", "resend_id": None, "error": str(exc)}
    await _log(
        template.removesuffix(".html"), order.email, subject, result, order.order_number
    )


# ─── Order emails ─────────────────────────────────────────────────────────────


def _subject(key: str, order: OrderResponse) -> str:
    """
    The line the inbox shows, in the order's own language.

    The order number and the shop name stay Latin in both: the number is what a
    customer reads back over the phone and searches their inbox for, and it has
    to be the same string either way.
    """
    return (
        f"{translator(locale_of(order))(key)} — {order.order_number} | Melting Moments"
    )


async def send_order_confirmation(order: OrderResponse) -> None:
    await _send_order_email(
        order,
        template="order_confirmation.html",
        subject=_subject("confirmation.subject", order),
    )


async def send_abandoned_cart(order: OrderResponse, *, resume_url: str) -> None:
    """Remind a customer to finish a checkout they started but never paid.

    `resume_url` is the gateway's own still-live hosted payment page (from
    `provider.resume_url`), so the CTA drops them straight back on the payment
    screen with the cart intact. Funnels through `_send_order_email`, so it is
    journalled to `email_log` under the `abandoned_cart` template — which is also
    the once-only guard the sweep reads via `already_sent`."""
    await _send_order_email(
        order,
        template="abandoned_cart.html",
        subject=_subject("abandoned.subject", order),
        resume_url=resume_url,
    )


def basket_item_row(item: Any) -> dict[str, Any]:
    """One basket line in the shape `order_summary` rows use.

    Priced by `cart_service`'s own formula, so the email quotes the basket at
    exactly what the storefront showed."""
    options = ", ".join(
        str(option.get("option_name"))
        for option in (item.selected_options or [])
        if isinstance(option, dict) and option.get("option_name")
    )
    return {
        "name": item.product.name if item.product else "",
        "options": options,
        "quantity": item.quantity,
        "unit_price": _money(cart_service.line_unit_price(item)),
        "total_price": _money(cart_service.line_total(item)),
        "note": item.personalisation_note,
    }


async def send_abandoned_basket(
    *,
    to: str,
    items: list[dict[str, Any]],
    subtotal: Decimal,
    checkout_url: str,
    reference: str,
    locale: str = "en",
) -> None:
    """Remind a customer about a basket they filled but never checked out.

    No order exists yet, so there is no order number, total or fee to show —
    only the lines and their goods value — and the CTA is the storefront's own
    checkout. Journalled under `abandoned_basket` with `reference` naming the
    basket episode, which is the once-only guard the sweep reads via
    `reference_sent`. Never raises."""
    t = translator(locale)
    subject = f"{t('abandoned_basket.subject')} | Melting Moments"
    try:
        html = _render(
            "abandoned_basket.html",
            recipient_email=to,
            locale=locale,
            items=items,
            subtotal=_money(subtotal),
            checkout_url=checkout_url,
        )
        result = await _send_async(to, subject, html)
    except Exception as exc:
        logger.error(
            "abandoned_basket render/send failed for %s: %s",
            reference,
            exc,
            exc_info=True,
        )
        result = {"status": "failed", "resend_id": None, "error": str(exc)}
    await _log("abandoned_basket", to, subject, result, reference=reference)


def maps_url(snapshot: dict | None) -> str | None:
    """
    A Google Maps link to the pin the customer actually dropped.

    Coordinates, not the typed address. The pin is what the courier is sent to
    and what the zone was priced from, and a UAE address line is frequently not
    findable — "villa 12, behind the mosque" is a real address and a hopeless
    search query. `?q=lat,lng` is the documented form and opens the app on a
    phone rather than the web map.

    `None` when there is no pin, so the caller renders no button rather than a
    link to the middle of the sea.
    """
    if not snapshot:
        return None
    lat, lng = snapshot.get("latitude"), snapshot.get("longitude")
    if lat is None or lng is None:
        return None
    try:
        return (
            f"https://www.google.com/maps/search/?api=1&query={float(lat)},{float(lng)}"
        )
    except (TypeError, ValueError):
        return None


async def send_owner_order_notification(order: OrderResponse) -> None:
    # Always English: the two people who receive it run the shop and the admin
    # it links to is English-only, so translating it would make the operational
    # email harder to read for the only people who read it. The branch card
    # inside is still the customer's language — that is the address they saw.
    #
    # The counter does not need telling about the counter. Whoever rang it up is
    # standing at the register that printed it; the same goes for a custom order
    # the shop took itself.
    if not channels.policy_for(order.source).notifies_owner_on_order:
        logger.info(
            "%s order %s — no owner notification", order.source, order.order_number
        )
        return

    subject = f"New order — {order.order_number} | Melting Moments"
    context = _order_context(order)
    # Name the fulfilling kitchen — for delivery too, not just collection.
    # `_order_context` fills `branch` from `fulfilment.branch`, which is
    # deliberately pickup-only so the customer's track page never names which
    # kitchen baked their delivery. The two owners who read this email do need
    # it, so resolve it here from the order's `branch_id` on email_service's own
    # session (the `_log` pattern), leaving the customer-facing response and its
    # generated contract untouched. Only when the pickup path did not already set
    # it, so a collection order keeps its localised pickup-branch card.
    if context.get("branch") is None and order.branch_id is not None:
        try:
            async with AsyncSessionFactory() as db:
                context["branch"] = await db.get(
                    Branch, order.branch_id, options=branch_joined_loads()
                )
        except Exception as exc:
            logger.error(
                "owner_order_notification branch lookup failed for %s: %s",
                order.order_number,
                exc,
            )
    snapshot = order.shipping_address_snapshot or {}
    for recipient in OWNER_ORDER_RECIPIENTS:
        try:
            html = _render(
                "owner_order_notification.html",
                recipient_email=recipient,
                locale="en",
                admin_order_url=_admin_order_url(order.order_number),
                # Prefer the order's own contact. A pickup has no snapshot, so
                # reading only it left the owners' "new order" email showing
                # "—" and no number for every collection order — the one email
                # whose whole job is to tell the shop who to call. The order now
                # carries the pickup contact (`customer_name`/`customer_phone`,
                # from `pickup_contact`); the snapshot is the delivery fallback.
                customer_name=(
                    order.customer_name
                    or address_format.recipient_name(snapshot)
                    or "—"
                ),
                customer_phone=order.customer_phone or snapshot.get("phone"),
                maps_url=maps_url(snapshot),
                **context,
            )
            result = await _send_async(recipient, subject, html)
        except Exception as exc:
            logger.error(
                "owner_order_notification render/send failed for %s to %s: %s",
                order.order_number,
                recipient,
                exc,
                exc_info=True,
            )
            result = {"status": "failed", "resend_id": None, "error": str(exc)}
        await _log(
            "owner_order_notification",
            recipient,
            subject,
            result,
            order.order_number,
        )


async def send_inventory_report_submitted(
    *,
    report_id: str,
    report_name: str,
    branch_name: str,
    business_date: str,
    submitted_by: str,
    status: str,
    variance_cost: Decimal,
    variance_lines: list[dict[str, Any]] | None = None,
) -> None:
    """Tell the office a shift inventory report was submitted and posted to the
    stock ledger, with a summary of the lines whose physical count differed from
    the expected on-hand and a direct link to review it in the admin console.
    Always English — it reaches the same people the owner order notification does
    and links to the English-only admin.

    Every report now auto-posts on submit, so there is no approval to chase; the
    variance summary is what the office reviews. Each ``variance_lines`` entry
    carries ``item_name``, ``unit``, ``expected``, ``counted``, ``variance`` and
    ``variance_cost`` (all already-formatted strings); an empty list means every
    counted item matched the expected on-hand."""
    subject = f"Inventory report posted — {report_name} · {branch_name}"
    for recipient in INVENTORY_REPORT_RECIPIENTS:
        try:
            html = _render(
                "inventory_report_submitted.html",
                recipient_email=recipient,
                locale="en",
                report_name=report_name,
                branch_name=branch_name,
                business_date=business_date,
                submitted_by=submitted_by,
                status=status.replace("_", " "),
                variance_cost=_money(variance_cost),
                variance_lines=variance_lines or [],
                admin_report_url=_admin_report_url(report_id),
            )
            result = await _send_async(recipient, subject, html)
        except Exception as exc:
            logger.error(
                "inventory_report_submitted render/send failed for %s to %s: %s",
                report_id,
                recipient,
                exc,
                exc_info=True,
            )
            result = {"status": "failed", "resend_id": None, "error": str(exc)}
        await _log(
            "inventory_report_submitted",
            recipient,
            subject,
            result,
            reference=report_id,
        )


async def send_custom_order_enquiry(*, enquiry: Any) -> None:
    """Tell the shop a customer sent a custom-order enquiry from the storefront.

    Always English — it reaches the one person who quotes custom cakes. It
    carries everything the customer typed and the time it arrived, so the reply
    can happen straight from the inbox. The photos are private (signed links,
    minted per admin request), so the email only says how many there are and
    links to the admin Enquiries page where they can be seen — a link in a
    mailbox would either expire or be a permanent public URL to them.
    """
    name = (enquiry.customer_name or "").strip() or "—"
    subject = f"New custom-order enquiry — {name} | Melting Moments"
    # The "when it was sent" the shop asked for, on the clock they live on.
    submitted_at = enquiry.created_at
    if submitted_at is not None:
        if submitted_at.tzinfo is None:
            submitted_at = submitted_at.replace(tzinfo=timezone.utc)
        submitted_str = submitted_at.astimezone(TZ).strftime("%d %b %Y, %H:%M")
    else:
        submitted_str = "—"
    approx_kg = f"{_money(enquiry.approx_kg)} kg" if enquiry.approx_kg else None
    delivery_by = (
        enquiry.delivery_by.strftime("%d %b %Y") if enquiry.delivery_by else None
    )
    for recipient in CUSTOM_ORDER_ENQUIRY_RECIPIENTS:
        try:
            html = _render(
                "custom_order_enquiry.html",
                recipient_email=recipient,
                locale="en",
                customer_name=name,
                customer_phone=enquiry.customer_phone,
                description=enquiry.description,
                approx_kg=approx_kg,
                delivery_by=delivery_by,
                photo_count=len(enquiry.reference_image_urls or []),
                enquiries_url=_admin_enquiries_url(),
                submitted_at=submitted_str,
            )
            result = await _send_async(recipient, subject, html)
        except Exception as exc:
            logger.error(
                "custom_order_enquiry render/send failed to %s: %s",
                recipient,
                exc,
                exc_info=True,
            )
            result = {"status": "failed", "resend_id": None, "error": str(exc)}
        await _log("custom_order_enquiry", recipient, subject, result)


async def send_transfer_sending_variance(
    *,
    order_id: str,
    order_reference: str,
    transfer_reference: str,
    source_branch_name: str,
    destination_branch_name: str,
    business_date: str,
    sent_by: str,
    lines: list[dict[str, Any]],
) -> None:
    """Tell the office a transfer shipped with a sending variance — the till sent
    more or fewer of at least one item than the order requested. Fired only when
    ``lines`` is non-empty (the caller passes just the varying lines). Always
    English; links to the parent order in the English-only admin console.

    Each ``lines`` entry carries ``item_name``, ``requested`` and ``sent`` (both
    already formatted strings); the template shows the signed delta itself."""
    if not lines:
        return
    subject = (
        f"Transfer sending variance — {transfer_reference} · "
        f"{source_branch_name} → {destination_branch_name}"
    )
    for recipient in TRANSFER_VARIANCE_RECIPIENTS:
        try:
            html = _render(
                "transfer_sending_variance.html",
                recipient_email=recipient,
                locale="en",
                order_reference=order_reference,
                transfer_reference=transfer_reference,
                source_branch_name=source_branch_name,
                destination_branch_name=destination_branch_name,
                business_date=business_date,
                sent_by=sent_by,
                lines=lines,
                admin_transfer_url=_admin_transfer_url(order_id),
            )
            result = await _send_async(recipient, subject, html)
        except Exception as exc:
            logger.error(
                "transfer_sending_variance render/send failed for %s to %s: %s",
                transfer_reference,
                recipient,
                exc,
                exc_info=True,
            )
            result = {"status": "failed", "resend_id": None, "error": str(exc)}
        await _log(
            "transfer_sending_variance",
            recipient,
            subject,
            result,
            reference=transfer_reference,
        )


async def send_counter_pricing_mismatch(
    *,
    order_number: str,
    display_number: str | None,
    branch_name: str,
    business_date: str,
    pricing_status: str,
    server_total: str,
    client_total: str,
    bundle_hash: str | None,
    differences: list[dict[str, Any]],
) -> None:
    """Tell engineering a synced counter sale did not re-price to its receipt.

    The register priced the sale locally and printed it; the server re-priced
    it against the bundle it cited (or, for `unverified`, against current data
    because the bundle was unknown) and got different figures. The receipt is
    a tax invoice, so the books were set to it — this is the alarm that the
    engine and its Swift port drifted, never a silent fix. Each ``differences``
    entry carries ``field``, ``server`` and ``client`` (formatted strings).
    Always English; links to the order in the admin console.
    """
    shown = display_number or order_number
    subject = f"Counter pricing {pricing_status} — {shown} · {branch_name}"
    for recipient in COUNTER_PRICING_ALERT_RECIPIENTS:
        try:
            html = _render(
                "counter_pricing_mismatch.html",
                recipient_email=recipient,
                locale="en",
                order_number=order_number,
                display_number=shown,
                branch_name=branch_name,
                business_date=business_date,
                pricing_status=pricing_status,
                server_total=server_total,
                client_total=client_total,
                bundle_hash=bundle_hash or "—",
                differences=differences[:50],
                admin_order_url=_admin_order_url(order_number),
            )
            result = await _send_async(recipient, subject, html)
        except Exception as exc:
            logger.error(
                "counter_pricing_mismatch render/send failed for %s to %s: %s",
                order_number,
                recipient,
                exc,
                exc_info=True,
            )
            result = {"status": "failed", "resend_id": None, "error": str(exc)}
        await _log("counter_pricing_mismatch", recipient, subject, result, order_number)


async def send_purchase_order_receiving_variance(
    *,
    purchase_order_id: str,
    purchase_order_reference: str,
    supplier_name: str,
    branch_name: str,
    business_date: str,
    received_by: str,
    lines: list[dict[str, Any]],
) -> None:
    """Tell the office a purchase order was received with a short/excess variance —
    at least one line arrived in a different quantity than was ordered. Modelled on
    ``send_transfer_sending_variance``: fired only when ``lines`` is non-empty (the
    caller passes just the varying lines), always English, links to the PO in the
    admin console.

    Each ``lines`` entry carries ``item_name``, ``ordered`` and ``received`` (both
    formatted strings) plus an optional ``reason``; the template shows the signed
    delta itself."""
    if not lines:
        return
    subject = (
        f"Purchase order receiving variance — {purchase_order_reference} · "
        f"{supplier_name} → {branch_name}"
    )
    for recipient in TRANSFER_VARIANCE_RECIPIENTS:
        try:
            html = _render(
                "purchase_order_receiving_variance.html",
                recipient_email=recipient,
                locale="en",
                purchase_order_reference=purchase_order_reference,
                supplier_name=supplier_name,
                branch_name=branch_name,
                business_date=business_date,
                received_by=received_by,
                lines=lines,
                admin_purchase_order_url=_admin_purchase_order_url(purchase_order_id),
            )
            result = await _send_async(recipient, subject, html)
        except Exception as exc:
            logger.error(
                "purchase_order_receiving_variance render/send failed for %s to %s: %s",
                purchase_order_reference,
                recipient,
                exc,
                exc_info=True,
            )
            result = {"status": "failed", "resend_id": None, "error": str(exc)}
        await _log(
            "purchase_order_receiving_variance",
            recipient,
            subject,
            result,
            reference=purchase_order_reference,
        )


#: The words the owner reads for `availability_service.REASON_*`.
_AUTO_AVAILABILITY_REASONS = {
    "stock_depleted": "Not enough stock for one sale",
    "stock_recovered": "Stock recovered",
    "removed_from_recipe": "Removed from recipe",
    "feature_disabled": "Feature disabled",
}


def _movement_row(movement: dict | None) -> dict | None:
    """One ledger line as the email prints it, with a link to what caused it."""
    if not movement:
        return None
    if movement.get("order_number"):
        url = _admin_order_url(movement["order_number"])
    elif movement.get("purchase_order_id"):
        url = _admin_purchase_order_url(movement["purchase_order_id"])
    else:
        url = _admin_inventory_transaction_url(movement["transaction_id"])
    at = movement.get("at")
    quantity = Decimal(str(movement.get("quantity") or 0))
    return {
        "type": str(movement.get("type") or "").replace("_", " ").capitalize(),
        "reference": movement.get("order_number") or movement.get("reference"),
        "quantity": f"{quantity:+.2f}",
        "at": at.astimezone(TZ).strftime("%d %b %Y, %H:%M") if at else "",
        "actor": movement.get("actor") or "system",
        "url": url,
    }


def _auto_availability_audiences(
    branches: list[dict[str, Any]],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Each recipient with the branch sections they are owed, in input order.

    An `AUTO_AVAILABILITY_RECIPIENTS` address gets every branch; a per-branch
    address only its own. An address on both lists still gets one email."""
    audiences: dict[str, list[dict[str, Any]]] = {}
    for recipient in AUTO_AVAILABILITY_RECIPIENTS:
        audiences.setdefault(recipient, list(branches))
    for b in branches:
        for recipient in AUTO_AVAILABILITY_BRANCH_RECIPIENTS.get(
            b.get("branch_reference") or "", ()
        ):
            owed = audiences.setdefault(recipient, [])
            if not any(o is b for o in owed):
                owed.append(b)
    return [(r, owed) for r, owed in audiences.items() if owed]


async def send_auto_availability_change(*, branches: list[dict[str, Any]]) -> None:
    """Tell people what the system changed in one sweep — ONE email per
    recipient for the whole sweep, never one per branch or per item. A
    recipient sees every branch they are owed (`_auto_availability_audiences`):
    all of them, or only their own. Always English; links go to the
    English-only admin console.

    Each ``branches`` entry is ``{branch_name, branch_reference, changes}``;
    each change carries ``direction`` ("OFF"/"ON"), ``kind``, ``name``,
    ``reason`` (an ``availability_service.REASON_*``) and ``items``: the
    triggering produced goods, each with ``name``, current branch ``on_hand``
    and its latest ``movement`` (a dict from ``auto_availability_service``, or
    None)."""
    branches = [b for b in branches if b.get("changes")]
    if not branches:
        return

    def row(change: dict[str, Any]) -> dict[str, Any]:
        return {
            **change,
            "reason_label": _AUTO_AVAILABILITY_REASONS.get(
                change.get("reason") or "", change.get("reason") or ""
            ),
            # Not "items": Jinja would resolve `change.items` to dict.items().
            "triggers": [
                {
                    "name": item.get("name"),
                    "on_hand": f"{Decimal(str(item.get('on_hand') or 0)):.2f}",
                    # Blank when unknown (an ON change, or no recipe quantity).
                    "per_sale": (
                        f"{Decimal(str(item['per_sale'])).normalize():f}"
                        if item.get("per_sale")
                        else ""
                    ),
                    "movement": _movement_row(item.get("movement")),
                }
                for item in change.get("items") or []
            ],
        }

    for recipient, owed in _auto_availability_audiences(branches):
        every = [change for b in owed for change in b["changes"]]
        offs = sum(1 for change in every if change.get("direction") == "OFF")
        ons = len(every) - offs
        parts = [
            f"{offs} off sale" if offs else "",
            f"{ons} back on sale" if ons else "",
        ]
        names = ", ".join(b["branch_name"] for b in owed)
        subject = f"Auto availability — {names}: " + ", ".join(p for p in parts if p)
        sections = [
            {
                "branch_name": b["branch_name"],
                "branch_reference": b.get("branch_reference"),
                "changes": [row(change) for change in b["changes"]],
            }
            for b in owed
        ]
        try:
            html = _render(
                "auto_availability_change.html",
                recipient_email=recipient,
                locale="en",
                branches=sections,
                change_count=len(every),
            )
            result = await _send_async(recipient, subject, html)
        except Exception as exc:
            logger.error(
                "auto_availability_change render/send failed for %s to %s: %s",
                names,
                recipient,
                exc,
                exc_info=True,
            )
            result = {"status": "failed", "resend_id": None, "error": str(exc)}
        await _log("auto_availability_change", recipient, subject, result)


async def send_order_packed(order: OrderResponse) -> None:
    """
    The box is finished.

    Worth an email for a collection order — it is the "come and get it" — and
    for a delivery in an area a third party covers, where "packed" is the last
    thing anybody will tell us and so the last email the customer would ever
    get. Not worth one for a delivery we book ourselves: there, packed means the
    box is on a shelf waiting for a rider, and the news the customer wants is
    the next event, when somebody is actually carrying it. Sending both turns
    the useful email into the second of two.

    The decision is `should_send_packed`, so it is one function to test rather
    than an `if` at each of the two call sites.
    """
    is_pickup = order.delivery_method.value == "pickup"
    await _send_order_email(
        order,
        template=PACKED_TEMPLATE,
        subject=_subject(
            "packed.subject_pickup" if is_pickup else "packed.subject_delivery",
            order,
        ),
    )


PACKED_TEMPLATE = "order_packed.html"

#: Statuses in which the box demonstrably exists, so a packed email is still a
#: true thing to say.
#:
#: `undelivered` is in here, and that is not an oversight: a rider carried the
#: box to a door and brought it back, which is about as packed as an order gets.
#: An order moved to a third party out of `undelivered` is exactly the customer
#: who has heard nothing and is owed something.
_PACKED_OR_LATER = frozenset(
    {
        OrderStatusEnum.PACKED,
        OrderStatusEnum.OUT_FOR_DELIVERY,
        OrderStatusEnum.UNDELIVERED,
    }
)


async def already_sent(order_number: str | None, template: str) -> bool:
    """
    Whether this order has already had this email, successfully, at least once.

    Read on its own session because that is where the rows are: the journal is
    written through `AsyncSessionFactory` so an entry survives a rolled-back
    request, and a caller's transaction is the wrong place to ask.

    **The suffix comes off.** `_send_order_email` logs
    `template.removesuffix(".html")`, so the column holds `order_packed` and a
    query for `order_packed.html` matches nothing — which would make this
    function answer "never sent" for every order ever sent one. Stripped here
    from the same constant the sender uses, rather than by writing the short
    form out a second time, so the two cannot drift apart.

    **Fails open.** A database we cannot reach answers "no", so the email goes.
    The two failures are not symmetric: a duplicate is an annoyance, and a
    silently dropped packed email is a customer who hears nothing between paying
    and their doorbell — which is the whole thing `repair_after_reassignment`
    exists to prevent.
    """
    if not order_number:
        return False
    try:
        async with AsyncSessionFactory() as db:
            found = (
                await db.execute(
                    select(EmailLog.id)
                    .where(
                        EmailLog.order_number == order_number,
                        EmailLog.template == template.removesuffix(".html"),
                        EmailLog.status == "sent",
                    )
                    .limit(1)
                )
            ).first()
        return found is not None
    except Exception as exc:  # pragma: no cover — defensive
        logger.error("EmailLog lookup failed for %s: %s", order_number, exc)
        return False


async def reference_sent(reference: str | None, template: str) -> bool:
    """`already_sent` for an email that is about something other than an order —
    matched on `reference` instead of `order_number`. Fails open the same way."""
    if not reference:
        return False
    try:
        async with AsyncSessionFactory() as db:
            found = (
                await db.execute(
                    select(EmailLog.id)
                    .where(
                        EmailLog.reference == reference,
                        EmailLog.template == template.removesuffix(".html"),
                        EmailLog.status == "sent",
                    )
                    .limit(1)
                )
            ).first()
        return found is not None
    except Exception as exc:  # pragma: no cover — defensive
        logger.error("EmailLog lookup failed for %s: %s", reference, exc)
        return False


async def sent_to_recently(
    recipient: str | None, templates: tuple[str, ...], *, since: datetime
) -> bool:
    """Whether *recipient* was successfully sent any of *templates* since *since*.

    Case-insensitive on the address, since the journal holds whatever casing the
    sender used. Fails open, like `already_sent`: an unreachable journal means
    the email goes."""
    if not recipient:
        return False
    try:
        async with AsyncSessionFactory() as db:
            found = (
                await db.execute(
                    select(EmailLog.id)
                    .where(
                        func.lower(EmailLog.recipient) == recipient.strip().lower(),
                        EmailLog.template.in_(
                            [name.removesuffix(".html") for name in templates]
                        ),
                        EmailLog.status == "sent",
                        EmailLog.sent_at >= since,
                    )
                    .limit(1)
                )
            ).first()
        return found is not None
    except Exception as exc:  # pragma: no cover — defensive
        logger.error("EmailLog lookup failed for %s: %s", recipient, exc)
        return False


async def should_send_packed(order: OrderResponse) -> bool:
    """
    Whether `packed` is news for this order. See `send_order_packed`.

    Two reasons it might not be. The order is carried by a courier we book, so
    the news worth an email is the next event rather than this one. Or this
    order has been through `packed` before — which it now can be, since
    `undelivered` leads back there for a second attempt, and a customer who is
    told twice that their cake is boxed learns nothing the second time.
    """
    if order.delivery_method.value != "pickup" and (
        order.fulfilment is not None and order.fulfilment.courier_managed
    ):
        return False
    return not await already_sent(order.order_number, PACKED_TEMPLATE)


async def send_order_out_for_delivery(order: OrderResponse) -> None:
    await _send_order_email(
        order,
        template="order_out_for_delivery.html",
        subject=_subject("otw.subject", order),
    )


async def send_order_delivered(order: OrderResponse) -> None:
    is_pickup = order.delivery_method.value == "pickup"
    await _send_order_email(
        order,
        template="order_delivered.html",
        subject=_subject(
            "delivered.subject_pickup" if is_pickup else "delivered.subject_delivery",
            order,
        ),
    )


def _refund_context(order: OrderResponse) -> dict[str, Any]:
    """
    What to say about the money, for the two emails that carry bad news.

    Three states and they are genuinely different to somebody holding a bank
    statement:

    * a **figure we have sent** — named, so it can be checked, and qualified so
      that "why is it less than I paid" is answered before it is asked;
    * a **promise**, when the order was paid for but the gateway would not take
      the refund. Says the outcome without inventing a number;
    * **nothing**, when nothing was ever charged. Telling somebody a refund is
      coming when no money was taken generates a support email a week later.

    `was_paid` keeps its old meaning: a card order that got as far as a payment
    handle. An order cancelled out of `created` or `payment_failed` never
    charged anybody.
    """
    return {
        "refund_amount": _money(order.refunded_amount)
        if order.refunded_amount
        else None,
        "was_paid": bool(order.payment_id) and order.payment_method != "cod",
    }


async def send_order_undelivered(order: OrderResponse) -> None:
    await _send_order_email(
        order,
        **_refund_context(order),
        template="order_undelivered.html",
        subject=_subject("undelivered.subject", order),
    )


async def send_payment_failed(order: OrderResponse) -> None:
    await _send_order_email(
        order,
        template="payment_failed.html",
        subject=_subject("failed.subject", order),
    )


async def send_refund_notification(order: OrderResponse) -> None:
    """The order was refunded in full.

    Names everything sent back rather than the order's total: an admin's full
    refund keeps the delivery fee, so the two can differ. The total is only the
    fallback for a gateway that reported a refund without a figure.
    """
    await _send_order_email(
        order,
        template="order_refunded.html",
        subject=_subject("refunded.subject", order),
        refund_amount=_money(order.refunded_amount or order.total),
    )


async def send_partial_refund_notification(
    order: OrderResponse, *, amount: Decimal
) -> None:
    """Part of the order's money went back. `amount` is this refund alone — the
    line the customer will see on their statement — not the running total."""
    await _send_order_email(
        order,
        template="order_partially_refunded.html",
        subject=_subject("part_refund.subject", order),
        refund_amount=_money(amount),
    )


async def send_order_cancelled(order: OrderResponse) -> None:
    await _send_order_email(
        order,
        template="order_cancelled.html",
        subject=_subject("cancelled.subject", order),
        **_refund_context(order),
    )


#: Order status -> the email it earns, if any. Statuses absent from this map are
#: silent on purpose: `created` is answered by the checkout page itself, and
#: `disputed` is a conversation with a bank rather than with a customer.
_EMAIL_FOR_STATUS = {
    "confirmed": send_order_confirmation,
    "packed": send_order_packed,
    "out_for_delivery": send_order_out_for_delivery,
    "delivered": send_order_delivered,
    "undelivered": send_order_undelivered,
    "cancelled": send_order_cancelled,
    "payment_failed": send_payment_failed,
    # `refunded` is deliberately absent, and `send_refund_notification` is
    # deliberately still here.
    #
    # The refund is now told inside the cancellation or the undelivered notice —
    # the moment the customer actually wants to know about it. Sending a second
    # email when the status later reaches `refunded` would be the same news
    # twice, and the second one always lands after they have already written in
    # to ask where their money is.
    #
    # The function survives because a refund made by hand in a gateway dashboard
    # against an order that was never cancelled here still has nothing else to
    # announce it. Nothing calls it automatically.
}


async def notify_status_change(order: OrderResponse) -> str | None:
    """
    Send whichever email this order's current state earns.

    One entry point rather than a `match` at every call site. Three places move
    an order — the admin's status endpoint, Stripe's webhooks and the couriers'
    — and before this each of them decided independently which emails existed,
    which is why a courier marking an order delivered sent nothing at all.

    Returns the name of the event it acted on, or None when the state is
    deliberately silent. Never raises: `_send_order_email` swallows its own
    failures, so a caller can await this inside the transaction that moved the
    order.
    """
    # A counter sale earns nothing, whatever its status. Checked here as well as
    # in `_send_order_email` so the return value is the truth: reporting
    # "confirmed" for an email nobody sent would make this function's answer
    # useless to a caller trying to log what happened. (A custom order's finer
    # per-template rule is applied in the funnel.)
    if channels.policy_for(order.source).customer_email_templates == frozenset():
        return None

    # A failed handover used to be checked here, ahead of the map, because it
    # was not a status — it lived on the courier record while the order still
    # read `out_for_delivery`. It is `OrderStatusEnum.UNDELIVERED` now, so it is
    # in the map with everything else and there is one path again. Two paths was
    # how the same order could earn two emails, or none.
    status = order.status.value
    handler = _EMAIL_FOR_STATUS.get(status)
    if handler is None:
        return None
    if handler is send_order_packed and not await should_send_packed(order):
        logger.info(
            "Packed email skipped for %s — a rider will be the news", order.order_number
        )
        return None
    await handler(order)
    return status


async def notify_order(db, order) -> None:
    """
    `notify_status_change` for a caller holding the ORM row rather than the
    response model — which is the couriers, since a webhook arrives with a
    delivery record and works back to the order from it, and the register.

    **Sent after *db* commits, not awaited inside it** (`app.core.post_commit`).
    Every caller has just moved the order inside a transaction that holds it —
    a courier webhook its delivery and order rows, the register's pack the
    branch's inventory lock for a channel that consumes at packing — and a
    Resend round-trip awaited there is one everybody queued on those rows
    waits behind. The response is built here, inside the transaction, so the
    email describes what was committed; a rollback sends nothing.

    The row is re-read with the mailer's own load options rather than used as
    handed over. A courier selects an order to move its status, not to write
    about it, and an order selected without `items` used to take the whole email
    down with a `MissingGreenlet` that nothing but this function's own `except`
    ever saw. The reload is one query and it removes the class of bug.

    The import is deferred because `order_service` imports this module's package
    at load time and a top-level import here would close the cycle. It is the
    only one in this file, and it is here rather than at each courier so there
    is one of it.
    """
    from app.services.orders import order_service

    try:
        loaded = await order_service.get_for_notification(db, order.id) or order
        response = await order_service.to_response(db, loaded)
    except Exception as exc:  # pragma: no cover — defensive
        # A courier push that moved an order must not be rejected because we
        # could not write about it. Lalamove would retry the whole event for a
        # day; noon Send would not retry at all.
        logger.error(
            "Could not notify %s about its new status: %s",
            getattr(order, "order_number", "?"),
            exc,
            exc_info=True,
        )
        return
    await post_commit.defer(
        db,
        lambda: notify_status_change(response),
        name=f"status-email:{response.order_number}:{response.status.value}",
    )


async def repair_after_reassignment(db, order) -> str | None:
    """
    Make good the email a reassignment leaves owing.

    Emails hang off status transitions, and moving an order to a different
    courier is not one — so by default a reassignment sends nothing. That is the
    right answer for three of the four directions, and wrong for one.

    `should_send_packed` suppresses the packed email for an order we book
    ourselves, on the sound reasoning that the news worth having is the next
    event: a rider actually carrying the box. Move that order onto a third party
    at `packed` and the next event never comes — nobody reports back from a
    third-party zone — so the customer hears nothing at all between paying and
    their doorbell. The suppressed email has to be sent late rather than never.

    The other three need nothing. Third party to a courier: the packed email
    already went, and `out_for_delivery` with a tracking link is the next news.
    Between the two couriers: suppressed on both sides, so there is nothing
    owing.

    Idempotent through `already_sent`, which is also what stops this racing the
    ordinary packed email on an order that is about to get one anyway.

    Never raises. A reassignment has already cancelled one booking and made
    another, and failing that on a mail server would be the worst outcome
    available.
    """
    from app.services.orders import order_service

    try:
        loaded = await order_service.get_for_notification(db, order.id) or order
        if loaded.status not in _PACKED_OR_LATER:
            return None
        payload = await order_service.to_response(db, loaded)
        if not await should_send_packed(payload):
            return None
        await send_order_packed(payload)
        logger.info(
            "Sent %s the packed email it never got — it is no longer carried by "
            "a courier that reports back",
            payload.order_number,
        )
        return "packed"
    except Exception as exc:  # pragma: no cover — defensive
        logger.error(
            "Could not repair the packed email for %s: %s",
            getattr(order, "order_number", "?"),
            exc,
            exc_info=True,
        )
        return None


# ─── User emails ──────────────────────────────────────────────────────────────


async def _send_user_email(
    template: str, email: str, subject: str, *, locale: str, **context
) -> None:
    """
    `_send_order_email` for the emails that have no order behind them.

    The same funnel guarantee, restated because these are awaited inline from
    auth endpoints: a Jinja error here must be journalled as a failed email,
    not become a 500 on a registration that already created the account.
    Before this wrapper the render ran bare, which was survivable only because
    `BackgroundTasks` hid the exception after the response — the policy at the
    top of this file removes that hiding place, so the funnel has to actually
    never raise.
    """
    try:
        html = _render(template, recipient_email=email, locale=locale, **context)
        result = await _send_async(email, subject, html)
    except Exception as exc:
        logger.error(
            "%s render/send failed for %s: %s", template, email, exc, exc_info=True
        )
        result = {"status": "failed", "resend_id": None, "error": str(exc)}
    await _log(template.removesuffix(".html"), email, subject, result)


async def send_with_attachment(
    recipient: str,
    subject: str,
    html: str,
    *,
    filename: str,
    content: bytes,
    template: EmailTemplate,
    cc: list[str] | None = None,
    order_number: str | None = None,
) -> dict:
    """
    Send one email carrying a single binary attachment, and journal it.

    Callers: the daily sales report (a spreadsheet the owner opens rather than
    a templated order mail) and a custom order's invoice (a PDF, copied to the
    owners and journalled against the order so its screen lists it). Runs the
    blocking Resend call off the event loop like the rest of this module and
    never raises — an email that fails to send is a logged failure, not an
    exception in whatever sent it.
    """
    import base64

    encoded = base64.b64encode(content).decode("ascii")
    result = await _send_async(
        recipient,
        subject,
        html,
        [{"filename": filename, "content": encoded}],
        cc=cc,
    )
    await _log(template, recipient, subject, result, order_number, cc=cc)
    return result


async def send_welcome(email: str, locale: str = "en") -> None:
    """
    Welcome. In the language they signed up in.

    There is no order to read a locale off, so the caller passes the one the
    request arrived on. It defaults rather than being required, because a signup
    must not fail over a missing parameter.
    """
    t = translator(locale)
    await _send_user_email("welcome.html", email, t("welcome.subject"), locale=locale)


async def send_password_reset(email: str, reset_token: str, locale: str = "en") -> None:
    t = translator(locale)
    reset_link = (
        f"{settings.WEB_URL.rstrip('/')}/{locale}/reset-password?token={reset_token}"
    )
    await _send_user_email(
        "password_reset.html",
        email,
        f"{t('reset.subject')} — Melting Moments",
        locale=locale,
        reset_link=reset_link,
    )


# ─── Watching the journal ─────────────────────────────────────────────────────


async def report_failed_sends(db, now: datetime | None = None) -> int:
    """
    Make a quiet outage loud. Returns how many sends failed in the last day.

    Monitoring, deliberately not a resend, because this journal cannot support
    an honest one:

    * `email_logs` stores no payload. An order email could be rebuilt from its
      `order_number`, but a password reset cannot — the token was minted in the
      request and never stored — and rebuilding "most" templates means a sweep
      whose behaviour depends on which email failed.
    * There is no attempts column and no claimed/retrying status, so a resend
      that failed again would be picked up every hour forever, and a resend
      that succeeded would race the row's status update: nothing makes
      "failed → resent" atomic, and the failure mode of that race is the same
      customer getting the same email twice. A missed email embarrasses us
      once; a double refund notification generates a support thread.

    So the sweep only counts and shouts. `logger.error` is the alerting
    channel this deployment actually watches, and one line an hour naming the
    templates is enough for a person to notice a Resend outage the day it
    happens rather than in a table nobody reads. Takes the caller's session —
    it writes nothing, so it has no need of its own.
    """
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=1)
    rows = (
        await db.execute(
            select(EmailLog.template, func.count())
            .where(EmailLog.status == "failed", EmailLog.sent_at >= cutoff)
            .group_by(EmailLog.template)
        )
    ).all()
    total = sum(count for _, count in rows)
    if total:
        logger.error(
            "%d email send(s) failed in the last 24h (%s) — these were never "
            "delivered and will not be retried; check email_logs and the "
            "Resend dashboard",
            total,
            ", ".join(f"{template}: {count}" for template, count in rows),
        )
    return total
