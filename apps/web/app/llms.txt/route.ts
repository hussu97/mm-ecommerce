import { NextResponse } from 'next/server';

import { feedApi } from '@/lib/api-server';
import { offerPrice } from '@/lib/pricing';
import { SITE_URL } from '@/lib/schema';
import { SUMMARY, shopSections } from '@/lib/llms';
import { getShopFacts } from '@/lib/llms-server';

/**
 * The short file, in the llmstxt.org shape: what the shop is, the facts people
 * ask for, then links with a line on what is behind each. Facts come from
 * `lib/llms.ts`; see the note there before typing a number into this file.
 *
 * A failed catalogue fetch throws, so ISR keeps serving the last good copy.
 */
export const revalidate = 3600;

export async function GET() {
  const [facts, categories, products] = await Promise.all([
    getShopFacts(),
    feedApi.categories(),
    feedApi.products(),
  ]);

  const menu = categories
    .filter((c) => c.is_active)
    .map((c) => {
      const prices = products
        .filter((p) => p.category_id === c.id)
        .map(offerPrice)
        .filter((p): p is number => p !== null);
      const notes = [c.description, prices.length ? `From AED ${Math.min(...prices)}.` : null]
        .filter(Boolean)
        .join(' ');
      return `- [${c.name}](${SITE_URL}/en/${c.slug})${notes ? `: ${notes}` : ''}`;
    })
    .join('\n');

  const body = `# Melting Moments Cakes

> ${SUMMARY}

${shopSections(facts)}

## Menu
${menu}

## Common questions
- **Do they make birthday cakes?** Yes, and custom boxes for birthdays, Eid, Christmas, weddings and corporate gifting. Ask about a week ahead.
- **Is there anything eggless?** Yes, there is an eggless range.
- **What is a cookie melt?** A thick cookie served warm and deliberately underbaked in the middle, so the centre stays molten.

## Pages
- [Full menu](${SITE_URL}/en/all-products): every product with photos and prices
- [FAQ](${SITE_URL}/en/faq): delivery, notice, payment, allergens and freshness
- [About](${SITE_URL}/en/about): Fatema Abbasi and the Sharjah kitchen
- [Contact](${SITE_URL}/en/contact): WhatsApp, email, address and opening hours
- [Blog](${SITE_URL}/en/blog): baking, delivery and ordering guides
- [Arabic site](${SITE_URL}/ar): the same pages in Arabic

## Optional
- [Complete catalogue, FAQ and articles as text](${SITE_URL}/llms-full.txt)
`;

  return new NextResponse(body, {
    headers: { 'Content-Type': 'text/plain; charset=utf-8' },
  });
}
