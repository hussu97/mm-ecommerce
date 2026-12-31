import type { Schemas } from '@mm/types';

/**
 * The loyalty programme, in words.
 *
 * Every figure comes off the settings row the console edits
 * (`GET /loyalty/program`), so changing the terms there changes the strip, the
 * cards, the terms page, the structured data and the `llms*.txt` files
 * together. Nothing here states a number of its own.
 *
 * No fetching in this file: the client components share it with the server.
 */

export type LoyaltyProgram = Schemas['LoyaltyProgramResponse'];
export type LoyaltyStatus = Schemas['LoyaltyStatus'];

type Lang = 'en' | 'ar';

/** 20 rather than "20.00"; 12.5 keeps its half. */
export function wholeAmount(value: number | string): string {
  const n = Number(value);
  return Number.isInteger(n) ? String(n) : n.toFixed(2);
}

const AR_ORDINALS: Record<number, string> = {
  2: 'ثاني', 3: 'ثالث', 4: 'رابع', 5: 'خامس', 6: 'سادس',
  7: 'سابع', 8: 'ثامن', 9: 'تاسع', 10: 'عاشر',
};

/** "4th" / "رابع" — for "every 4th order" / "كل رابع طلب". */
export function ordinal(n: number, locale: string): string {
  if (locale === 'ar') return AR_ORDINALS[n] ?? String(n);
  const rule = new Intl.PluralRules('en', { type: 'ordinal' }).select(n);
  return `${n}${{ one: 'st', two: 'nd', few: 'rd', other: 'th' }[rule as 'one' | 'two' | 'few' | 'other']}`;
}

/** The first day that counts, as copy: "31 December 2026" / "31 ديسمبر 2026". */
export function startDate(program: LoyaltyProgram, locale: string): string {
  return new Intl.DateTimeFormat(locale === 'ar' ? 'ar-u-nu-latn' : 'en-GB', {
    day: 'numeric',
    month: 'long',
    year: 'numeric',
    timeZone: 'UTC',
  }).format(new Date(`${program.starts_on}T00:00:00Z`));
}

/** The placeholders every `loyalty.*` string about the programme uses. */
export function programParams(program: LoyaltyProgram, locale: string) {
  return {
    amount: wholeAmount(program.reward_amount),
    nth: ordinal(program.orders_required, locale),
    date: startDate(program, locale),
  };
}

// ─── For the surfaces with no translation context ─────────────────────────────
//
// Route handlers and `generateMetadata`, as in `lib/offer.ts` and for the same
// reason: two strings kept side by side beat a translations fetch per sentence.

export function loyaltyHeadline(program: LoyaltyProgram, locale: Lang = 'en'): string {
  const { amount, nth } = programParams(program, locale);
  return locale === 'ar'
    ? `خصم ${amount} درهم على كل ${nth} طلب من الموقع`
    : `AED ${amount} off every ${nth} website order`;
}

export function loyaltySentence(program: LoyaltyProgram, locale: Lang = 'en'): string {
  const { date } = programParams(program, locale);
  return locale === 'ar'
    ? `مكافآت الولاء: ${loyaltyHeadline(program, 'ar')}. يُطبّق الخصم تلقائياً على ` +
        `المنتجات (لا يشمل الرسوم)، وتُحتسب الطلبات برقم الهاتف اعتباراً من ${date}. ` +
        'لا تسجيل ولا تاريخ انتهاء، ولا يُدمج مع أكواد الخصم.'
    : `Loyalty rewards: ${loyaltyHeadline(program)}. It is taken off the items ` +
        `automatically (not off fees), counted by phone number from ${date}. ` +
        'No sign-up, no expiry, and not combined with promo codes.';
}

/** Question and answer for the FAQ page and `llms-full.txt`. */
export function loyaltyFaq(
  program: LoyaltyProgram,
  locale: Lang = 'en',
): { question: string; answer: string } {
  const { amount, nth } = programParams(program, locale);
  return locale === 'ar'
    ? {
        question: 'هل لديكم برنامج ولاء؟',
        answer:
          `نعم. تحصل على خصم ${amount} درهم على كل ${nth} طلب من موقعنا. لا حاجة ` +
          'للتسجيل، فنحن نحتسب طلباتك برقم هاتفك ونطبّق الخصم تلقائياً، ولا تنتهي ' +
          'صلاحيته. [اقرأ الشروط](/loyalty).',
      }
    : {
        question: 'Do you have a loyalty programme?',
        answer:
          `Yes. Every ${nth} order on our website gets AED ${amount} off. There is ` +
          'nothing to join: we count your orders by phone number, the discount comes ' +
          'off by itself, and it never expires. [Read the terms](/loyalty).',
      };
}
