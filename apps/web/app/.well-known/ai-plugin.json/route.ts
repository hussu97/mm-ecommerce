import { NextResponse } from 'next/server';

import { SUMMARY, shopSections } from '@/lib/llms';
import { getShopFacts } from '@/lib/llms-server';
import { SITE_URL } from '@/lib/schema';

/**
 * A description of the shop at an address some crawlers still ask for.
 *
 * The format belonged to ChatGPT plugins, which are gone. It used to name an
 * OpenAPI document at `/api/openapi.json` that has never existed, so anything
 * following the file reached a 404. It now points at the catalogue that does,
 * and the description is the same text as `llms.txt`, from the same rows.
 */
export const revalidate = 3600;

export async function GET() {
  const facts = await getShopFacts();
  return NextResponse.json({
    schema_version: 'v1',
    name_for_human: 'Melting Moments Cakes',
    name_for_model: 'melting_moments_cakes',
    description_for_human:
      'Bakery in Sharjah, UAE. Brownies, cookies, cookie melts, cakes and desserts, delivered to every emirate.',
    description_for_model: `${SUMMARY}\n\n${shopSections(facts)}`,
    auth: { type: 'none' },
    logo_url: `${SITE_URL}/images/logos/color_logo.jpeg`,
    contact_email: facts.details.email,
    legal_info_url: `${SITE_URL}/en/privacy`,
    llms_txt: `${SITE_URL}/llms-full.txt`,
  });
}
