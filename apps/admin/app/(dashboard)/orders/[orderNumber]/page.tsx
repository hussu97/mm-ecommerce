'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { useParams } from 'next/navigation';
import Link from 'next/link';
import { ordersApi, ApiError } from '@/lib/api';
import type {
  FulfilmentOptions,
  FulfilmentProvider,
  FulfilmentQuote,
  Order,
  OrderDelivery,
  OrderEconomics,
  OrderStatus,
} from '@/lib/types';
import type { Schemas } from '@mm/types';

// The admin order-details enrichment (branch + unified timeline + marketplace
// payment type) comes from the generated contract (rule 8), not the hand-written
// types, since it is new.
type OrderAdminDetails = Schemas['OrderAdminDetails'];
type TimelineEntry = Schemas['OrderTimelineEntry'];
type OrderInventoryConsumption = Schemas['OrderInventoryConsumptionResponse'];
import { Badge, Button } from '@/components/ui';
import { CourierLogo } from '@/components/orders/CourierLogo';
import { useConfirm, useToast } from '@/components/ui/feedback';
import { cn, formatCurrency, formatDateTime, interactiveRowClass } from '@/lib/utils';
import { nextRewardLabel, shownOrderNumber } from '@/lib/order-display';

import {
  normalizeAddressSnapshot,
  MOVABLE_STATUSES,
  canCancel,
  canRefund,
  isSettled,
  STATUS_LABEL,
  STATUS_STEPS,
  STATUS_VARIANT,
  humanizeCancelReason,
  promisedFor,
  recipientName,
  stampFor,
} from './order-status';
import { ChangeFulfilmentDialog } from './components/ChangeFulfilmentDialog';
import { RefundDialog } from './components/RefundDialog';
import { DeliveryPanel } from './components/DeliveryPanel';
import { OrderPnlPanel } from '@/components/orders/PnlBreakdown';
import { PROVIDER_LABEL } from './components/courier-labels';
import { useAuth } from '@/lib/auth-context';
import { holdsPermission } from '@/lib/nav';
import { useCustomOrder } from '@/components/custom-orders/useCustomOrder';
import {
  CustomDeliveryCard,
  CustomInvoiceCard,
  CustomOrderActionBar,
  CustomOrderDetailsCard,
  CustomRecipeCard,
} from '@/components/custom-orders/CustomOrderPanels';

/**
 * A status word made human. Ours arrive `snake_case` (`out_for_delivery`); a
 * marketplace's are verbatim and may be `camelCase` or spaced. Split on both,
 * then sentence-case — enough to read for any origin without a per-word table
 * (the marketplace vocabulary is open by design).
 */
function humanizeStatus(status: string): string {
  const spaced = status
    .replace(/_/g, ' ')
    .replace(/([a-z])([A-Z])/g, '$1 $2')
    .trim();
  return spaced ? spaced.charAt(0).toUpperCase() + spaced.slice(1).toLowerCase() : status;
}

