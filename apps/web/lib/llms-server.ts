import 'server-only';

import { deliveryApi, loyaltyApi } from '@/lib/api-server';
import { getBusinessDetails } from '@/lib/business';
import { loyaltySentence } from '@/lib/loyalty';
import type { ShopFacts } from '@/lib/llms';
import { getFeaturedPromo, offerSentence } from '@/lib/offer';
import { SITE_URL } from '@/lib/schema';

/** The facts `lib/llms.ts` writes out, fetched once for whichever file asks. */
export async function getShopFacts(): Promise<ShopFacts> {
  const [details, smallOrderFee, promo, loyalty] = await Promise.all([
    getBusinessDetails(),
    deliveryApi.smallOrderFee(),
    getFeaturedPromo(),
    loyaltyApi.program(),
  ]);
  return {
    details,
    smallOrderFee,
    offers: [
      offerSentence(promo),
      loyalty && `${loyaltySentence(loyalty)} Terms: ${SITE_URL}/en/loyalty`,
    ].filter((o): o is string => Boolean(o)),
  };
}
