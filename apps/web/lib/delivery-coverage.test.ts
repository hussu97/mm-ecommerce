import { describe, expect, it } from 'vitest';

import { bandLine, deliveryFaq, shippingDetails, shippingService, type DeliveryBand } from './delivery-coverage';

const band = (overrides: Partial<DeliveryBand>): DeliveryBand => ({
  emirate: 'Sharjah',
  speed: 'express',
  fee_min: 0,
  fee_max: 20,
  free_from_min: 50,
  free_from_max: 75,
  ...overrides,
});
const SHARJAH = band({});
const KALBA = band({ speed: 'next_day', fee_min: 50, fee_max: 80, free_from_min: 100, free_from_max: 200 });
const ABU_DHABI = band({
  emirate: 'Abu Dhabi', speed: 'next_day', fee_min: 80, fee_max: 80, free_from_min: 200, free_from_max: 200,
});
const ALL = [SHARJAH, ABU_DHABI, KALBA];

describe('bandLine', () => {
  it('states a range as a range and a flat fee once', () => {
    expect(bandLine(SHARJAH, ALL)).toBe(
      'Sharjah: AED 0–20, free from AED 50–75, same day when a slot is open',
    );
    expect(bandLine(ABU_DHABI, ALL)).toBe(
      'Abu Dhabi and Al Ain: AED 80, free from AED 200, next day',
    );
  });

  it("names an emirate's second band as its outlying areas", () => {
    expect(bandLine(KALBA, ALL)).toMatch(/^Sharjah \(outlying areas\): AED 50–80/);
    expect(bandLine(KALBA, ALL, 'ar')).toMatch(/^الشارقة \(المناطق البعيدة\): 50–80 درهم/);
  });

  it('makes no claim it has no figure for', () => {
    expect(bandLine(band({ free_from_min: null, free_from_max: null }), ALL)).not.toContain('free');
    expect(bandLine(band({ fee_min: null, fee_max: null }), ALL)).toContain('quoted at checkout');
  });
});

it('answers nothing at all when the map cannot be read', () => {
  expect(deliveryFaq([])).toBeNull();
  expect(shippingDetails([])).toEqual([]);
  expect(shippingService([])).toBeNull();
});

describe('structured data', () => {
  it('has one rate per emirate, "up to" where it varies', () => {
    const details = shippingDetails(ALL);
    expect(details.map((d) => d.shippingDestination.addressRegion)).toEqual(['Sharjah', 'Abu Dhabi']);
    expect(details[0].shippingRate).toEqual({ '@type': 'MonetaryAmount', maxValue: 20, currency: 'AED' });
    expect(details[1].shippingRate).toEqual({ '@type': 'MonetaryAmount', value: 80, currency: 'AED' });
  });

  it('promises free delivery only from the basket that earns it everywhere in the emirate', () => {
    const [charged, free] = shippingService(ALL)!.shippingConditions;
    expect(charged).toMatchObject({ orderValue: { minValue: 0, maxValue: 74.99 } });
    expect(free).toMatchObject({ orderValue: { minValue: 75 }, shippingRate: { value: 0 } });
  });
});