export default function OrderDetailPage() {
  const toast = useToast();
  const confirmDialog = useConfirm();
  const { orderNumber } = useParams<{ orderNumber: string }>();
  const [order, setOrder] = useState<Order | null>(null);
  const [delivery, setDelivery] = useState<OrderDelivery | null>(null);
  // What the shop kept. Admin-only and its own request, so a screen that fails
  // to load it still shows the order. Read now only for the refund cap
  // (`refundable_remaining`); the order's margin is the P&L panel below.
  const [economics, setEconomics] = useState<OrderEconomics | null>(null);
  // Admin-only enrichment: the fulfilling branch, the marketplace payment type,
  // and the unified status timeline (MM lifecycle + the marketplace's own trace).
  // Its own request, like economics — context, not the page.
  const [details, setDetails] = useState<OrderAdminDetails | null>(null);
  const [inventoryConsumption, setInventoryConsumption] = useState<OrderInventoryConsumption | null>(null);
  const [returnProportion, setReturnProportion] = useState('1');
  const inventoryReturnAttempt = useRef<{ signature: string; key: string } | null>(null);
  const [loading, setLoading] = useState(true);
  const [actionLoading, setActionLoading] = useState(false);
  const [notes, setNotes] = useState('');
  const [error, setError] = useState('');
  // The refund dialog: open flag, its in-flight state, and the last server
  // refusal to show inside it (an over-cap amount, a gateway that declined).
  const [refundOpen, setRefundOpen] = useState(false);
  const [refundBusy, setRefundBusy] = useState(false);
  const [refundError, setRefundError] = useState<string | null>(null);
  // Where this order may go. Non-null means the dialog is open — it is fetched
  // on opening rather than with the order, because every answer in it depends
  // on where the order is right now and a value cached from page load would be
  // stale by exactly the amount that matters.
  const [options, setOptions] = useState<FulfilmentOptions | null>(null);
  // The courier picked in the dialog, and its price. The quote is what will be
  // booked and nothing else.
  const [target, setTarget] = useState<FulfilmentProvider | null>(null);
  const [quote, setQuote] = useState<FulfilmentQuote | null>(null);
  // A courier that would not price the job — out of range, unreachable. Shown
  // in the dialog rather than as a toast, because it is an answer about the
  // option they just picked and belongs next to it.
  const [quoteError, setQuoteError] = useState<string | null>(null);
  // Set when a quote lapsed and a fresh one replaced it mid-dialog, so the
  // second confirm is visibly a second decision rather than the same click
  // going through at a different number.
  const [quoteExpired, setQuoteExpired] = useState(false);
  // Bumped to re-read everything the page shows about the order — after a
  // custom-order action (pack, cancel, a courier, an edit), which moves the
  // status, the timeline, the courier record and the P&L all at once.
  const [reloadTick, setReloadTick] = useState(0);
  const reloadOrder = useCallback(() => setReloadTick(t => t + 1), []);

  useEffect(() => {
    ordersApi.get(orderNumber)
      .then(o => { setOrder(o); })
      .catch(() => setError('Order not found.'))
      .finally(() => setLoading(false));
  }, [orderNumber, reloadTick]);

  // A custom order is driven from here too: its own record carries the API's
  // `actions` (pack, collected, cancel, courier, edits, invoice). Read only for
  // a custom order, and only by someone who may manage them — the endpoints
  // behind it need `orders.custom.manage`, where this page needs `orders.read`.
  const { user } = useAuth();
  const isCustomOrder = order?.source === 'custom';
  const canManageCustom = holdsPermission('orders.custom.manage', user);
  const custom = useCustomOrder(isCustomOrder && canManageCustom ? orderNumber : null, reloadOrder);

  // A fulfilment record is only ever opened for delivery orders, so asking for
  // one on a pickup order — every POS check included — is a guaranteed 404.
  // Delivery orders placed before fulfilment was tracked still 404, hence the
  // catch: that one is genuinely expected and not worth logging.
  const isDeliveryOrder = order?.delivery_method === 'delivery';

  const loadDelivery = useCallback(() => {
    if (!isDeliveryOrder) return;
    ordersApi.getDelivery(orderNumber)
      .then(setDelivery)
      .catch(err => { if (!(err instanceof ApiError && err.status === 404)) console.error(err); });
  }, [orderNumber, isDeliveryOrder]);

  useEffect(() => { loadDelivery(); }, [loadDelivery, reloadTick]);

  // ── while somebody is on their way ────────────────────────────────────────
  //
  // A distance is only useful if it moves. Fetched once, the card would say
  // "~4.2 km away" for as long as the tab stayed open, and the number would go
  // from helpful to actively misleading without changing.
  //
  // Only while there is a driver still coming to the branch — the one state in
  // which the figure exists at all — so an order sitting on somebody's second
  // monitor all afternoon is not polling for a delivery that finished at noon.
  // Half a minute, against a position the server refreshes each minute.
  const isDriverInbound = delivery?.driver_distance_km !== null && delivery !== null;
  useEffect(() => {
    if (!isDriverInbound) return;
    const timer = setInterval(loadDelivery, 30_000);
    return () => clearInterval(timer);
  }, [isDriverInbound, loadDelivery]);

  // Reloaded alongside the order rather than once: a refund, a re-dispatch or a
  // courier finally invoicing all move the net, and a stale figure here is
  // worse than none — somebody would price against it.
  // The notes box is seeded once: a reload after an action must not throw away
  // a note somebody is halfway through typing.
  const notesSeeded = useRef(false);
  useEffect(() => {
    ordersApi.details(orderNumber)
      .then(d => {
        setDetails(d);
        if (!notesSeeded.current) {
          notesSeeded.current = true;
          setNotes(d.admin_notes ?? '');
        }
      })
      .catch(() => setDetails(null));
  }, [orderNumber, reloadTick]);

  useEffect(() => {
    ordersApi.getEconomics(orderNumber).then(setEconomics).catch(() => setEconomics(null));
  }, [orderNumber, order?.status, order?.refunded_amount, delivery?.cost_total, reloadTick]);

  useEffect(() => {
    if (!order?.id) return;
    ordersApi.inventoryConsumption(order.id)
      .then(setInventoryConsumption)
      .catch(() => setInventoryConsumption(null));
  }, [order?.id, order?.status, reloadTick]);

  async function recordInventoryReturn(
    disposition: 'restock' | 'waste' | 'no_inventory_effect',
  ) {
    if (!order?.id) return;
    const proportion = Number(returnProportion);
    if (!(proportion > 0 && proportion <= 1)) {
      toast.error('Return proportion must be greater than 0 and at most 1.');
      return;
    }
    const label = disposition === 'restock' ? 'restock returned items' : disposition === 'waste' ? 'record returned items as waste' : 'record no stock effect';
    if (!(await confirmDialog({
      title: 'Record inventory disposition',
      message: `This will ${label} for ${Math.round(proportion * 100)}% of the original immutable consumption. Historical recipe and cost snapshots will be used.`,
      confirmLabel: 'Record disposition',
      danger: disposition === 'waste',
    }))) return;
    setActionLoading(true);
    try {
      const signature = `${order.id}:${disposition}:${proportion}`;
      if (inventoryReturnAttempt.current?.signature !== signature) {
        inventoryReturnAttempt.current = {
          signature,
          key: `admin-order-return:${crypto.randomUUID()}`,
        };
      }
      await ordersApi.inventoryReturn(
        order.id,
        disposition,
        String(proportion),
        inventoryReturnAttempt.current.key,
      );
      inventoryReturnAttempt.current = null;
      setInventoryConsumption(await ordersApi.inventoryConsumption(order.id));
      toast.success('Inventory disposition recorded.');
    } catch (err) {
      toast.error(err instanceof ApiError ? err.message : 'Could not record inventory disposition.');
    } finally {
      setActionLoading(false);
    }
  }

  async function updateStatus(newStatus: OrderStatus) {
    if (!order) return;
    // Cancelling a `created` order goes through on the first click — the payment
    // has not been captured, so nothing is refunded and the customer is likely
    // still on the phone. It is the one status the counter cancels without a
    // second look.
    //
    // A paid website order is not that. From `confirmed` on the card is charged,
    // so cancelling refunds it (and, once `arrived_at_pos`/`packed`, restocks
    // the box) — the same weight as the undelivered write-off below — and it
    // must ask first. Scoped to our own orders: a marketplace cancel is GrubOps
    // force-cancel, not a refund of ours, and keeps its old single-click path.
    const isPaidWebsiteCancel =
      newStatus === 'cancelled' &&
      !isAggregator &&
      (order.status === 'confirmed' ||
        order.status === 'arrived_at_pos' ||
        order.status === 'packed');
    const straightThrough =
      newStatus === 'cancelled' && !isUndelivered && !isPaidWebsiteCancel;
    if (!straightThrough && !(await confirmDialog(
      // Correcting a settled order is not the same act as advancing a live
      // one, and the difference is money: cancelling refunds automatically,
      // and marking one delivered afterwards does not take the refund back.
      // Say so here rather than let somebody find it in a reconciliation.
      isSettled(order)
        ? {
            title: 'Correct this order',
            message:
              `${order.order_number} is recorded as ` +
              `"${STATUS_LABEL[order.status as OrderStatus]}". Marking it delivered ` +
              'corrects that record. Any refund already issued stays issued — ' +
              'check it before continuing.',
            confirmLabel: 'Mark delivered',
          }
      // A second attempt at a failed handover. Worth its own words because the
      // one thing that can refuse it is invisible from here: an order refunded
      // while `undelivered` was still an ending is not ours to deliver, and the
      // API says so rather than this screen guessing at it.
      : isUndelivered && newStatus === 'packed'
        ? {
            title: 'Try this order again',
            message:
              `${order.order_number} goes back to packed and a courier is asked ` +
              'for again. The customer is charged nothing more. If the order was ' +
              'already refunded this will be refused — they have their money.',
            confirmLabel: 'Try again',
          }
      // Writing one off, which is where the refund actually happens now.
      : isUndelivered && newStatus === 'cancelled'
        ? {
            title: 'Write this order off',
            message:
              `${order.order_number} is cancelled and the customer is refunded ` +
              'for the goods. The delivery and small-order fees are kept — the ' +
              'van was booked and usually already drove.',
            confirmLabel: 'Write off & refund',
          }
      // Cancelling a paid order before it is delivered — confirmed, arrived at
      // the counter, or packed. The card is charged, so this is a refund, not a
      // phone-call cancel: the customer gets their money back in full and the
      // stock returns to the shelf, and a delivery order's booked courier is
      // called off with it. Red button, because it is the same money as the
      // write-off above.
      : isPaidWebsiteCancel
        ? {
            title: 'Cancel this order',
            message:
              `${order.order_number} is cancelled and the customer is refunded ` +
              'in full. The stock goes back on the shelf' +
              (isDeliveryOrder
                ? ', and any booked courier is cancelled with it.'
                : '.'),
            confirmLabel: 'Cancel order',
            danger: true,
          }
        : {
            title: 'Change status',
            message: `Set order to "${STATUS_LABEL[newStatus]}"?`,
            confirmLabel: 'Change status',
          },
    ))) return;
    setActionLoading(true);
    try {
      const updated = await ordersApi.updateStatus(orderNumber, newStatus, notes || undefined);
      setOrder(updated);
      loadDelivery();
    } catch (err) {
      toast.error((err as Error).message);
    } finally {
      setActionLoading(false);
    }
  }

  async function doRefund(amount: number) {
    if (!order) return;
    setRefundBusy(true);
    setRefundError(null);
    try {
      const res = await ordersApi.refund(orderNumber, amount, notes || undefined);
      // The response carries the order after the refund — a partial keeps it
      // delivered with a higher `refunded_amount`, a full one comes back
      // cancelled. Setting it re-runs the economics request, keyed on status and
      // refunded_amount, so the remaining figure the dialog would reopen with is
      // fresh.
      setOrder(res.order);
      setRefundOpen(false);
      toast.success(
        res.fully_refunded
          ? `Refunded ${formatCurrency(res.refunded_now)} — order cancelled.`
          : `Refunded ${formatCurrency(res.refunded_now)}.`,
      );
    } catch (err) {
      setRefundError(err instanceof ApiError ? err.message : (err as Error).message);
    } finally {
      setRefundBusy(false);
    }
  }

  async function redispatch() {
    if (!(await confirmDialog({
      title: 'Book courier again',
      message: 'Book the courier again for this order?',
      confirmLabel: 'Book courier',
    }))) return;
    setActionLoading(true);
    try {
      setDelivery(await ordersApi.dispatchDelivery(orderNumber));
    } catch (err) {
      toast.error((err as Error).message);
    } finally {
      setActionLoading(false);
    }
  }

  async function openFulfilment() {
    setActionLoading(true);
    setQuoteExpired(false);
    setQuote(null);
    setQuoteError(null);
    setTarget(null);
    try {
      const found = await ordersApi.fulfilmentOptions(orderNumber);
      setOptions(found);
      // One option and nothing in the way is the overwhelmingly common case —
      // a third-party order going to Lalamove, or the reverse. Pricing it
      // straight away saves a click that has no decision in it.
      const only = found.targets.filter(t => t.available);
      if (only.length === 1 && !found.blocked) await pickTarget(only[0].provider);
    } catch (err) {
      toast.error((err as Error).message);
    } finally {
      setActionLoading(false);
    }
  }

  async function pickTarget(provider: FulfilmentProvider) {
    setTarget(provider);
    setQuote(null);
    setQuoteError(null);
    setQuoteExpired(false);
    setActionLoading(true);
    try {
      setQuote(await ordersApi.quoteFulfilment(orderNumber, provider));
    } catch (err) {
      setQuoteError((err as Error).message);
    } finally {
      setActionLoading(false);
    }
  }

  async function confirmFulfilment() {
    if (!target) return;
    setActionLoading(true);
    try {
      setDelivery(
        await ordersApi.reassignFulfilment(orderNumber, target, quote?.quotation_id),
      );
      // The order itself does not move — it stays `packed` until a rider
      // collects — but its history has, and the stepper reads that.
      setOrder(await ordersApi.get(orderNumber));
      setOptions(null);
      setTarget(null);
      setQuote(null);
      setQuoteExpired(false);
      toast.success(`Moved to ${PROVIDER_LABEL[target] ?? target}.`);
    } catch (err) {
      // A lapsed quotation comes back as a 409 carrying the current price.
      // Showing it and requiring another click is the whole point of the two
      // steps: nothing gets booked at a number nobody agreed to.
      const fresh = (err as ApiError)?.detail as { quote?: FulfilmentQuote } | undefined;
      if (err instanceof ApiError && err.status === 409 && fresh?.quote) {
        setQuote(fresh.quote);
        setQuoteExpired(true);
      } else {
        // Kept in the dialog rather than closed behind a toast: the message is
        // usually a reason the move was refused, and the person reading it is
        // about to pick a different courier.
        setQuoteError((err as Error).message);
      }
    } finally {
      setActionLoading(false);
    }
  }

  async function abandonBooking() {
    const exposure = options?.exposure;
    const confirmed = await confirmDialog({
      title: 'Abandon this booking?',
      message: exposure
        ? `${exposure.reason} The order stays where it is and keeps its courier, but loses the booking — so it can then be moved.`
        : 'The order keeps its courier but loses the booking, and can then be moved.',
      confirmLabel: 'Abandon booking',
    });
    if (!confirmed) return;
    setActionLoading(true);
    try {
      setDelivery(
        // The acknowledgement is a fact the API records, not a thing the dialog
        // claims — it refuses without it whenever a fee is likely.
        await ordersApi.abandonBooking(orderNumber, exposure?.will_be_charged ?? false),
      );
      setOrder(await ordersApi.get(orderNumber));
      // Re-read rather than closed: the whole point was to unblock the move, and
      // the person is still standing in the dialog waiting to make it.
      setOptions(await ordersApi.fulfilmentOptions(orderNumber));
      toast.success('Booking abandoned. This order now needs a courier.');
    } catch (err) {
      toast.error((err as Error).message);
    } finally {
      setActionLoading(false);
    }
  }

  async function saveCourierCost(cost: number | null, vatInclusive: boolean) {
    try {
      setDelivery(await ordersApi.setCourierCost(orderNumber, cost, vatInclusive));
      toast.success(cost === null ? 'Courier cost cleared' : 'Courier cost saved');
      // The P&L and economics read the new cost.
      reloadOrder();
    } catch (err) {
      toast.error((err as Error).message);
    }
  }

  async function refreshCourier() {
    setActionLoading(true);
    try {
      setDelivery(await ordersApi.refreshDelivery(orderNumber));
      const fresh = await ordersApi.get(orderNumber);
      // The status may have moved with it — a pull that finds "delivered" walks
      // the order there, and leaving the header showing "packed" would make the
      // refresh look like it did nothing.
      setOrder(fresh);
      // … and with it what a custom order may do next.
      if (fresh.source === 'custom') void custom.reload();
    } catch (err) {
      toast.error((err as Error).message);
    } finally {
      setActionLoading(false);
    }
  }

  async function saveNotes() {
    if (!order) return;
    setActionLoading(true);
    try {
      const updated = await ordersApi.updateStatus(orderNumber, order.status, notes);
      setOrder(updated);
      toast.success('Notes saved.');
    } catch (err) {
      toast.error((err as Error).message);
    } finally {
      setActionLoading(false);
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center h-48">
        <div className="w-6 h-6 border-2 border-primary border-t-transparent rounded-full animate-spin" />
      </div>
    );
  }

  if (error || !order) {
    return (
      <div className="text-sm text-red-500 font-body">{error || 'Order not found.'}</div>
    );
  }

  const isCancelled = order.status === 'cancelled';
  const isUndelivered = order.status === 'undelivered';
  // A marketplace order is fulfilled by the aggregator's own rider and its
  // status is mirrored in from GrubOps — MM does not drive it. So the shop
  // neither packs, dispatches, delivers nor marks it undelivered from here; the
  // fulfilment actions are hidden and the page is a read-only record.
  const isAggregator = order.source === 'aggregator';
  // A custom order's lifecycle is its own (pack consumes the recipe, delivery is
  // a chosen courier or collection): its buttons are the custom-order ones
  // below, and the generic status buttons, dispatch and courier reassignment —
  // which the API refuses for it — are not offered.
  const isCustom = order.source === 'custom';
  const customOrder = isCustom ? custom.order : null;
  const currentStepIdx = STATUS_STEPS.indexOf(order.status as OrderStatus);
  const promisedLabel = promisedFor(order);
  // Built here rather than in the JSX so the guard and the URL stay together:
  // a missing pin renders no button rather than a link to the middle of the sea.
  const snapshot = order.shipping_address_snapshot;
  // Coalesced across the website shape AND every marketplace's own address keys, so
  // a promoted Keeta/Noon/Careem order renders its address (and pin) instead of the
  // blank panel the fixed website key list produced.
  const address = normalizeAddressSnapshot(snapshot);
  const mapsHref =
    address.lat != null && address.lng != null
      ? `https://www.google.com/maps/search/?api=1&query=${address.lat},${address.lng}`
      : null;
  // The customer, from the order first and the address snapshot second. A
  // website order carries its name and number on the snapshot; an aggregator or
  // counter order has no snapshot and carries them on the order itself — which
  // is why an aggregator order used to show only an email here. The phone shows
  // wherever the name does, and for a Deliveroo order it already carries the
  // access code, joined onto the number server-side.
  const customerName = order.customer_name || (snapshot ? recipientName(snapshot) : null);
  const customerPhone = order.customer_phone || snapshot?.phone || null;
  // The access code joins the number only for display (Deliveroo); the type is a
  // readable label ("mobile" / "landline") beside it.
  const customerPhoneShown = customerPhone
    ? customerPhone + (order.customer_phone_access_code ? ` (Access code ${order.customer_phone_access_code})` : '')
    : null;
  // The email only when it is one — an aggregator order's may be blank, and a
  // blank line reads as a missing field rather than "no email given".
  const customerEmail = order.email && order.email.includes('@') ? order.email : null;

  return (
    <div className="max-w-3xl">
      {options && (
        <ChangeFulfilmentDialog
          options={options}
          quote={quote}
          target={target}
          expired={quoteExpired}
          busy={actionLoading}
          error={quoteError}
          onPick={pickTarget}
          onConfirm={confirmFulfilment}
          onAbandon={abandonBooking}
          onCancel={() => {
            setOptions(null);
            setTarget(null);
            setQuote(null);
            setQuoteError(null);
            setQuoteExpired(false);
          }}
        />
      )}

      {refundOpen && (
        <RefundDialog
          // The cap is the server's figure, not ours — the economics endpoint's
          // `refundable_remaining`. It defaults to 0 until economics loads, which
          // disables the confirm rather than guessing at an amount.
          remaining={economics?.refundable_remaining ?? 0}
          currency="AED"
          busy={refundBusy}
          error={refundError}
          onConfirm={doRefund}
          onCancel={() => setRefundOpen(false)}
        />
      )}

      {/* Back + header */}
      <div className="flex items-center gap-3 mb-6">
        <Link href="/orders" className="inline-flex items-center justify-center min-h-11 min-w-11 -ml-2 md:min-h-0 md:min-w-0 md:ml-0 text-gray-400 hover:text-primary transition-colors">
          <span className="material-icons text-[20px]">arrow_back</span>
        </Link>
        <div className="flex-1">
          {/* A local-first counter sale is known by the ticket the customer
              holds (`T1-0042`); the server's number sits beneath it. */}
          <h1 className="font-display text-xl text-gray-800">
            {shownOrderNumber({ order_number: order.order_number, display_number: details?.display_number })}
            {details?.pricing_status && details.pricing_status !== 'verified' && (
              <span className="ml-2 align-middle">
                <Badge variant={details.pricing_status === 'mismatch' ? 'danger' : 'warning'}>
                  pricing {details.pricing_status}
                </Badge>
              </span>
            )}
          </h1>
          <p className="text-xs text-gray-400 font-body">
            {details?.display_number && <>{order.order_number} · </>}
            {formatDateTime(order.created_at)}
          </p>
        </div>
        <Badge variant={STATUS_VARIANT[order.status]}>{order.status}</Badge>
      </div>

      {/* A rider got there and came back with the box. Said before the
          timeline, because the timeline shows a journey this order has
          stepped out of. */}
      {isUndelivered && (
        <div className="bg-red-50 border border-red-200 p-4 mb-4">
          <p className="text-[11px] font-body uppercase tracking-widest text-red-500 mb-1">Undelivered</p>
          <p className="text-sm font-body text-red-800">
            {isCustom
              ? 'A courier could not hand the order over. Choose how it goes out again below, or cancel it.'
              : 'A rider reached the address and could not hand the order over. It is paid for and still ours to deliver — re-dispatch it below, or cancel and refund.'}
          </p>
        </div>
      )}

      {/* Status timeline */}
      {!isCancelled && !isUndelivered && (
        <div className="bg-white border border-gray-200 p-4 mb-4">
          <div className="flex items-baseline justify-between mb-3">
            <p className="text-[11px] font-body uppercase tracking-widest text-gray-400">Status</p>
            {/* The promise, rendered at the precision it was made at. A
                third-party order has a date and no hour, and printing one would
                borrow a precision belonging to somebody else's van. */}
            {promisedLabel && (
              <p className="text-[11px] font-body text-gray-500">
                Estimated delivery{' '}
                <span className="text-gray-800">{promisedLabel}</span>
              </p>
            )}
          </div>
          <div className="flex items-center gap-0">
            {STATUS_STEPS.map((step, idx) => {
              const done = currentStepIdx >= idx;
              return (
                <div key={step} className="flex items-center flex-1">
                  <div className="flex flex-col items-center">
                    <div className={cn(
                      'w-7 h-7 rounded-full flex items-center justify-center text-xs font-body transition-colors',
                      done ? 'bg-primary text-white' : 'bg-gray-100 text-gray-400'
                    )}>
                      {done ? <span className="material-icons text-[14px]">check</span> : idx + 1}
                    </div>
                    <span className={cn('text-[10px] mt-1 font-body capitalize', done ? 'text-primary' : 'text-gray-400')}>
                      {STATUS_LABEL[step]}
                    </span>
                    {/* When it actually happened. A tick tells you an order got
                        somewhere; the stamp tells you when, which is the
                        question anyone opening this page at 9pm is asking. */}
                    <span className="text-[9px] mt-0.5 font-body text-gray-400 text-center leading-tight min-h-[1.2em]">
                      {stampFor(order, step)}
                    </span>
                  </div>
                  {idx < STATUS_STEPS.length - 1 && (
                    <div className={cn('flex-1 h-0.5 mx-1 mb-4', done && currentStepIdx > idx ? 'bg-primary' : 'bg-gray-100')} />
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* The full status timeline: MM's own lifecycle (who moved it, from where,
          with what note) merged with the marketplace's verbatim trace ("finding
          courier", "rider near pickup"). Only shown when there is a timeline to
          show, so a counter order with a couple of steps and a Keeta order with a
          dozen marketplace steps both render the same way. */}
      {details && details.timeline.length > 0 && (
        <div className="bg-white border border-gray-200 p-4 mb-4">
          <p className="text-[11px] font-body uppercase tracking-widest text-gray-400 mb-3">
            Status Timeline
          </p>
          <ol className="space-y-2.5">
            {details.timeline.map((e: TimelineEntry, i: number) => (
              <li key={`${e.origin}-${e.status}-${i}`} className="flex gap-3 text-sm">
                <span className="text-xs text-gray-400 font-body w-36 shrink-0 tabular-nums pt-0.5">
                  {e.at ? formatDateTime(e.at) : '—'}
                </span>
                <span
                  className={cn(
                    'mt-1.5 h-2 w-2 rounded-full shrink-0',
                    e.origin === 'marketplace' ? 'bg-secondary' : 'bg-primary',
                  )}
                />
                <div className="min-w-0">
                  <span className="text-gray-800 font-medium">{humanizeStatus(e.status)}</span>
                  <span className="ml-2 text-[10px] font-body uppercase tracking-wider text-gray-400">
                    {e.origin === 'marketplace' ? `${e.source ?? 'marketplace'} · marketplace` : (e.source ?? 'system')}
                  </span>
                  {e.actor_label && (
                    <span className="ml-1 text-xs text-gray-500">· {e.actor_label}</span>
                  )}
                  {e.note && <div className="text-xs text-gray-500 mt-0.5">{e.note}</div>}
                </div>
              </li>
            ))}
          </ol>
        </div>
      )}

      {/* A marketplace order carries its channel, its short pickup code and the
          delivery fee the customer paid the aggregator. The shop still drives it
          through our own lifecycle from here: Packed calls the rider (via GrubOps
          force-complete) and the order auto-closes to delivered a few minutes
          later; Cancel calls force-cancel. Delivery itself is the aggregator's
          rider — its name and number are shown once GrubOps assigns one. */}
      {isAggregator && (
        <div className="bg-white border border-gray-200 p-4 mb-4">
          <p className="text-[11px] font-body uppercase tracking-widest text-gray-400 mb-2">
            Marketplace
          </p>
          <div className="flex flex-wrap items-center gap-x-6 gap-y-2">
            {order.courier && <CourierLogo courier={order.courier} size={28} showName />}
            {/* The marketplace's own loyalty flag (Talabat's "Is Subscription
                Order"). A Pro order carries its 4 AED Pro delivery fee. */}
            {details?.aggregator_customer_is_member && (
              <Badge variant="info">
                {order.aggregator_channel === 'talabat' ? 'Talabat Pro' : 'Loyalty member'}
              </Badge>
            )}
            {order.aggregator_display_code && (
              <span className="text-sm font-body text-gray-700">
                Pickup code{' '}
                <span className="font-medium text-gray-900">
                  {order.aggregator_display_code}
                </span>
              </span>
            )}
            {order.external_reference && (
              <span className="text-sm font-body text-gray-500">
                Ref {order.external_reference}
              </span>
            )}
            {order.aggregator_delivery_fee != null && (
              <span className="text-sm font-body text-gray-500">
                Customer delivery {formatCurrency(order.aggregator_delivery_fee)}
                <span className="text-gray-400"> (theirs, not in sales)</span>
              </span>
            )}
          </div>

          {/* The aggregator's rider — a FALLBACK only. The rider is now mirrored
              into order_deliveries, so the unified Fulfilment panel below shows it
              for every order type; this block renders only for an order whose
              delivery row has not been created yet (pre-backfill / mid-deploy), so
              the driver never shows twice and never disappears. */}
          {!delivery && (order.aggregator_driver_name || order.aggregator_driver_phone) && (
            <div className="mt-3 flex flex-wrap items-center gap-x-6 gap-y-1 border-t border-gray-100 pt-3">
              <span className="text-[11px] font-body uppercase tracking-widest text-gray-400">
                Driver
              </span>
              {order.aggregator_driver_name && (
                <span className="text-sm font-body text-gray-800">
                  {order.aggregator_driver_name}
                </span>
              )}
              {order.aggregator_driver_phone && (
                <a
                  href={`tel:${order.aggregator_driver_phone}`}
                  className="text-sm font-body text-primary hover:underline"
                >
                  {order.aggregator_driver_phone}
                </a>
              )}
              {order.aggregator_driver_status && (
                <span className="text-xs font-body text-gray-400">
                  {order.aggregator_driver_status.replace(/_/g, ' ').toLowerCase()}
                </span>
              )}
            </div>
          )}

          {/* Why the marketplace cancelled it, when GrubOps gave a reason. Only
              a marketplace-side cancel fills this — a cancel from the shop here
              leaves it null — so it reads as "the aggregator called it off, and
              this is what they said". */}
          {isCancelled && order.aggregator_cancel_reason && (
            <div className="mt-3 border-t border-gray-100 pt-3">
              <span className="text-[11px] font-body uppercase tracking-widest text-red-500">
                Cancelled by marketplace
              </span>
              <p className="mt-1 text-sm font-body text-red-800">
                {humanizeCancelReason(order.aggregator_cancel_reason)}
              </p>
            </div>
          )}

          {/* A marketplace return: Talabat cancelled it after its rider collected
              it, and the rider is bringing it back. The PIN is what the rider
              must be given at the counter — Talabat shows it only in its portal,
              so it is read from there. The register marks it received back
              (which restocks what it consumed). */}
          {details?.marketplace_return && details.marketplace_return.status !== 'not_returning' && (
            <MarketplaceReturnBlock info={details.marketplace_return} />
          )}

          {/* The standardized actions. Packed while the order is at the shop
              (arrived_at_pos, or confirmed before the sweep lands it); Cancel
              from the shop, packed, OR delivered — a marketplace/merchant refund
              after handover ends the sale, but the ingest never rewinds a
              delivered order on a scrape, so it is corrected here. `canCancel`
              mirrors the server hatches (`AGGREGATOR_CANCELLABLE_FROM`); GrubOps
              decides whether force-cancel still lands once the rider has moved. */}
          <div className="mt-4 flex gap-2">
            {(order.status === 'confirmed' || order.status === 'arrived_at_pos') && (
              <Button size="sm" onClick={() => updateStatus('packed')} loading={actionLoading}>
                <span className="material-icons text-[14px]">inventory</span>
                Mark Packed
              </Button>
            )}
            {canCancel(order) && (
              <Button
                variant="danger"
                size="sm"
                onClick={() => updateStatus('cancelled')}
                loading={actionLoading}
              >
                <span className="material-icons text-[14px]">cancel</span>
                Cancel Order
              </Button>
            )}
          </div>

          {!(
            order.status === 'confirmed' ||
            order.status === 'arrived_at_pos' ||
            canCancel(order)
          ) && (
            <p className="mt-3 text-xs font-body text-gray-400">
              This order is {order.status}. The aggregator delivered or cancelled it;
              there is nothing left to mark.
            </p>
          )}
        </div>
      )}

      {/* A custom order's own actions and what makes it custom, from its
          record's `actions` flags. Without the permission (or while it loads)
          the rest of the page is still the ordinary order view. */}
      {isCustom && !canManageCustom && (
        <div className="bg-blue-50 border border-blue-200 p-3 mb-4 text-sm font-body text-blue-900">
          This is a custom order. Packing, the courier, the recipe and the invoice need the
          custom-orders permission.
        </div>
      )}
      {isCustom && canManageCustom && custom.loadError && !customOrder && (
        <div role="alert" className="mb-4 flex flex-wrap items-center gap-3 border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700 font-body">
          <span className="flex-1">{custom.loadError}</span>
          <Button size="sm" variant="ghost" onClick={() => void custom.reload()}>
            Retry
          </Button>
        </div>
      )}
      {customOrder && (
        <>
          <CustomOrderActionBar order={customOrder} busy={custom.busy} run={custom.run} error={custom.actionError} />
          <CustomOrderDetailsCard order={customOrder} busy={custom.busy} run={custom.run} />
        </>
      )}

      {/* Action buttons — hidden for a marketplace order, which MM does not
          drive, and for a custom order, whose buttons are its own (above). */}
      {!isAggregator && !isCustom && (
      <div className="flex gap-2 mb-4">
        {order.status === 'created' && (
          <Button size="sm" onClick={() => updateStatus('confirmed')} loading={actionLoading}>
            <span className="material-icons text-[14px]">check_circle</span>
            Confirm
          </Button>
        )}
        {order.status === 'confirmed' && (
          <Button size="sm" onClick={() => updateStatus('packed')} loading={actionLoading}>
            <span className="material-icons text-[14px]">inventory</span>
            Mark Packed
          </Button>
        )}
        {order.status === 'packed' && (
          <Button size="sm" onClick={() => updateStatus('out_for_delivery')} loading={actionLoading}>
            <span className="material-icons text-[14px]">local_shipping</span>
            Mark On The Way
          </Button>
        )}
        {/* The last of these two is a correction, not a step: `undelivered`
            and `cancelled` are endings, and the API opens the way back out of
            them for this screen alone (`ADMIN_RECOVERABLE`) — a courier's late
            "delivered" push must not resurrect an order the shop wrote off,
            but a person who knows the customer has the cake may say so. */}
        {(order.status === 'packed' ||
          order.status === 'out_for_delivery' ||
          isUndelivered ||
          isCancelled) && (
          <Button size="sm" onClick={() => updateStatus('delivered')} loading={actionLoading}>
            <span className="material-icons text-[14px]">done_all</span>
            {isUndelivered || isCancelled ? 'Correct To Delivered' : 'Mark Delivered'}
          </Button>
        )}
        {/* A courier reports this itself. The button is for the times nobody
            did — a third-party zone, or a driver who phoned the shop. */}
        {(order.status === 'packed' || order.status === 'out_for_delivery') && (
          <Button variant="danger" size="sm" onClick={() => updateStatus('undelivered')} loading={actionLoading}>
            <span className="material-icons text-[14px]">report_problem</span>
            Mark Undelivered
          </Button>
        )}
        {/* The two ways out of a failed handover, and they are a pair: try
            again, or stop. Both were removed while `undelivered` was an ending
            — the API refused either, so they could only produce a red toast —
            and both come back with it.

            "Try Again" rather than "Return To Packed": the second describes our
            column, the first describes what the shop is doing. It goes to
            `packed` because that is where the box actually is and where
            dispatch hangs off, so a second attempt runs through the ordinary
            machinery rather than a path of its own. */}
        {isUndelivered && (
          <Button size="sm" onClick={() => updateStatus('packed')} loading={actionLoading}>
            <span className="material-icons text-[14px]">replay</span>
            Try Again
          </Button>
        )}
        {isUndelivered && (
          <Button variant="danger" size="sm" onClick={() => updateStatus('cancelled')} loading={actionLoading}>
            <span className="material-icons text-[14px]">cancel</span>
            Write Off &amp; Refund
          </Button>
        )}
        {/* Cancelling a live order. The live states (created, confirmed,
            arrived_at_pos) are cancellable whatever the source; a `packed` order
            is only cancellable for a website or marketplace order, because a
            packed *counter* order has no server hatch and the button could only
            ever 409 (F-ADM-16). `canCancel` mirrors that matrix. A ready pickup
            or delivery order that IS cancellable refunds and restocks, so
            `updateStatus` runs it through the danger dialog. */}
        {canCancel(order) && (
          <Button variant="danger" size="sm" onClick={() => updateStatus('cancelled')} loading={actionLoading}>
            <span className="material-icons text-[14px]">cancel</span>
            Cancel Order
          </Button>
        )}
        {/* Refund a delivered website order paid by card. The only action a
            delivered order offers — a partial hands back part of the goods and
            keeps it delivered; a full refund cancels it. `canRefund` mirrors the
            server's own gate (source, provider, delivered). */}
        {canRefund(order) && (
          <Button variant="outline" size="sm" onClick={() => { setRefundError(null); setRefundOpen(true); }}>
            <span className="material-icons text-[14px]">currency_exchange</span>
            Refund
          </Button>
        )}
      </div>
      )}

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 mb-4">
        {/* Customer info */}
        <div className="bg-white border border-gray-200 p-4">
          <p className="text-[11px] font-body uppercase tracking-widest text-gray-400 mb-2">Customer</p>
          {customerName && (
            <p className="text-sm font-body text-gray-800">{customerName}</p>
          )}
          {/* The number sits with the name — for a marketplace order it is often
              the only way to reach the customer, and it carries any Deliveroo
              access code. */}
          {customerPhoneShown && (
            <p className="text-sm font-body text-gray-700">
              {customerPhoneShown}
              {order.customer_phone_type && (
                <span className="ml-2 text-xs text-gray-400">{order.customer_phone_type}</span>
              )}
            </p>
          )}
          {customerEmail && (
            <p className="text-xs font-body text-gray-500 mt-0.5">{customerEmail}</p>
          )}
          {!customerName && !customerPhone && !customerEmail && (
            <p className="text-sm font-body text-gray-400">No customer details given.</p>
          )}
          {/* The gift recipient, when the order was placed for someone else. The
              name and number here are what the courier was given for the
              drop-off; the customer above is who paid and who the coupon and the
              confirmation are about. */}
          {order.receiver && (
            <div className="mt-3 border-t border-gray-100 pt-2">
              <p className="text-[11px] font-body uppercase tracking-widest text-gray-400 mb-1">
                Receiving on their behalf
              </p>
              <p className="text-sm font-body text-gray-800">{order.receiver.name}</p>
              <p className="text-sm font-body text-gray-700">
                {order.receiver.phone}
                {order.receiver.phone_type && (
                  <span className="ml-2 text-xs text-gray-400">{order.receiver.phone_type}</span>
                )}
              </p>
              <p className="text-[11px] font-body text-gray-400 mt-0.5">
                Used for the courier drop-off.
              </p>
            </div>
          )}
          {snapshot && (
            <div className="mt-2 text-xs font-body text-gray-500">
              {/* Broken out rather than stacked into a paragraph. Every one of
                  these is a field the customer typed into its own box, and
                  running them together is how `unit_number` — the flat, the
                  villa, the office — came to be invisible on the one screen
                  somebody opens when a driver rings to say they cannot find
                  the door. `address_format.one_line` fixed the same bug in the
                  emails, the ticket and both couriers; this page was the fifth
                  copy and the last one still dropping it. */}
              <dl className="mt-2 space-y-1.5">
                {address.rows.map(({ label, value }) => (
                  <div key={label}>
                    <dt className="text-[10px] uppercase tracking-wider text-gray-400">{label}</dt>
                    <dd className="text-gray-700">{value}</dd>
                  </div>
                ))}
              </dl>
              {/* The pin, not the typed address. A UAE address line is often
                  unsearchable — "villa 12, behind the mosque" is a real one —
                  and the coordinates are what the courier is sent to. */}
              {mapsHref && (
                <a
                  href={mapsHref}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="mt-3 inline-flex items-center gap-1.5 border border-gray-300 px-2.5 py-1.5 text-[11px] font-body text-gray-700 hover:border-primary hover:text-primary transition-colors"
                >
                  <span className="material-icons text-[14px]">place</span>
                  Open the pin in Google Maps
                </a>
              )}
            </div>
          )}
        </div>

        {/* Delivery + Payment */}
        <div className="bg-white border border-gray-200 p-4">
          <p className="text-[11px] font-body uppercase tracking-widest text-gray-400 mb-2">Delivery & Payment</p>
          <dl className="text-xs font-body space-y-1">
            <div className="flex justify-between">
              <dt className="text-gray-500">Method</dt>
              <dd className="text-gray-700 capitalize">{order.delivery_method}</dd>
            </div>
            {/* Two lines, because they are two facts. "Card" is what the
                customer chose; the gateway is which processor settled it, and
                that is the one worth seeing when reconciling a payout or
                chasing a payment that a failover moved. A cash order has no
                gateway, so the second line stays off it. */}
            {/* When the counter split the balance across tenders (part cash,
                part card), the scalar payment_method is just "mixed" — so show
                each tender and what landed on it. A single-tender or gateway
                order keeps the one-line method it always had. */}
            {details && details.tenders.length > 1 ? (
              <div className="flex justify-between gap-4">
                <dt className="text-gray-500 shrink-0">Payment</dt>
                <dd className="text-gray-700 text-right">
                  {details.tenders.map((t, i: number) => (
                    <span key={i} className="block">
                      <span className="capitalize">{t.method_name}</span>{' '}
                      {formatCurrency(Number(t.amount))}
                      {t.is_refund && <span className="text-red-700"> (refund)</span>}
                    </span>
                  ))}
                </dd>
              </div>
            ) : (
              <div className="flex justify-between">
                <dt className="text-gray-500">Payment</dt>
                <dd className="text-gray-700 capitalize">{order.payment_method ?? '—'}</dd>
              </div>
            )}
            {order.payment_method !== 'cod' && (
              <div className="flex justify-between">
                <dt className="text-gray-500">Gateway</dt>
                <dd className="text-gray-700 capitalize">{order.payment_provider ?? '—'}</dd>
              </div>
            )}
            {/* Money sent back, however it was sent: from this page, on a
                cancellation, or by hand in the gateway's dashboard. A partial
                refund leaves the order delivered, so without this line nothing
                in this card says it happened. `refunded_at` is the first
                refund's date, hence the wording. */}
            {Number(order.refunded_amount ?? 0) > 0 && (
              <div className="flex justify-between gap-4">
                <dt className="text-gray-500 shrink-0">Refunded</dt>
                <dd className="text-red-700 text-right">
                  {formatCurrency(order.refunded_amount)} of {formatCurrency(order.total)}
                  {order.refunded_at && (
                    <span className="block text-gray-500">
                      First refund {formatDateTime(order.refunded_at)}
                    </span>
                  )}
                </dd>
              </div>
            )}
            {order.promo_code_used && (
              <div className="flex justify-between">
                <dt className="text-gray-500">Promo</dt>
                <dd className="text-gray-700">{order.promo_code_used}</dd>
              </div>
            )}
            {(Number(order.loyalty_discount_amount ?? 0) > 0 || order.loyalty) && (
              <div className="flex justify-between gap-4">
                <dt className="text-gray-500 shrink-0">Loyalty</dt>
                <dd className="text-gray-700 text-right">
                  {Number(order.loyalty_discount_amount ?? 0) > 0 && (
                    <span className="block text-green-700">
                      Reward used: {formatCurrency(order.loyalty_discount_amount)} off
                    </span>
                  )}
                  {order.loyalty && (
                    <span className="block text-gray-500">
                      Next reward {nextRewardLabel(order.loyalty.orders_left)}
                    </span>
                  )}
                </dd>
              </div>
            )}
            {/* Why the card was refused, on a failed order. The normalised
                bucket is the first thing to read; the gateway's own message
                (when present) is the raw detail underneath it, which is the
                line worth having when a customer writes in. Off every order
                that did not fail at payment. */}
            {order.status === 'payment_failed' &&
              (order.payment_failure_reason || order.payment_failure_message) && (
              <div className="flex justify-between gap-4">
                <dt className="text-gray-500 shrink-0">Decline reason</dt>
                <dd className="text-red-700 text-right">
                  {order.payment_failure_reason && (
                    <span className="capitalize">
                      {order.payment_failure_reason.replace(/_/g, ' ')}
                    </span>
                  )}
                  {order.payment_failure_message && (
                    <span className="block text-gray-500">
                      {order.payment_failure_message}
                    </span>
                  )}
                </dd>
              </div>
            )}
          </dl>
        </div>
      </div>

      {/* Which branch fulfils this order — shown for every order type (branch is
          always set), so an aggregator, counter or web order all say where they
          were made. Only the fields the branch actually carries are rendered. */}
      {details?.branch && (
        <div className="bg-white border border-gray-200 p-4 mb-4">
          <p className="text-[11px] font-body uppercase tracking-widest text-gray-400 mb-2">Branch</p>
          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
            <span className="font-medium text-gray-800">{details.branch.name}</span>
            <span className="text-xs font-mono text-gray-500">{details.branch.reference}</span>
            {details.branch.type && (
              <span className="text-xs text-gray-400 capitalize">{details.branch.type}</span>
            )}
          </div>
          {(details.branch.address || details.branch.city) && (
            <p className="text-sm text-gray-600 mt-1">
              {[details.branch.address, details.branch.city].filter(Boolean).join(', ')}
            </p>
          )}
          {details.branch.phone && <p className="text-sm text-gray-600">{details.branch.phone}</p>}
        </div>
      )}

      {delivery && (
        <DeliveryPanel
          delivery={delivery}
          busy={actionLoading}
          onRedispatch={redispatch}
          onChangeFulfilment={openFulfilment}
          canChangeFulfilment={!isCustom && MOVABLE_STATUSES.includes(order.status)}
          canRedispatch={!isCustom}
          isSettled={isSettled(order)}
          onRefresh={refreshCourier}
          onSaveCourierCost={saveCourierCost}
        />
      )}

      {customOrder && (
        <CustomDeliveryCard
          order={customOrder}
          busy={custom.busy}
          run={custom.run}
          // The fulfilment panel above already shows the booked courier.
          showBooked={!delivery}
        />
      )}

      {/* Items */}
      <div className="bg-white border border-gray-200 mb-4">
        <p className="text-[11px] font-body uppercase tracking-widest text-gray-400 px-4 pt-4 pb-2">Items</p>
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-gray-100 bg-gray-50">
              <th className="px-4 py-2 text-left text-[11px] font-body uppercase tracking-widest text-gray-400">Product</th>
              <th className="px-4 py-2 text-center text-[11px] font-body uppercase tracking-widest text-gray-400">Qty</th>
              <th className="px-4 py-2 text-right text-[11px] font-body uppercase tracking-widest text-gray-400">Unit</th>
              <th className="px-4 py-2 text-right text-[11px] font-body uppercase tracking-widest text-gray-400">Total</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-100">
            {order.items.map(item => (
              <tr key={item.id} className={interactiveRowClass}>
                <td className="px-4 py-2.5">
                  <div className="text-xs font-body text-gray-800">{item.product_name}</div>
                  <div className="text-[11px] font-body text-gray-400">{item.product_sku}</div>
                  {/*
                    Each option carries its own count, and the count is the
                    whole content of a mixed box: "Fudge Brownie, Lindor
                    Brownie" describes a box of six no better than a box of two.
                    Printed for every option rather than only the plural ones —
                    beside a 5x, a bare name reads as an unknown quantity rather
                    than as one.
                  */}
                  {item.selected_options_snapshot && item.selected_options_snapshot.length > 0 && (
                    <div className="text-[11px] font-body text-gray-400 mt-0.5">
                      {item.selected_options_snapshot.map((o, i) => {
                        // Read either dialect: a website order carries
                        // option_name/option_price, a counter/POS sale carries
                        // name/price (services/option_snapshot.py). Without the
                        // fallback a POS order's modifier renders a blank name.
                        const optionName = o.option_name ?? o.name;
                        const optionPrice = o.option_price ?? o.price ?? 0;
                        return (
                          <span key={i}>{i > 0 ? ', ' : ''}{o.quantity ?? 1} &times; {optionName}{optionPrice > 0 ? ` (+${optionPrice.toFixed(2)})` : ''}</span>
                        );
                      })}
                    </div>
                  )}
                  {/*
                    Louder than the options above it, and quoted. This is the
                    line somebody copies onto a card by hand — it has to be
                    legible and its edges have to be obvious, so a trailing
                    space or a deliberate lower-case name survives the reading.
                  */}
                  {item.personalisation_note && (
                    <div className="mt-1 border-s-2 border-primary/40 ps-2" dir="auto">
                      <div className="text-[10px] font-body uppercase tracking-widest text-gray-400">Handwritten note</div>
                      <div className="text-xs font-body text-gray-800 whitespace-pre-wrap">&ldquo;{item.personalisation_note}&rdquo;</div>
                    </div>
                  )}
                </td>
                <td className="px-4 py-2.5 text-center text-xs font-body text-gray-600">{item.quantity}</td>
                <td className="px-4 py-2.5 text-right text-xs font-body text-gray-600">{formatCurrency(item.unit_price)}</td>
                <td className="px-4 py-2.5 text-right text-xs font-body text-gray-800">{formatCurrency(item.total_price)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {/* Totals */}
        <div className="border-t border-gray-100 px-4 py-3 space-y-1.5">
          <div className="flex justify-between text-xs font-body text-gray-500">
            <span>Subtotal</span><span>{formatCurrency(order.subtotal)}</span>
          </div>
          {order.discount_amount > 0 && (
            <div className="flex justify-between text-xs font-body text-green-600">
              <span>
                {Number(order.loyalty_discount_amount ?? 0) > 0 ? 'Loyalty reward' : 'Discount'}
              </span>
              <span>-{formatCurrency(order.discount_amount)}</span>
            </div>
          )}
          <div className="flex justify-between text-xs font-body text-gray-500">
            <span>Delivery</span>
            <span>{order.delivery_fee > 0 ? formatCurrency(order.delivery_fee) : 'Free'}</span>
          </div>
          {(order.surcharges ?? []).map(s => (
            <div key={s.code} className="flex justify-between text-xs font-body text-gray-500">
              <span>{s.label}</span><span>{formatCurrency(s.amount)}</span>
            </div>
          ))}
          <div className="flex justify-between text-sm font-body font-medium text-gray-800 pt-1 border-t border-gray-100">
            <span>Total</span><span>{formatCurrency(order.total)}</span>
          </div>
          {/* VAT only where it was charged. A branch whose channel is not
              VAT-registered (Barsha's counter) issues orders with zero VAT, and
              a "VAT included" line against a zero would misstate it. */}
          {order.vat_amount > 0 && (
            <div className="flex justify-between text-xs font-body text-gray-400 mt-1">
              <span>VAT included ({Math.round(order.vat_rate * 100)}%)</span><span>{formatCurrency(order.vat_amount)}</span>
            </div>
          )}
          {/* The legal entity this order was issued under (brand on the receipt,
              legal name for records, TRN when registered). */}
          {order.legal_entity && (
            <div className="flex justify-between text-xs font-body text-gray-400 mt-1">
              <span>{order.legal_entity.invoice_title}</span>
              <span className="text-right">
                {order.legal_entity.brand_name} · {order.legal_entity.legal_name}
                {order.legal_entity.tax_number
                  ? ` · TRN ${order.legal_entity.tax_number}`
                  : ''}
              </span>
            </div>
          )}
        </div>
        {/* The order's profit & loss — the working behind the orders list's
            Profit %. Re-read when a refund or a status change moves it. */}
        <div className="border-t border-gray-200 bg-gray-50 px-4 py-3">
          <p className="mb-1.5 text-[11px] font-body uppercase tracking-widest text-gray-400">
            Profit &amp; loss
          </p>
          <OrderPnlPanel
            orderNumber={order.order_number}
            reloadKey={`${order.status}:${order.refunded_amount}:${reloadTick}`}
          />
        </div>
      </div>

      {customOrder && (
        <>
          <CustomRecipeCard order={customOrder} busy={custom.busy} run={custom.run} />
          <CustomInvoiceCard order={customOrder} busy={custom.busy} run={custom.run} />
        </>
      )}

      {/* Posted movements are accounting truth. The recursive plan below is
          deliberately separate: it explains raw-material attribution for a
          stocked produced item without pretending those materials were posted
          a second time at sale. */}
      {inventoryConsumption && (
        <div className="bg-white border border-gray-200 mb-4">
          <div className="px-4 pt-4 pb-3 border-b border-gray-100">
            <p className="text-[11px] font-body uppercase tracking-widest text-gray-400">
              Inventory Consumption
            </p>
            <p className="mt-1 text-xs text-gray-500">
              Immutable movements posted for this order, in acceptance order.
            </p>
          </div>

          {inventoryConsumption.warnings.length > 0 && (
            <div className="mx-4 mt-3 border border-amber-200 bg-amber-50 p-3 text-xs text-amber-900">
              {inventoryConsumption.warnings.map((warning, index) => (
                <p key={`${warning}-${index}`}>{warning}</p>
              ))}
            </div>
          )}

          {inventoryConsumption.transactions.length === 0 ? (
            <p className="px-4 py-4 text-sm text-gray-400">
              No inventory movement has been posted for this order.
            </p>
          ) : (
            <div className="divide-y divide-gray-100">
              {inventoryConsumption.transactions.map(transaction => (
                <div key={transaction.id} className="px-4 py-3">
                  <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
                    <div>
                      <span className="text-sm font-medium text-gray-800 capitalize">
                        {transaction.type.replace(/_/g, ' ')}
                      </span>
                      <span className="ml-2 text-xs font-mono text-gray-400">
                        {transaction.reference}
                      </span>
                    </div>
                    <span className="text-xs font-mono text-gray-500">
                      Sequence {transaction.posting_sequence ?? 'pending'}
                    </span>
                  </div>
                  <div className="space-y-2">
                    {transaction.lines.map((line, index) => (
                      <div key={`${line.item_id}-${index}`} className="grid grid-cols-[1fr_auto] gap-x-4 text-xs">
                        <div>
                          <p className="text-gray-800">{line.item_name}</p>
                          <p className="font-mono text-[10px] text-gray-400">{line.item_sku}</p>
                          {line.recipe_version_id && (
                            <p className="mt-0.5 text-[10px] text-gray-400">
                              Recipe {line.recipe_version_id}
                            </p>
                          )}
                        </div>
                        <div className="text-right tabular-nums">
                          <p className={Number(line.signed_quantity) < 0 ? 'text-red-700' : 'text-green-700'}>
                            {Number(line.signed_quantity) > 0 ? '+' : ''}{line.signed_quantity} {line.unit}
                          </p>
                          <p className="text-[10px] text-gray-400">
                            Balance {line.balance_after_quantity ?? '—'}
                          </p>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          )}

          {inventoryConsumption.theoretical_plan && (
            <details className="border-t border-gray-100 px-4 py-3">
              <summary className="cursor-pointer text-xs font-medium text-gray-700">
                Theoretical recursive recipe attribution
              </summary>
              <p className="mt-2 text-[11px] text-gray-500">
                Analytical only. Stocked sub-recipes stop at their finished-good item; phantom sub-recipes expand.
              </p>
              <pre className="mt-2 max-h-72 overflow-auto bg-gray-50 p-3 text-[10px] text-gray-600">
                {JSON.stringify(inventoryConsumption.theoretical_plan, null, 2)}
              </pre>
            </details>
          )}
          {inventoryConsumption.transactions.length > 0 && (
            <div className="border-t border-gray-100 px-4 py-3">
              <p className="text-xs font-medium text-gray-700">Return / cancellation disposition</p>
              <p className="mt-1 text-[11px] text-gray-500">Uses the original recipe and cost snapshots. Enter 0.5 for a half return.</p>
              <div className="mt-2 flex flex-wrap items-end gap-2">
                <label className="text-[11px] text-gray-500">
                  Proportion
                  <input className="mt-1 block w-24 border border-gray-300 px-2 py-1.5 text-xs" type="number" min="0.0001" max="1" step="0.0001" value={returnProportion} onChange={(event) => setReturnProportion(event.target.value)} />
                </label>
                <Button size="sm" variant="outline" loading={actionLoading} onClick={() => void recordInventoryReturn('restock')}>Restock</Button>
                <Button size="sm" variant="danger" loading={actionLoading} onClick={() => void recordInventoryReturn('waste')}>Waste</Button>
                <Button size="sm" variant="ghost" loading={actionLoading} onClick={() => void recordInventoryReturn('no_inventory_effect')}>No stock effect</Button>
              </div>
            </div>
          )}
        </div>
      )}

      {/* Admin Notes */}
      <div className="bg-white border border-gray-200 p-4">
        <p className="text-[11px] font-body uppercase tracking-widest text-gray-400 mb-2">Admin Notes</p>
        <textarea
          value={notes}
          onChange={e => setNotes(e.target.value)}
          rows={3}
          placeholder="Internal notes (not shown to customer)…"
          className="w-full px-3 py-2 text-xs font-body bg-white border border-gray-300 rounded-sm outline-none focus:border-primary focus:ring-1 focus:ring-primary/30 resize-none"
        />
        <div className="flex justify-end mt-2">
          <Button size="sm" variant="ghost" onClick={saveNotes} loading={actionLoading}>
            Save Notes
          </Button>
        </div>
      </div>
    </div>
  );
}

// ── Fulfilment ────────────────────────────────────────────────────────────────

// Each courier's own vocabulary, stored verbatim and translated only here.

type MarketplaceReturnInfo = Schemas['MarketplaceReturnInfo'];

const RETURN_STATUS_LABEL: Record<MarketplaceReturnInfo['status'], string> = {
  pin_pending: 'Return expected · PIN not read yet',
  awaiting_return: 'Awaiting return',
  received: 'Received back',
  not_returning: 'Not returning',
};

function MarketplaceReturnBlock({ info }: { info: MarketplaceReturnInfo }) {
  const received = info.status === 'received';
  const why = [info.cancel_owner, info.cancel_reason]
    .filter(Boolean)
    .map((part) => humanizeCancelReason(String(part)))
    .join(' · ');
  return (
    <div className="mt-3 border-t border-gray-100 pt-3">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <span className="text-[11px] font-body uppercase tracking-widest text-amber-600">
          Marketplace return
        </span>
        <Badge variant={received ? 'success' : 'warning'}>{RETURN_STATUS_LABEL[info.status]}</Badge>
      </div>
      <div className="mt-2 flex flex-wrap items-baseline gap-x-6 gap-y-1">
        <span className="text-sm font-body text-gray-600">
          Return PIN{' '}
          <span className="font-display text-2xl tracking-widest text-gray-900">
            {info.return_pin ?? '—'}
          </span>
        </span>
        {why && <span className="text-sm font-body text-gray-500">{why}</span>}
        {info.cancelled_at && (
          <span className="text-sm font-body text-gray-500">
            Cancelled {formatDateTime(info.cancelled_at)}
          </span>
        )}
      </div>
      {received && (
        <p className="mt-1 text-sm font-body text-gray-600">
          Received back{info.received_at ? ` ${formatDateTime(info.received_at)}` : ''}
          {info.received_by ? ` by ${info.received_by}` : ''}
          {info.restocked ? ' · restocked' : ''}
        </p>
      )}
    </div>
  );
}
