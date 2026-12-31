'use client';

import Link from 'next/link';
import { useEffect, useRef } from 'react';

import { Icon } from '@/components/ui/Icon';
import { analytics } from '@/lib/analytics';
import { useTranslation } from '@/lib/i18n/TranslationProvider';
import {
  programParams, wholeAmount, type LoyaltyProgram, type LoyaltyStatus,
} from '@/lib/loyalty';
import { cn } from '@/lib/utils';

type Surface = 'cart' | 'checkout' | 'confirmation';

/** Past this many the steps are slivers, so the bar becomes one length. */
const MAX_STEPS = 12;

function stateOf(status: LoyaltyStatus) {
  if (status.reward_applied) return 'reward_applied' as const;
  if (status.reward_saved) return 'reward_saved' as const;
  return status.orders_left === 1 ? ('next_order' as const) : ('in_progress' as const);
}

/**
 * Which sentence to say. Two tenses, because the basket and the checkout talk
 * about an order that has not been placed and the confirmation about one that
 * has. The counting itself is the server's, with this order already in it.
 */
function messageKey(status: LoyaltyStatus, surface: Surface): string {
  const state = stateOf(status);
  if (surface === 'confirmation') {
    if (state === 'reward_applied') {
      return status.orders_left === 1 ? 'loyalty.done_applied_next' : 'loyalty.done_applied';
    }
    return state === 'in_progress' ? 'loyalty.done_left' : 'loyalty.done_next';
  }
  return {
    reward_applied: 'loyalty.place_applied',
    reward_saved: 'loyalty.place_saved',
    next_order: 'loyalty.place_next',
    in_progress: 'loyalty.place_left',
  }[state];
}

/**
 * The loyalty programme, where an order is being decided or has just been made.
 *
 * With a `status` it is about this customer: a step filled per order, this one
 * included, and what is left. Without one it is the general offer: what the
 * reward is and that there is nothing to join.
 */
export function LoyaltyCard({
  program, status, surface, className,
}: {
  program?: LoyaltyProgram;
  status?: LoyaltyStatus | null;
  surface: Surface;
  className?: string;
}) {
  const { t, locale } = useTranslation();

  const visible = Boolean(status || program);
  const state = status ? stateOf(status) : 'generic';
  const completed = status?.completed;
  const reported = useRef(false);
  useEffect(() => {
    if (!visible || reported.current) return;
    reported.current = true;
    analytics.loyaltyCardShown({ surface, state, completed });
  }, [visible, surface, state, completed]);

  if (!status && !program) return null;

  const link = (
    <Link
      href={`/${locale}/loyalty`}
      className="font-body text-xs text-gray-400 underline underline-offset-2 hover:text-primary transition-colors"
    >
      {t('loyalty.details')}
    </Link>
  );
  const frame = cn('rounded-sm border border-secondary/40 bg-white p-4', className);

  if (!status) {
    const params = programParams(program!, locale);
    return (
      <section aria-label={t('loyalty.title')} className={cn(frame, 'flex items-start gap-3')}>
        <Icon name="card_giftcard" className="text-xl text-secondary shrink-0" />
        <div className="min-w-0 space-y-1">
          <p className="font-body text-sm font-medium text-gray-900 leading-snug">
            {t('loyalty.headline', params)}
          </p>
          <p className="font-body text-xs text-gray-500 leading-relaxed">{t('loyalty.how')}</p>
          {link}
        </div>
      </section>
    );
  }

  const { orders_required: total } = status;
  return (
    <section aria-label={t('loyalty.title')} className={cn(frame, 'space-y-2.5')}>
      <div className="flex items-baseline justify-between gap-3">
        <p className="font-body text-[11px] uppercase tracking-[0.18em] text-gray-400">
          {t('loyalty.title')}
        </p>
        <p className="font-body text-xs text-gray-500 shrink-0">
          {t('loyalty.count', { done: status.completed, total })}
        </p>
      </div>
      <Steps done={status.completed} total={total} label={t('loyalty.progress_label')} />
      <p className="font-body text-sm text-gray-800 leading-snug">
        {t(messageKey(status, surface), {
          amount: wholeAmount(status.reward_amount),
          saved: wholeAmount(status.discount_amount),
          left: status.orders_left,
        })}
      </p>
      {link}
    </section>
  );
}

function Steps({ done, total, label }: { done: number; total: number; label: string }) {
  return (
    <div
      role="progressbar"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={total}
      aria-valuenow={done}
      className="flex gap-1"
    >
      {total <= MAX_STEPS ? (
        Array.from({ length: total }, (_, i) => (
          <span
            key={i}
            className={cn('h-1 flex-1 rounded-full', i < done ? 'bg-primary' : 'bg-secondary/25')}
          />
        ))
      ) : (
        <span className="h-1 w-full rounded-full bg-secondary/25 overflow-hidden">
          <span
            className="block h-full bg-primary"
            style={{ width: `${(done / total) * 100}%` }}
          />
        </span>
      )}
    </div>
  );
}
