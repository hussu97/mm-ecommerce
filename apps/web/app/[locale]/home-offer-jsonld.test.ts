/**
 * What the homepage tells a crawler about the coupon.
 *
 * This node is the one part of the offer that outlives the page view: a search
 * engine caches it and an answer engine quotes it back to somebody who never
 * visited. That makes a wrong claim here more expensive than a wrong pixel — a
 * stale code arrives at the checkout and is refused, and the shop looks like it
 * reneged. So the rules are narrow: state only what the row says, state nothing
 * at all when there is no row, and never invent an end date.
 */

import { describe, expect, it } from 'vitest';

import { isAdvertisable, offerHeadline, offerSentence } from '@/lib/offer';
import { buildJsonLd, buildOffer } from './page';

const COUPON = {
  code: 'NEW',
  code_ar: 'جديد',
  discount_type: 'percentage' as const,
  discount_value: 20,
  max_discount_amount: 30,
  first_orders_limit: 3,
  requires_phone_verification: true,
  valid_until: '2026-12-31T20:00:00Z',
};

describe('the homepage offer node', () => {
  it('states the coupon the checkout will actually honour', () => {
    const offer = buildOffer(COUPON)!;

    expect(offer['@type']).toBe('Offer');
    expect(offer.discountCode).toBe('NEW');
    expect(offer.discount).toBe(20);
    expect(offer.priceCurrency).toBe('AED');
    expect(offer.name).toContain('20%');
    expect(offer.name).toContain('3 orders');
    expect(offer.description).toContain('AED 30');
  });

  it('names the code, in every surface that states the offer', () => {
    // Every hand-written version of this sentence forgot it. An answer engine
    // telling somebody about a discount they then cannot find is worse than not
    // mentioning the discount at all.
    const sentence = offerSentence(COUPON)!;
    expect(sentence).toContain('NEW');
    expect(sentence).toContain('20%');
    expect(sentence).toContain('first 3 orders');
    // And the phone gate is described as the delivery-only rule it is.
    expect(sentence).toContain('delivery orders need a verified mobile number');
    // The JSON-LD quotes the same sentence, so the two cannot drift.
    expect(buildOffer(COUPON)!.description).toBe(sentence);
  });

  it('does not claim a verified number is needed when the coupon does not ask', () => {
    const sentence = offerSentence({ ...COUPON, requires_phone_verification: false })!;
    expect(sentence).not.toContain('verified mobile');
  });

  it('says nothing about an offer that is not running', () => {
    expect(offerSentence(null)).toBeNull();
  });

  it('states the offer in the language of the page carrying it', () => {
    // This shipped English-only and appended "New customers: 15% off your first
    // 3 orders with code NEW." to an otherwise Arabic meta description — which
    // is the exact string a search engine prints as the Arabic snippet.
    const ar = offerSentence(COUPON, 'ar')!;
    expect(ar).toContain('العملاء الجدد');
    // The code and the figures stay in Latin script — they are what the
    // customer types and what the checkout matches on.
    expect(ar).toContain('NEW');
    expect(ar).toContain('20');
    expect(ar).toContain('3');
    // No English prose smuggled into the Arabic sentence.
    expect(ar).not.toMatch(/New customers|off per order|Limited-time/);

    const en = offerSentence(COUPON, 'en')!;
    expect(en).toContain('New customers');
    // And no Arabic in the English one.
    expect(en).not.toMatch(/[؀-ۿ]/);
  });

  it("gives the JSON-LD Offer a name and a link in the page's language", () => {
    const ar = buildOffer(COUPON, 'ar')!;
    expect(ar.name).toContain('خصم');
    expect(ar.name).not.toMatch(/off your first/);
    expect(ar.url).toContain('/ar/');
    // One campaign, so one @id across both languages — only the prose differs.
    expect(ar['@id']).toBe(buildOffer(COUPON, 'en')!['@id']);
  });

  it('defaults to English for the machine-readable files', () => {
    // llms.txt, llms-full.txt and ai-plugin.json are English by construction
    // and call this with no locale at all.
    expect(offerSentence(COUPON)).toBe(offerSentence(COUPON, 'en'));
    expect(offerHeadline(COUPON)).toBe(offerHeadline(COUPON, 'en'));
  });

  it('says when the campaign closes', () => {
    // Without it the offer reads as perpetual, and a crawler keeps quoting a
    // campaign that ended months ago.
    expect(buildOffer(COUPON)!.validThrough).toBe('2026-12-31T20:00:00Z');
  });

  it('does not invent an end date for an open-ended campaign', () => {
    const offer = buildOffer({ ...COUPON, valid_until: null })!;
    expect(offer).not.toHaveProperty('validThrough');
  });

  it('says in words when the offer ends, in both languages', () => {
    // The prose is what llms.txt, ai-plugin.json and the JSON-LD description
    // publish, so the deadline has to be in it, not only in `validThrough`.
    expect(offerSentence(COUPON)).toMatch(/\. Offer ends Dec 31\.$/);
    expect(offerSentence(COUPON)).not.toContain('Limited-time');
    expect(offerSentence(COUPON, 'ar')).toMatch(/ينتهي العرض في 31 ديسمبر\.$/);
  });

  it('falls back to "limited-time" rather than inventing a deadline', () => {
    const open = { ...COUPON, valid_until: null };
    expect(offerSentence(open)).toMatch(/Limited-time promotion\.$/);
    expect(offerSentence(open)).not.toContain('Offer ends');
    expect(offerSentence(open, 'ar')).toMatch(/عرض لفترة محدودة\.$/);
  });

  it('publishes nothing at all when no campaign is running', () => {
    // Not an empty node, not a node with blanks in it. The absence of the
    // campaign has to be the absence of the claim.
    expect(buildOffer(null)).toBeNull();
    expect(isAdvertisable(null)).toBe(false);
  });

  it('refuses to describe a coupon it has no honest wording for', () => {
    // The copy is percentage-shaped, so a fixed 20-dirham coupon would be
    // published as "20% off" — and unlike a mistake on screen, this one gets
    // repeated by machines to people who never saw the page.
    expect(buildOffer({ ...COUPON, discount_type: 'fixed', discount_value: 20 })).toBeNull();
    // Same for a coupon that is not an acquisition offer at all.
    expect(buildOffer({ ...COUPON, first_orders_limit: null })).toBeNull();
  });
});

