'use client';

import Link from 'next/link';
import { Suspense, useEffect, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import { ordersApi } from '@/lib/api';
import { analytics } from '@/lib/analytics';
import { reportedOrders } from '@/lib/reported-orders';
import { readOrderHandoff } from '@/lib/order-handoff';
import { Button } from '@/components/ui/Button';
import { LoyaltyCard } from '@/components/loyalty/LoyaltyCard';
import { Spinner } from '@/components/ui/Spinner';
import { useTranslation } from '@/lib/i18n/TranslationProvider';
import { useAuth } from '@/lib/auth-context';
import { CreateAccountNudge } from './CreateAccountNudge';
import { localizedField } from '@/lib/i18n/entity';
import { formatPrice } from '@/lib/utils';
import { DEFAULT_ADDRESS_LABEL } from '@/lib/guest-addresses';
import type { Order } from '@/lib/types';
import { Icon } from '@/components/ui/Icon';

/**
 * The address this order went to, in the shape the address book stores.
 *
 * Read off the order's own snapshot rather than the checkout form: by the time
 * anyone sees this page the form is gone, and the snapshot is what the driver
 * is being sent to. Returns null without a pin, because an address the map
 * cannot place is not one worth saving for next time.
 */
function addressFromOrder(order: Order): import('@/lib/types').AddressCreate | null {
  const a = order.shipping_address_snapshot;
  if (!a || !a.address_line_1) return null;
  const num = (v: unknown) => (v === null || v === undefined || v === '' ? null : Number(v));
  // No pin, no address: the create endpoint requires one and zone pricing is
  // derived from it, so offering to save this would only earn a 422.
  const latitude = num(a.latitude);
  const longitude = num(a.longitude);
  if (latitude === null || longitude === null) return null;
  return {
    label: (a.label as string) || DEFAULT_ADDRESS_LABEL,
    first_name: (a.first_name as string) || '',
    last_name: (a.last_name as string) || '',
    phone: (a.phone as string) || '',
    address_line_1: a.address_line_1 as string,
    address_line_2: (a.address_line_2 as string) || undefined,
    unit_number: (a.unit_number as string) || undefined,
    latitude,
    longitude,
    is_default: true,
  };
}

function ConfirmationContent() {
  const searchParams = useSearchParams();
  const orderNumber = searchParams.get('order_number');
  // Proof of ownership for a guest with no session cookie. The gateway return
  // URL carries a signed `token` the API minted (F-ORD-20); the in-page finishes
  // stash the email in `sessionStorage` and arrive with a bare order number
  // (F-WEB-2). The email is read from the URL only as a fallback for a
  // confirmation link from before this shipped — no page writes it there now.
  const tokenFromUrl = searchParams.get('token');
  const emailFromUrl = searchParams.get('email');
  const { t, locale } = useTranslation();
  const { user } = useAuth();

  const [order, setOrder] = useState<Order | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);

  useEffect(() => {
    if (!orderNumber) { setLoading(false); setError(true); return; }
    const handoff = readOrderHandoff(orderNumber);
    const token = tokenFromUrl ?? handoff?.token ?? undefined;
    const email = handoff?.email ?? emailFromUrl ?? undefined;
    ordersApi.get(orderNumber, { token, email })
      .then(order => {
        setOrder(order);
        // The effect re-runs every time this URL is opened — a refresh, the
        // back button, a bookmarked link — and `ordersApi.get` answers the
        // same order every time. Without this guard each of those looks like
        // a second sale to Umami. `markIfFirstSeen` is the one gate: it both
        // decides and records in a single localStorage round trip, so a
        // refresh mid-effect can't fire twice under it.
        if (reportedOrders.markIfFirstSeen(order.order_number)) {
          analytics.orderCompleted({
            order_number: order.order_number,
            total: Number(order.total),
            payment_provider: order.payment_provider ?? 'unknown',
            delivery_method: order.delivery_method,
            item_count: order.items.length,
            // The total broken into the parts that are actually decisions: what
            // the food cost, what delivery added, what the small-basket surcharge
            // added and what a coupon took away. One `total` could not tell a
            // 200-dirham basket with free delivery apart from a 180-dirham basket
            // with a 20-dirham fee, which are opposite outcomes for the shop.
            subtotal: Number(order.subtotal),
            delivery_fee: Number(order.delivery_fee),
            low_order_fee: Number(order.low_order_fee ?? 0),
            discount: Number(order.discount_amount ?? 0),
            promo_code: order.promo_code_used ?? undefined,
            loyalty_discount: Number(order.loyalty_discount_amount ?? 0) || undefined,
            is_guest: !user || Boolean(user.is_guest),
          });
        }
      })
      .catch(() => setError(true))
      .finally(() => setLoading(false));
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [orderNumber]);

  if (loading) {
    return (
      <div className="flex flex-col items-center gap-4 py-20">
        <Spinner size="lg" />
        <p className="font-body text-sm text-gray-400">{t('confirmation.loading')}</p>
      </div>
    );
  }

  if (error || !order) {
    return (
      <div className="flex flex-col items-center gap-6 py-20 text-center">
        <Icon name="receipt_long" className="text-5xl text-secondary" />
        <h1 className="font-display text-2xl text-primary uppercase tracking-widest">{t('confirmation.not_found_title')}</h1>
        <p className="font-body text-sm text-gray-500 max-w-sm">
          {t('confirmation.not_found_body')}
        </p>
        <Link href="/"><Button variant="primary">{t('confirmation.back_to_home')}</Button></Link>
      </div>
    );
  }

  return (
    <div className="max-w-2xl mx-auto px-4 py-12">
      {/* Success header */}
      <div className="text-center mb-10">
        <div className="inline-flex items-center justify-center w-16 h-16 rounded-full bg-green-100 mb-4">
          <Icon name="check_circle" className="text-3xl text-green-600" />
        </div>
        <h1 className="font-display text-3xl text-primary uppercase tracking-widest mb-2">
          {t('confirmation.title')}
        </h1>
        {/* `data-clarity-mask` because this sentence interpolates the
            customer's email address. Clarity's Balanced mode does detect and
            mask email-shaped text, but that is a dashboard setting an admin can
            change; the attribute holds regardless of the mode. */}
        <p className="font-body text-sm text-gray-500" data-clarity-mask="true">
          {/* Guests who declined an email are stored under a generated
              `…@guest.local`. Promising to write to it — and printing it back
              at them — would be a confirmation nobody receives. */}
          {order.email && !/@guest\.local$/i.test(order.email)
            ? t('confirmation.thank_you', { email: order.email })
            : t('confirmation.thank_you_no_email')}
        </p>
      </div>

      {/* Order number */}
      <div className="bg-primary/5 border border-primary/20 rounded-sm px-6 py-4 text-center mb-6">
        <p className="font-body text-xs uppercase tracking-widest text-gray-500 mb-1">{t('confirmation.order_number')}</p>
        <p className="font-display text-2xl text-primary">{order.order_number}</p>
      </div>

      {/* Order items */}
      <div className="border border-gray-100 rounded-sm divide-y divide-gray-100 mb-6">
        {order.items.map((item) => (
          <div key={item.id} className="flex justify-between items-start px-4 py-3">
            <div>
              <p className="font-body text-sm font-medium text-gray-800">{localizedField({ translations: item.product_translations }, 'name', item.product_name, locale)}</p>
              <p className="font-body text-xs text-gray-400">
                {item.selected_options_snapshot && item.selected_options_snapshot.length > 0
                  ? item.selected_options_snapshot.map(o => localizedField({ translations: o.option_translations }, 'name', o.option_name, locale)).join(', ') + ' × ' + item.quantity
                  : `× ${item.quantity}`}
              </p>
            </div>
            <p className="font-body text-sm text-gray-700">{formatPrice(item.total_price, locale)}</p>
          </div>
        ))}
      </div>

      {/* Totals */}
      <div className="space-y-2 font-body text-sm mb-6 px-1">
        <div className="flex justify-between">
          <span className="text-gray-500">{t('common.subtotal')}</span>
          <span>{formatPrice(order.subtotal, locale)}</span>
        </div>
        {Number(order.discount_amount) > 0 && (
          <div className="flex justify-between text-green-700">
            <span>
              {Number(order.loyalty_discount_amount ?? 0) > 0
                ? t('loyalty.discount')
                : `${t('common.discount')}${order.promo_code_used ? ` (${order.promo_code_used})` : ''}`}
            </span>
            <span>-{formatPrice(order.discount_amount, locale)}</span>
          </div>
        )}
        <div className="flex justify-between">
          <span className="text-gray-500">
            {order.delivery_method === 'pickup' ? t('checkout.store_pickup') : t('common.delivery')}
          </span>
          <span className={Number(order.delivery_fee) === 0 ? 'text-green-600' : ''}>
            {Number(order.delivery_fee) === 0 ? t('common.free') : formatPrice(order.delivery_fee, locale)}
          </span>
        </div>
        {/* The small-basket fee, on the one screen a customer checks the
            arithmetic on. Without it the lines above do not add up to the total
            below, and a fifteen-dirham gap with no label beside it is how a
            confirmation email becomes a support ticket. Only rendered when it
            was charged — a surcharge printed at zero is a shop reminding
            somebody it charges small orders. */}
        {Number(order.low_order_fee ?? 0) > 0 && (
          <div className="flex justify-between">
            <span className="text-gray-500">{t('checkout.low_order_fee')}</span>
            <span>{formatPrice(order.low_order_fee ?? 0, locale)}</span>
          </div>
        )}
        <div className="h-px bg-gray-200" />
        <div className="flex justify-between font-semibold text-base">
          {/* Nothing has been paid yet on a cash order — the money changes
              hands at the door or the counter.

              Asked of the *method*, not the gateway. They agree today because
              cash sets both, but "did the customer choose to pay cash" is the
              question here, and the gateway column now answers a different one:
              which of Stripe or Ziina settled a card. */}
          <span>
            {order.payment_method === 'cod'
              ? t('confirmation.total_due')
              : t('confirmation.total_paid')}
          </span>
          <span className="text-primary">{formatPrice(order.total, locale)}</span>
        </div>
        {/* VAT only where it was actually charged. An order fulfilled by a
            branch whose channel is not VAT-registered carries zero VAT, and a
            "VAT included" line against a zero would be wrong — so the row is
            hidden. The rate is read from the order, never hardcoded, so it
            follows whatever was charged. */}
        {order.vat_amount > 0 && (
          <div className="flex justify-between text-xs text-gray-400 pt-1">
            <span>VAT included ({Math.round(order.vat_rate * 100)}%)</span>
            <span>{formatPrice(order.vat_amount, locale)}</span>
          </div>
        )}
      </div>

      {order.loyalty && (
        <LoyaltyCard status={order.loyalty} surface="confirmation" className="mb-6" />
      )}

      {/* Delivery info. The line itself is masked out of Clarity recordings:
          this is the one place on the site that prints a customer's full
          delivery address back at them, and Clarity masks only input boxes and
          dropdowns by default. The heading stays unmasked, so the block is
          still recognisable in a replay. */}
      {order.delivery_method === 'delivery' && order.shipping_address_snapshot && (
        <div className="bg-gray-50 rounded-sm p-4 mb-6">
          <p className="font-body text-xs uppercase tracking-widest text-gray-500 mb-2">{t('confirmation.delivering_to')}</p>
          <p className="font-body text-sm text-gray-800" data-clarity-mask="true">
            {[
              order.shipping_address_snapshot.unit_number,
              order.shipping_address_snapshot.address_line_1,
              order.shipping_address_snapshot.address_line_2,
            ].filter(Boolean).join(', ')}
          </p>
          <p className="font-body text-sm text-gray-600">
          </p>
        </div>
      )}
      {order.delivery_method === 'pickup' && (
        <div className="bg-gray-50 rounded-sm p-4 mb-6 flex gap-2 items-start">
          <Icon name="storefront" className="text-base text-primary mt-0.5" />
          <p className="font-body text-sm text-gray-600">
            {t('confirmation.pickup_note')}
          </p>
        </div>
      )}

      {/*
        Only worth showing when there is an account to make: a real email on
        the order, and nobody signed in already. Guests who declined to give an
        email are stored under a generated `…@guest.local`, which is not
        something to invite anyone to register with.
      */}
      {!user
        && order.email
        && !/@guest\.local$/i.test(order.email)
        && (
          <CreateAccountNudge
            email={order.email}
            phone={order.shipping_address_snapshot?.phone as string | undefined}
            hasAccount={order.email_has_account}
            address={addressFromOrder(order)}
          />
        )}

      {/* CTAs */}
      <div className="flex flex-col sm:flex-row gap-3">
        <Link href="/" className="flex-1">
          <Button variant="ghost" size="lg" fullWidth>
            {t('confirmation.continue_shopping')}
          </Button>
        </Link>
        <Link href={`/account/orders`} className="flex-1">
          <Button variant="primary" size="lg" fullWidth>
            {t('confirmation.view_orders')}
          </Button>
        </Link>
      </div>
    </div>
  );
}

export default function ConfirmationPage() {
  return (
    <Suspense fallback={
      <div className="flex justify-center items-center py-20">
        <Spinner size="lg" />
      </div>
    }>
      <ConfirmationContent />
    </Suspense>
  );
}
