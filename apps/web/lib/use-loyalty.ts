'use client';

import { useEffect, useState } from 'react';

import { loyaltyApi } from '@/lib/api-client';
import { guestAddresses } from '@/lib/guest-addresses';
import type { LoyaltyProgram, LoyaltyStatus } from '@/lib/loyalty';

/**
 * The phone number this browser already holds: the one typed into a checkout
 * still open in this tab, else the one on the guest's saved address. Null
 * leaves it to the server, which knows a signed-in customer's own number and
 * the one a returning guest last ordered with.
 */
function phoneOnThisDevice(): string | null {
  try {
    const draft = JSON.parse(sessionStorage.getItem('mm_checkout') ?? '{}') as { phone?: unknown };
    if (typeof draft.phone === 'string' && draft.phone.trim()) return draft.phone.trim();
  } catch {
    // Storage refused or holds something else; the address book is next.
  }
  const saved = guestAddresses.list();
  return (saved.find((a) => a.is_default) ?? saved[0])?.phone || null;
}

export interface LoyaltyState {
  program: LoyaltyProgram;
  /** Null when nobody can say who is shopping. */
  status: LoyaltyStatus | null;
}

/**
 * The loyalty programme and where this basket's shopper stands in it.
 *
 * Null until both answers are in, and for as long as no programme is running.
 * The two arrive together on purpose, so a known customer is not shown the
 * general offer first. A failed request leaves the last answer alone.
 */
export function useLoyalty({
  subtotal, promoApplied,
}: {
  subtotal: number;
  promoApplied: boolean;
}): LoyaltyState | null {
  const [state, setState] = useState<LoyaltyState | null>(null);

  useEffect(() => {
    if (subtotal <= 0) return;
    let cancelled = false;
    Promise.all([
      loyaltyApi.program(),
      loyaltyApi.status({
        phone: phoneOnThisDevice(),
        order_subtotal: subtotal,
        promo_applied: promoApplied,
      }),
    ])
      .then(([program, status]) => {
        if (!cancelled) setState(program ? { program, status } : null);
      })
      .catch(() => { /* an advert that did not load is not an error to show */ });
    return () => { cancelled = true; };
  }, [subtotal, promoApplied]);

  return state;
}
