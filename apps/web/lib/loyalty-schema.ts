import { loyaltyHeadline, loyaltySentence, type LoyaltyProgram } from '@/lib/loyalty';
import { BUSINESS_ID } from '@/lib/schema';

const SITE_URL = process.env.NEXT_PUBLIC_SITE_URL ?? 'https://meltingmomentscakes.com';

/**
 * The programme as a schema.org `Offer`, for the homepage and its own page.
 *
 * An `Offer` and not a `MemberProgram`: Google reads that type as member prices
 * or points on products, and this is neither. The figures are the settings
 * row's and the node goes when the programme does. No `validThrough`, because
 * there is no end date to state.
 */
export function loyaltyOffer(program: LoyaltyProgram, locale: 'en' | 'ar') {
  return {
    '@type': 'Offer' as const,
    '@id': `${SITE_URL}/#loyalty-offer`,
    name: loyaltyHeadline(program, locale),
    description: loyaltySentence(program, locale),
    url: `${SITE_URL}/${locale}/loyalty`,
    discount: Number(program.reward_amount),
    priceCurrency: 'AED',
    validFrom: program.starts_on,
    seller: { '@id': BUSINESS_ID },
  };
}
