import type { Schemas } from '@mm/types';

/**
 * What delivery costs, for the surfaces that state it with no address to price.
 *
 * Every figure comes off the live map (`GET /delivery/coverage`), the same rows
 * the checkout charges from. It replaced hand-typed copies in the structured
 * data, `llms.txt`, `llms-full.txt`, `ai-plugin.json` and the FAQ, all of which
 * went on publishing "free anywhere in Sharjah city" after the map was redrawn
 * and the checkout had started charging AED 10.
 *
 * So no figure here, ever. With no answer from the API each of these says
 * nothing about price, which is the safe way to be out of date.
 */

export type DeliveryBand = Schemas['DeliveryBandResponse'];

type Lang = 'en' | 'ar';

const AR_EMIRATE: Record<string, string> = {
  Dubai: 'دبي',
  Sharjah: 'الشارقة',
  Ajman: 'عجمان',
  'Abu Dhabi': 'أبوظبي والعين',
  'Umm al-Quwain': 'أم القيوين',
  'Ras al-Khaimah': 'رأس الخيمة',
  Fujairah: 'الفجيرة',
};

/** Al Ain is in the emirate of Abu Dhabi, and people ask for it by name. */
const EN_EMIRATE: Record<string, string> = { 'Abu Dhabi': 'Abu Dhabi and Al Ain' };

const range = (min: number, max: number) => (min === max ? `${max}` : `${min}–${max}`);

/** An emirate's second band is its outlying areas: Kalba, Hatta, Masfout. */
function isOutlying(band: DeliveryBand, all: DeliveryBand[]): boolean {
  return band.speed !== 'express' && all.some((b) => b.emirate === band.emirate && b !== band);
}

/** "Sharjah: AED 0–20, free from AED 50–75, same day when a slot is open" */
export function bandLine(band: DeliveryBand, all: DeliveryBand[], lang: Lang = 'en'): string {
  const ar = lang === 'ar';
  const { fee_min, fee_max, free_from_min, free_from_max } = band;
  const place = ar
    ? `${AR_EMIRATE[band.emirate] ?? band.emirate}${isOutlying(band, all) ? ' (المناطق البعيدة)' : ''}`
    : `${EN_EMIRATE[band.emirate] ?? band.emirate}${isOutlying(band, all) ? ' (outlying areas)' : ''}`;
  const parts: string[] = [];
  if (fee_min == null || fee_max == null) {
    parts.push(ar ? 'تُحتسب عند إتمام الطلب' : 'quoted at checkout');
  } else if (fee_max === 0) {
    parts.push(ar ? 'مجاني' : 'free');
  } else {
    parts.push(ar ? `${range(fee_min, fee_max)} درهم` : `AED ${range(fee_min, fee_max)}`);
    if (free_from_min != null && free_from_max != null) {
      parts.push(
        ar
          ? `ومجاني للطلبات من ${range(free_from_min, free_from_max)} درهم`
          : `free from AED ${range(free_from_min, free_from_max)}`,
      );
    }
  }
  parts.push(
    band.speed === 'express'
      ? ar ? 'في اليوم نفسه حسب المواعيد المتاحة' : 'same day when a slot is open'
      : ar ? 'في اليوم التالي' : 'next day',
  );
  return `${place}: ${parts.join(ar ? '، ' : ', ')}`;
}

/** Question and answer for the FAQ page and `llms-full.txt`. */
export function deliveryFaq(
  bands: DeliveryBand[],
  lang: Lang = 'en',
): { question: string; answer: string } | null {
  if (bands.length === 0) return null;
  const lines = bands.map((b) => bandLine(b, bands, lang));
  return lang === 'ar'
    ? {
        question: 'كم رسوم التوصيل في كل إمارة؟',
        answer: `${lines.join('. ')}. تختلف الرسوم حسب المنطقة داخل الإمارة، ويظهر لك المبلغ الدقيق عند إدخال عنوانك.`,
      }
    : {
        question: 'What are the delivery fees in each emirate?',
        answer: `${lines.join('. ')}. Where there is a range, it depends on the area: put your address in and you see the exact fee before you pay.`,
      };
}

// ─── Structured data ──────────────────────────────────────────────────────────

const aed = (value: number) => ({
  '@type': 'MonetaryAmount' as const,
  value,
  currency: 'AED',
});

/** `maxValue` is Google's term for a fee that varies: "up to". */
function rate(band: DeliveryBand) {
  return band.fee_min === band.fee_max
    ? aed(band.fee_max!)
    : { '@type': 'MonetaryAmount' as const, maxValue: band.fee_max!, currency: 'AED' };
}

const days = (minValue: number, maxValue: number) => ({
  '@type': 'QuantitativeValue' as const,
  minValue,
  maxValue,
  unitCode: 'DAY',
});

const region = (band: DeliveryBand) => ({
  '@type': 'DefinedRegion' as const,
  addressCountry: 'AE',
  addressRegion: band.emirate,
});

/**
 * One band per emirate, because an emirate is as fine as `DefinedRegion` goes.
 * The same-day one where there is one: nearly every order goes there, and a
 * second entry for the same region reads as a contradiction rather than a
 * detail. The outlying areas are in `bandLine`, which can name them.
 */
function perEmirate(bands: DeliveryBand[]): DeliveryBand[] {
  return bands.filter((b) => b.fee_max != null && !isOutlying(b, bands));
}

/** `Offer.shippingDetails`. */
export function shippingDetails(bands: DeliveryBand[]) {
  return perEmirate(bands).map((band) => ({
    '@type': 'OfferShippingDetails' as const,
    shippingDestination: region(band),
    shippingRate: rate(band),
    deliveryTime: {
      '@type': 'ShippingDeliveryTime' as const,
      handlingTime: days(0, 1),
      transitTime: band.speed === 'express' ? days(0, 0) : days(1, 1),
    },
  }));
}

/**
 * The business's own shipping policy, which is the one place the vocabulary can
 * say "free over AED 75": two conditions for a region, split on `orderValue`.
 * The split is at the band's dearest threshold, so the free half is true
 * everywhere in the emirate.
 */
export function shippingService(bands: DeliveryBand[]) {
  const priced = perEmirate(bands);
  if (priced.length === 0) return null;
  return {
    '@type': 'ShippingService' as const,
    name: 'Delivery across the UAE',
    fulfillmentType: 'https://schema.org/FulfillmentTypeDelivery',
    handlingTime: { '@type': 'ServicePeriod' as const, duration: days(0, 1) },
    shippingConditions: priced.flatMap((band) => {
      const base = {
        '@type': 'ShippingConditions' as const,
        shippingDestination: region(band),
        transitTime: {
          '@type': 'ServicePeriod' as const,
          duration: band.speed === 'express' ? days(0, 0) : days(1, 1),
        },
      };
      const freeFrom = band.free_from_max;
      if (!freeFrom) return [{ ...base, shippingRate: rate(band) }];
      const orders = (minValue: number, maxValue?: number) => ({
        '@type': 'MonetaryAmount' as const,
        minValue,
        ...(maxValue === undefined ? {} : { maxValue }),
        currency: 'AED',
      });
      return [
        { ...base, orderValue: orders(0, freeFrom - 0.01), shippingRate: rate(band) },
        { ...base, orderValue: orders(freeFrom), shippingRate: aed(0) },
      ];
    }),
  };
}
