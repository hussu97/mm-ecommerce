import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';

import ar from './i18n/seed/ar.json';
import en from './i18n/seed/en.json';
import {
  loyaltyFaq, loyaltyHeadline, loyaltySentence, ordinal, programParams, startDate, wholeAmount,
} from './loyalty';
import { loyaltyOffer } from './loyalty-schema';

const PROGRAM = { orders_required: 4, reward_amount: 20, starts_on: '2026-12-31' };
const CHANGED = { orders_required: 3, reward_amount: 12.5, starts_on: '2027-02-01' };

describe('the loyalty programme in words', () => {
  it('states the figures of the settings row and none of its own', () => {
    for (const text of [
      loyaltyHeadline(CHANGED), loyaltySentence(CHANGED), loyaltyFaq(CHANGED).answer,
      loyaltyOffer(CHANGED, 'en').description,
    ]) {
      expect(text).toContain('3rd');
      expect(text).toContain('12.50');
      expect(text).not.toMatch(/4th|\b20\b/);
    }
    expect(loyaltySentence(CHANGED)).toContain('1 February 2027');
  });

  it('counts in the language of the page', () => {
    expect([2, 3, 4, 11, 21, 22].map((n) => ordinal(n, 'en'))).toEqual(
      ['2nd', '3rd', '4th', '11th', '21st', '22nd'],
    );
    expect(ordinal(4, 'ar')).toBe('رابع');
    expect(loyaltyHeadline(PROGRAM, 'ar')).toBe('خصم 20 درهم على كل رابع طلب من الموقع');
    expect(loyaltySentence(PROGRAM, 'ar')).not.toMatch(/website|order|AED/);
    expect(startDate(PROGRAM, 'ar')).toBe('31 ديسمبر 2026');
  });

  it('drops the fils only when there are none', () => {
    expect([wholeAmount(20), wholeAmount('20.00'), wholeAmount(12.5)]).toEqual(['20', '20', '12.50']);
  });

  it('has every string it uses in both languages, with placeholders it can fill', () => {
    const params = new Set([
      ...Object.keys(programParams(PROGRAM, 'en')), 'saved', 'left', 'done', 'total',
    ]);
    const used = new Set<string>();
    for (const file of [
      'components/loyalty/LoyaltyCard.tsx', 'components/layout/PromoBanner.tsx',
      'app/[locale]/loyalty/page.tsx', 'app/[locale]/cart/page.tsx',
    ]) {
      const source = readFileSync(join(__dirname, '..', file), 'utf8');
      for (const [, key] of source.matchAll(/'(loyalty\.[a-z0-9_]+)'/g)) used.add(key);
    }
    for (const step of ['step1', 'step2', 'step3']) {
      used.add(`loyalty.${step}_title`);
      used.add(`loyalty.${step}_body`);
    }
    for (const term of ['who', 'since', 'reward', 'items', 'combine', 'expiry', 'cancel', 'change']) {
      used.add(`loyalty.term_${term}`);
    }
    for (const strings of [en, ar] as Record<string, string>[]) {
      for (const key of used) {
        expect(strings[key], key).toBeTruthy();
        for (const [, name] of strings[key].matchAll(/\{(\w+)\}/g)) {
          expect(params.has(name), `${key} uses {${name}}`).toBe(true);
        }
      }
    }
  });
});