describe('the loyalty programme on the homepage graph', () => {
  const BUSINESS = {
    phone: '+971 50 000 0000',
    whatsapp: 'https://wa.me/971500000000',
    email: 'shop@example.com',
    pickupPoints: [],
    coverage: [],
  };
  const LOYALTY = { orders_required: 4, reward_amount: 20, starts_on: '2026-12-31' };
  const graph = (...args: Parameters<typeof buildJsonLd>) =>
    buildJsonLd(...args)['@graph'] as unknown as Record<string, unknown>[];
  const makesOffer = (nodes: Record<string, unknown>[]) =>
    nodes.find((n) => 'makesOffer' in n)?.makesOffer;

  it('hangs off the bakery beside the coupon, and alone once the coupon ends', () => {
    const both = graph([], [], COUPON, 'en', LOYALTY, BUSINESS);
    expect(makesOffer(both)).toEqual([
      { '@id': expect.stringContaining('#new-customer-offer') },
      { '@id': expect.stringContaining('#loyalty-offer') },
    ]);
    const alone = graph([], [], null, 'ar', LOYALTY, BUSINESS);
    expect(makesOffer(alone)).toEqual({ '@id': expect.stringContaining('#loyalty-offer') });
    expect(alone.at(-1)).toMatchObject({
      '@type': 'Offer', discount: 20, validFrom: '2026-12-31',
      url: expect.stringContaining('/ar/loyalty'),
    });
  });

  it('goes when the programme does', () => {
    expect(makesOffer(graph([], [], null, 'en', null, BUSINESS))).toBeUndefined();
  });
});
