'use client';

import Link from 'next/link';
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { analytics } from '@/lib/analytics';
import { useTranslation } from '@/lib/i18n/TranslationProvider';
import { programParams, type LoyaltyProgram } from '@/lib/loyalty';
import type { AdvertisedPromo } from '@/lib/types';
import { CouponCode } from '@/components/promo/CouponCode';
import { offerEndDate } from '@/lib/offer-ends';
import { cn } from '@/lib/utils';
import { Icon } from '@/components/ui/Icon';

const DISMISS_KEY = 'mm_promo_banner_dismissed';

/** How long each offer is on screen while the strip turns by itself. */
const TURN_MS = 6000;

const LINK_CLASS = 'inline-flex items-center gap-2 hover:opacity-90 transition-opacity';

/**
 * What is on offer, said before anybody has decided to buy.
 *
 * Up to two offers: the new-customer coupon and the loyalty programme. With
 * both running it is one strip that scrolls between them, by itself, by swipe
 * or by the dots; with one it is a plain strip.
 *
 * Every figure comes from the row the checkout will validate against, handed
 * down from the server, so a figure changed in the admin changes this strip,
 * the basket and the discount at the same instant. It follows that there is no
 * slide for an offer that is not running — a strip advertising a code that
 * `validate` refuses is worse than no strip at all.
 *
 * Both are **props** rather than fetches of its own. The homepage already asks
 * for them, to state the offers in structured data for crawlers that never run
 * this file, and a second request would buy a duplicate round trip and a flash
 * of empty bar for nothing.
 */
export function PromoBanner({
  promo, loyalty = null,
}: {
  promo: AdvertisedPromo | null;
  loyalty?: LoyaltyProgram | null;
}) {
  const { t, locale } = useTranslation();
  const [visible, setVisible] = useState(false);

  // Read after mount, not during render: `sessionStorage` does not exist on the
  // server, and a bar rendered on the server and removed on hydration is a
  // layout shift on the first paint of the homepage.
  useEffect(() => {
    const dismissed = sessionStorage.getItem(DISMISS_KEY);
    if (!dismissed) setVisible(true);
  }, []);

  // The copy here is percentage-shaped, so a fixed-amount coupon gets no slide
  // until there is wording that fits it — see `isAdvertisable` on the homepage,
  // which is the same guard the tray uses.
  const showable =
    promo !== null && promo.discount_type === 'percentage' && promo.first_orders_limit !== null;

  useEffect(() => {
    if (!visible || !showable || !promo) return;
    // Without this the click has no denominator: taps were counted and the
    // homepages that carried the offer and were scrolled past were not.
    analytics.couponBannerShown({
      code: promo.code,
      percent: Number(promo.discount_value),
    });
  }, [visible, showable, promo]);

  useEffect(() => {
    if (!visible || !loyalty) return;
    analytics.loyaltyBannerShown({
      orders_required: loyalty.orders_required,
      reward: loyalty.reward_amount,
    });
  }, [visible, loyalty]);

  if (!visible) return null;

  const slides: { key: string; label: string; content: ReactNode }[] = [];

  if (showable && promo && promo.first_orders_limit !== null) {
    // The Arabic spelling is a second name for the same row, so either one
    // applies the same coupon. Show the one the page is being read in.
    const code = (locale === 'ar' && promo.code_ar) || promo.code;
    // Off the row like every other figure here; absent for an open-ended campaign.
    const ends = offerEndDate(promo.valid_until, locale);
    const title = t('promo.new_customer_title', {
      percent: promo.discount_value,
      orders: promo.first_orders_limit,
    });
    slides.push({
      key: 'coupon',
      label: title,
      content: (
        <Link
          href={`/${locale}/all-products`}
          onClick={() => analytics.couponBannerClicked({ code: promo.code })}
          className={LINK_CLASS}
        >
          <Icon name="local_offer" className="text-sm" />
          <span className="inline-flex flex-wrap items-center justify-center gap-x-1.5 gap-y-1">
            <span>{title}</span>
            <span aria-hidden className="opacity-50">·</span>
            <span>{t('promo.use_code')}</span>
            <CouponCode code={code} tone="dark" />
            {ends && (
              <>
                <span aria-hidden className="opacity-50">·</span>
                <span>{t('promo.ends', { date: ends })}</span>
              </>
            )}
          </span>
        </Link>
      ),
    });
  }

  if (loyalty) {
    const title = t('loyalty.headline', programParams(loyalty, locale));
    slides.push({
      key: 'loyalty',
      label: title,
      content: (
        <Link
          href={`/${locale}/loyalty`}
          onClick={() => analytics.loyaltyBannerClicked()}
          className={LINK_CLASS}
        >
          <Icon name="card_giftcard" className="text-sm" />
          <span className="inline-flex flex-wrap items-center justify-center gap-x-1.5 gap-y-1">
            <span>{title}</span>
            {/* The headline already fills a phone's width. */}
            <span aria-hidden className="hidden sm:inline opacity-50">·</span>
            <span className="hidden sm:inline">{t('loyalty.details')}</span>
          </span>
        </Link>
      ),
    });
  }

  if (slides.length === 0) return null;

  const dismiss = () => {
    sessionStorage.setItem(DISMISS_KEY, '1');
    setVisible(false);
  };

  return (
    <div className="bg-primary text-white text-center text-xs tracking-widest uppercase relative font-body">
      {slides.length === 1 ? (
        <div className="py-2.5 px-10">{slides[0].content}</div>
      ) : (
        <Rail slides={slides} />
      )}
      <button
        onClick={dismiss}
        className="absolute end-3 top-1/2 -translate-y-1/2 opacity-70 hover:opacity-100 transition-opacity"
        aria-label={t('promo.dismiss_banner')}
      >
        <Icon name="close" className="text-sm" />
      </button>
    </div>
  );
}

