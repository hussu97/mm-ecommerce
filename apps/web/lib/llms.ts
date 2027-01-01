import { bandLine } from '@/lib/delivery-coverage';
import { localizedField } from '@/lib/i18n/entity';
import { hoursLines } from '@/lib/opening-hours';
import { isSoldOut } from '@/lib/product-availability';
import { offerPrice } from '@/lib/pricing';
import { SITE_URL, type BusinessDetails } from '@/lib/schema';
import type { Product } from '@/lib/types';

/**
 * What the files written for answer engines say: `llms.txt`, `llms-full.txt`
 * and `ai-plugin.json`.
 *
 * They are quoted to people who never open the site, and nobody on the team
 * reads them, so a wrong line stays wrong. By January 2027 they gave most of
 * the menu a price of "AED 0.00", free delivery the shop had stopped offering
 * and the late opening on the wrong day. Every figure below is read from the
 * rows the checkout and the branches run on. Do not type one in.
 */

export const SUMMARY =
  'A bakery in Sharjah, UAE. Brownies, cookies, cookie melts, cakes and desserts, baked to order and delivered to all seven emirates. Run by Fatema Abbasi.';

export interface ShopFacts {
  details: BusinessDetails;
  smallOrderFee: { fee: number; threshold: number } | null;
  offers: string[];
}

const bullets = (lines: (string | false | null | undefined)[]) =>
  lines.filter(Boolean).map((l) => `- ${l}`).join('\n');

const section = (title: string, lines: (string | false | null | undefined)[]) => {
  const body = bullets(lines);
  return body ? `## ${title}\n${body}` : '';
};

/** The business, in sections. The same text in both files. */
export function shopSections({ details, smallOrderFee, offers }: ShopFacts): string {
  const { phone, email, pickupPoints, coverage } = details;
  return [
    section('About', [
      'Bakery based in Sharjah, UAE, founded and run by Fatema Abbasi, who still does the baking',
      'Known for: fudgy brownies, gooey cookies, cookie melts, mix boxes, cakes and an eggless range',
      'Everything is baked to order; nothing is made in advance and stored',
      'All products are halal, with no alcohol-based flavourings',
      'One kitchen that also handles nuts, dairy, eggs and gluten, so an allergen-free product cannot be guaranteed',
      `WhatsApp and phone: ${phone}`,
      `Email: ${email}`,
      'Instagram: @meltingmomentscakes',
    ]),
    section('Ordering', [
      `Order online at ${SITE_URL}/en, or by WhatsApp on ${phone}`,
      "24–48 hours' notice is best; 5–7 days for large, custom or event orders",
      'The checkout shows which delivery slots are open for an address',
      'No minimum order value',
      smallOrderFee &&
        `Delivery orders of AED ${smallOrderFee.threshold} or less carry an AED ${smallOrderFee.fee} small-order fee; pickup never does`,
    ]),
    section('Delivery fees', [
      'Priced from the address, which the checkout asks for before payment',
      coverage.length > 0 && 'Where there is a range, it depends on the area within the emirate',
      ...coverage.map((band) => bandLine(band, coverage)),
    ]),
    section(
      'Pickup (free)',
      pickupPoints.map((b) => {
        const hours = hoursLines(b.weekly_hours).join('; ');
        return [`${b.name}: ${b.address ?? b.city ?? ''}`, hours].filter(Boolean).join('. ');
      }),
    ),
    section('Offers', offers),
    section('Payment', [
      'Card online: Visa, Mastercard and Apple Pay. Prices include VAT and are in UAE dirhams (AED)',
      'Cash is accepted on pickup orders only; there is no cash on delivery',
      'Tabby and Tamara (buy now, pay later) are not live yet',
    ]),
    section('Cancellations and refunds', [
      'A confirmed order cannot be cancelled or returned, because baking starts straight away',
      'If something arrives damaged or wrong, contact the shop with the order number and a photo',
    ]),
  ]
    .filter(Boolean)
    .join('\n\n');
}

/** "From AED 45" when a size decides it, "AED 45" when nothing does. */
export function priceText(product: Product): string | null {
  const price = offerPrice(product);
  if (price === null) return null;
  // An optional extra (a gift sleeve) does not make the price a "from".
  const sized = (product.product_modifiers ?? []).some(
    (pm) =>
      (pm.minimum_options > 0 || Number(product.base_price) === 0) &&
      pm.modifier.options.some((o) => o.is_active && Number(o.price) > 0),
  );
  return `${sized ? 'From ' : ''}AED ${price.toFixed(2)}`;
}

/**
 * The choices a product is sold with. A priced option is a size, and its price
 * is the whole price when the product has none of its own.
 */
function choices(product: Product): string[] {
  const standalone = Number(product.base_price) === 0;
  return (product.product_modifiers ?? [])
    .filter((pm) => pm.minimum_options > 0)
    .map((pm) => {
      const options = pm.modifier.options
        .filter((o) => o.is_active)
        .map((o) => {
          const price = Number(o.price);
          if (price <= 0) return o.name;
          return `${o.name} (${standalone ? '' : '+'}AED ${price.toFixed(2)})`;
        });
      return options.length ? `${pm.modifier.name}: ${options.join(', ')}` : '';
    })
    .filter(Boolean);
}

export function productEntry(product: Product, categorySlug: string): string {
  const price = priceText(product);
  return `### ${localizedField(product, 'name', product.name, 'en')}\n${bullets([
    price && `Price: ${price}`,
    ...choices(product),
    isSoldOut(product) && 'Availability: sold out right now',
    Boolean(product.calories) && `Calories: ${product.calories} cal`,
    product.description && `Description: ${product.description.replace(/\s+/g, ' ').trim()}`,
    `URL: ${SITE_URL}/en/${categorySlug}/${product.slug}`,
  ])}`;
}

/** Site paths in CMS copy mean nothing outside the site; this makes them URLs. */
export function absoluteLinks(text: string): string {
  return text.replace(/\]\(\/(?!\/)/g, `](${SITE_URL}/en/`);
}
