'use client';

import { useEffect, useState } from 'react';

import { getSessionId, ordersApi } from '@/lib/api';
import { analytics } from '@/lib/analytics';
import type { OrderPreview } from '@/lib/types';

interface Options {
  /**
   * False while a returned unpaid order owns the totals — its figures are
   * already written and are what the customer owes — and before the basket has
   * loaded, when there is nothing to price.
   */
  enabled: boolean;
  deliveryMethod: 'delivery' | 'pickup';
  latitude: number | null;
  longitude: number | null;
  /** The pin's typed address. Travels so the courier costs the same trip. */
  address: string;
  promoCode: string;
  email: string | null;
  phone: string | null;
  /**
   * The basket, as something to watch. The server reads the cart itself — the
   * browser does not send it — so this exists only to say "it moved, ask
   * again". Subtotal and item count together catch every change that can move a
   * total; a swap of two equally-priced cakes moves neither, and moves no
   * figure on this screen either.
   */
  subtotal: number;
  itemCount: number;
  /**
   * Bump to price the same inputs again: after the server refused an order,
   * something it knows has moved that nothing on this screen has.
   */
  refresh?: number;
}

export interface OrderPreviewState {
  preview: OrderPreview | null;
  /**
   * A priced answer to the inputs as they stand right now is outstanding —
   * queued behind the debounce, in the air, or not yet asked for.
   *
   * Exists for the place-order button, which says "Calculating total…" rather
   * than quoting a figure it is about to correct. It is deliberately *not*
   * enough on its own: paired with `preview === null` at the call site, so a
   * customer editing an address that already has a total keeps reading that
   * total instead of watching the button flicker on every keystroke.
   *
   * False once the request settles, whether it succeeded or failed.
   */
  pricing: boolean;
}

/**
 * The checkout's only source of money.
 *
 * Replaces the `deliveryApi.quote` call this screen used to make, rather than
 * sitting alongside it: `POST /orders/preview` prices the delivery and the
 * order in one server-side pass and returns both, so the fee on the delivery
 * line and the fee inside the total are the same number by construction. Two
 * endpoints meant two calls to the courier's live pricing API for one basket,
 * and two chances to show a figure that was never charged.
 *
 * Debounced for the reason the quote was: `address` is in the dependency list
 * and a customer typing "Villa 12, Al Barsha" fired one request per keystroke,
 * each of which can reach that pricing API. The delay is short enough that the
 * total lands while they are still reading the line they just typed, and the
 * cleanup cancels the pending timer, so only the last edit is priced.
 *
 * A failed request deliberately changes nothing: the previous preview stays on
 * screen. Blanking the totals because one background call timed out is worse
 * than showing figures that are one edit stale, and the server prices the order
 * again — bindingly — when the button is pressed.
 */
export function useOrderPreview({
  enabled, deliveryMethod, latitude, longitude, address,
  promoCode, email, phone, subtotal, itemCount, refresh = 0,
}: Options): OrderPreviewState {
  const [preview, setPreview] = useState<OrderPreview | null>(null);

  /**
   * The subset of inputs that make the figures on screen wrong, not merely
   * stale.
   *
   * Every input here refetches, but only these three make the *current*
   * `preview` unsafe to keep showing while the refetch is in flight: moving
   * the pin or switching delivery/pickup changes which fee — or whether
   * there is one — is being priced, so the total already on screen belongs
   * to a different order. `address` and the promo/identity fields are typed
   * and re-priced too, but the old total stays a reasonable placeholder for
   * them while the debounce runs (see the module docstring). Cleared here,
   * synchronously during render, rather than from an effect: an effect runs
   * after the browser has already painted the stale total next to a pressable
   * button, and the debounce means that paint could last 400ms. This is
   * React's own "adjusting state when a prop changes" pattern — a ref cannot
   * be read during render, so the last-seen key is state too.
   */
  const invalidatingKey = JSON.stringify([deliveryMethod, latitude, longitude]);
  const [lastInvalidatingKey, setLastInvalidatingKey] = useState(invalidatingKey);
  if (lastInvalidatingKey !== invalidatingKey) {
    setLastInvalidatingKey(invalidatingKey);
    if (preview !== null) setPreview(null);
  }

  /**
   * Everything this preview would be asked for, as one comparable value.
   *
   * `pricing` is derived from it rather than flipped on by the effect: a hook
   * that raises a flag at the top of its own effect has to re-render the tree
   * to say something the render already knew, and cannot say it during the
   * debounce at all — those 400ms are exactly when the button was still quoting
   * a figure the customer had already invalidated by typing. Comparing the key
   * that settled against the key we want makes the answer true from the first
   * paint after the edit, and true on the very first render, with no effect
   * involved.
   */
  const requestKey = JSON.stringify([
    enabled, deliveryMethod, latitude, longitude, address,
    promoCode, email, phone, subtotal, itemCount, refresh,
  ]);
  const [settledKey, setSettledKey] = useState<string | null>(null);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    const timer = setTimeout(() => {
      ordersApi
        .preview({
          delivery_method: deliveryMethod,
          latitude,
          longitude,
          address: address || null,
          promo_code: promoCode || null,
          session_id: getSessionId(),
          email,
          phone,
        })
        .then((next) => {
          if (cancelled) return;
          setPreview(next);
          // What this pin was actually priced at. Nothing recorded so far said
          // what customers are being quoted, how often free delivery lands, or
          // how often the answer is "nowhere near us" — and delivery pricing is
          // the lever this shop pulls most often. Only quotes with a pin behind
          // them: a quote for a blank address is the same answer every time and
          // would drown the real ones.
          if (latitude !== null && longitude !== null) {
            analytics.deliveryQuote({
              serviceable: next.delivery.serviceable !== false,
              delivery_fee: next.delivery.delivery_fee ?? undefined,
              base_fee: next.delivery.base_fee ?? undefined,
              free_applied: next.delivery.free_delivery_applied,
              free_available: next.delivery.free_delivery_available,
              free_threshold: next.delivery.free_threshold ?? undefined,
              subtotal: next.subtotal - next.discount_amount,
            });
          }
        })
        .catch(() => { /* leave the previous figures in place */ })
        // Recorded on failure as well as on success: a request that will never
        // land must not leave the button reading "Calculating total…" forever
        // over figures the screen already has a usable fallback for. Only the
        // request that is still the current one may say so — a stale response
        // settling after another keystroke would otherwise mark the newer
        // request's key as answered.
        .finally(() => { if (!cancelled) setSettledKey(requestKey); });
    }, 400);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [
    enabled, deliveryMethod, latitude, longitude, address,
    promoCode, email, phone, subtotal, itemCount, requestKey,
  ]);

  return { preview, pricing: enabled && settledKey !== requestKey };
}