/**
 * The offers side by side, one in view. Native scrolling with snap points, so a
 * swipe is the browser's own and Arabic runs the other way without being told.
 *
 * It turns by itself until somebody takes over, and never for a reader who has
 * asked for less motion. Hovering or tabbing in holds it still.
 */
function Rail({ slides }: { slides: { key: string; label: string; content: ReactNode }[] }) {
  const rail = useRef<HTMLDivElement>(null);
  const [index, setIndex] = useState(0);
  const [held, setHeld] = useState(false);
  const [taken, setTaken] = useState(false);
  const count = slides.length;

  const show = useCallback((next: number) => {
    const el = rail.current;
    if (!el) return;
    // Scroll positions run negative in a right-to-left scroller.
    const rtl = getComputedStyle(el).direction === 'rtl';
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    el.scrollTo({
      left: next * el.clientWidth * (rtl ? -1 : 1),
      behavior: reduced ? 'auto' : 'smooth',
    });
  }, []);

  useEffect(() => {
    if (held || taken) return;
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    const timer = setTimeout(() => show((index + 1) % count), TURN_MS);
    return () => clearTimeout(timer);
  }, [index, count, held, taken, show]);

  return (
    <div
      onMouseEnter={() => setHeld(true)}
      onMouseLeave={() => setHeld(false)}
      onFocus={() => setHeld(true)}
      onBlur={() => setHeld(false)}
    >
      <div
        ref={rail}
        onScroll={(e) => {
          const el = e.currentTarget;
          if (el.clientWidth) setIndex(Math.round(Math.abs(el.scrollLeft) / el.clientWidth));
        }}
        onTouchStart={() => setTaken(true)}
        onWheel={(e) => { if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) setTaken(true); }}
        className="mm-rail flex overflow-x-auto snap-x snap-mandatory overscroll-x-contain"
      >
        {slides.map((slide) => (
          <div
            key={slide.key}
            className="w-full shrink-0 snap-center flex items-center justify-center pt-2.5 pb-5 px-10"
          >
            {slide.content}
          </div>
        ))}
      </div>
      <div className="absolute bottom-0.5 inset-x-0 flex justify-center">
        {slides.map((slide, i) => (
          <button
            key={slide.key}
            type="button"
            aria-label={slide.label}
            aria-current={i === index}
            onClick={() => { setTaken(true); show(i); }}
            className="p-1.5"
          >
            <span
              className={cn(
                'block h-1 rounded-full bg-white transition-all duration-300',
                i === index ? 'w-4 opacity-90' : 'w-1 opacity-40',
              )}
            />
          </button>
        ))}
      </div>
    </div>
  );
}
