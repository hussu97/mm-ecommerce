import { Fragment } from 'react';
import type { Metadata } from 'next';
import { cmsApi, loyaltyApi, RSC_API_BASE } from '@/lib/api-server';
// The same request-scoped fetch the locale layout uses for the nav bar, so one
// homepage render asks the API for the category list once rather than twice.
import { getCategories } from '@/lib/catalogue';
import { CACHE_TAGS, CONTENT_TTL } from '@/lib/cache-policy';
import { browsingZone } from '@/lib/location/branch-server';
import type { AdvertisedPromo, Product, Category } from '@/lib/types';
import { DeliveryPromiseBanner } from '@/components/home/DeliveryPromiseBanner';
import { HeroCarousel, type HeroContent } from '@/components/home/HeroCarousel';
import { UspMarquee, type UspContent } from '@/components/home/UspMarquee';
import { FeaturedProducts, type FeaturedContent } from '@/components/home/FeaturedProducts';
import { CategoryTiles, type CategoriesContent } from '@/components/home/CategoryTiles';
import { PromoBanners, type PromosContent } from '@/components/home/PromoBanners';
import { MeetTheBaker, type BakerContent } from '@/components/home/MeetTheBaker';
import { CaterSection, type CaterContent } from '@/components/home/CaterSection';
import { PromoBanner } from '@/components/layout/PromoBanner';
import { orderedSections, type HomeLayout, type SectionKey } from '@/lib/home-sections';
import { getBusinessDetails } from '@/lib/business';
import { bakeryNode, BUSINESS_ID, SITE_URL, type BusinessDetails } from '@/lib/schema';
import { asLang, pageMetadata } from '@/lib/seo';
import { localizedField } from '@/lib/i18n/entity';
import { fetchJson, fetchJsonOrNull } from '@/lib/fetch-json';
import { productPathOf } from '@/lib/category-links';
import {
  getFeaturedPromo,
  isAdvertisable,
  offerClosing,
  offerHeadline,
  offerSentence,
} from '@/lib/offer';
import { loyaltyHeadline, type LoyaltyProgram } from '@/lib/loyalty';
import { loyaltyOffer } from '@/lib/loyalty-schema';
import { offerEndDate } from '@/lib/offer-ends';
import { composeMetaDescription, splitSentences } from '@/lib/meta-description';
import { offerPrice } from '@/lib/pricing';


interface HomeContent {
  hero?: HeroContent;
  usps?: UspContent;
  featured?: FeaturedContent;
  categories?: CategoriesContent;
  promos?: PromosContent;
  baker?: BakerContent;
  cater?: CaterContent;
  layout?: HomeLayout;
  seo?: { title?: string; description?: string };
}

/**
 * The coupon as a schema.org `Offer`, or null when there is nothing to state.
 *
 * Every figure comes off the row, so retiring the campaign in the admin removes
 * this node on the next revalidation rather than leaving a dead code published
 * to every crawler that has ever read the page. `validThrough` is omitted
 * rather than guessed when the campaign is open-ended — an invented end date is
 * a worse claim than no end date.
 *
 * `discountCode` and `discount` are schema.org *pending* terms, and there is no
 * Google rich result for a site-wide coupon. This is not chasing one: consumers
 * that do not understand a term ignore it, the `makesOffer` edge on the bakery
 * is standard vocabulary, and the value is that an answer engine reading this
 * graph can state the offer correctly instead of inventing one.
 */
export function buildOffer(promo: AdvertisedPromo | null, locale: 'en' | 'ar' = 'en') {
  if (!isAdvertisable(promo)) return null;
  const percent = Number(promo.discount_value);
  return {
    '@type': 'Offer',
    '@id': `${SITE_URL}/#new-customer-offer`,
    // Stated in the language of the page carrying it. The `@id` is shared
    // across both, which is correct — it is one campaign — but the prose is
    // what a reader quotes, and quoting English at an Arabic page is how the
    // Arabic snippet ends up half in the wrong language.
    name: offerHeadline(promo, locale)!,
    // The same sentence `llms.txt` publishes, so the graph and the file an
    // answer engine reads cannot describe the campaign differently.
    description: offerSentence(promo, locale)!,
    url: `${SITE_URL}/${locale}/all-products`,
    discountCode: promo.code,
    discount: percent,
    priceCurrency: 'AED',
    seller: { '@id': BUSINESS_ID },
    ...(promo.valid_until ? { validThrough: promo.valid_until } : {}),
  };
}

export function buildJsonLd(
  categories: Category[],
  featuredProducts: Product[],
  promo: AdvertisedPromo | null,
  locale: 'en' | 'ar',
  loyalty: LoyaltyProgram | null,
  business: BusinessDetails,
) {
  const offers = [
    buildOffer(promo, locale),
    loyalty ? loyaltyOffer(loyalty, locale) : null,
  ].filter((o) => o !== null);
  const offerIds = offers.map((o) => ({ '@id': o['@id'] }));
  // Group featured products by category for the Menu schema
  const categoryMap = new Map<string, { name: string; slug: string; products: Product[] }>();
  for (const cat of categories.filter(c => c.is_active)) {
    categoryMap.set(cat.id, {
      name: localizedField(cat, 'name', cat.name, locale),
      slug: cat.slug,
      products: [],
    });
  }
  for (const p of featuredProducts) {
    if (p.category_id && categoryMap.has(p.category_id)) {
      categoryMap.get(p.category_id)!.products.push(p);
    }
  }

  return {
    '@context': 'https://schema.org',
    '@graph': [
      {
        '@type': 'WebSite',
        '@id': `${SITE_URL}/#website`,
        name: 'Melting Moments Cakes',
        url: SITE_URL,
        publisher: { '@id': BUSINESS_ID },
        inLanguage: ['en-AE', 'ar-AE'],
        potentialAction: {
          '@type': 'SearchAction',
          target: {
            '@type': 'EntryPoint',
            urlTemplate: `${SITE_URL}/${locale}/search?q={search_term_string}`,
          },
          'query-input': 'required name=search_term_string',
        },
      },
      {
        ...bakeryNode(business, locale),
        description:
          locale === 'ar'
            ? 'مخبز في الشارقة يوصّل البراوني والكوكيز والكوكي ملت والكيك والحلويات إلى الإمارات السبع. كل شيء يُخبز عند الطلب.'
            : 'Bakery in Sharjah delivering brownies, cookies, cookie melts, cakes and desserts across all seven emirates. Everything is baked to order.',
        // The offers hang off the bakery that makes them, so a reader that
        // resolves this entity gets the campaign with it rather than having to
        // notice a loose node in the graph.
        ...(offerIds.length ? { makesOffer: offerIds.length === 1 ? offerIds[0] : offerIds } : {}),
        potentialAction: {
          '@type': 'OrderAction',
          target: {
            '@type': 'EntryPoint',
            urlTemplate: `${SITE_URL}/${locale}/all-products`,
            actionPlatform: [
              'https://schema.org/DesktopWebPlatform',
              'https://schema.org/MobileWebPlatform',
            ],
          },
          deliveryMethod: ['https://schema.org/OnSitePickup', 'https://schema.org/ParcelService'],
        },
      },
      {
        '@type': 'Menu',
        name: 'Melting Moments Cakes Menu',
        hasMenuSection: [...categoryMap.values()]
          .filter(c => c.products.length > 0)
          .map(c => ({
            '@type': 'MenuSection',
            name: c.name,
            hasMenuItem: c.products.map(p => {
              // `computeFromPrice` (via `offerPrice`) is the one place this
              // number is computed — `base_price` alone is 0 for every
              // modifier-priced product, which is most of the catalogue, and
              // published "From 0.00 AED" to every crawler reading this menu.
              const price = offerPrice(p);
              return {
                '@type': 'MenuItem',
                name: localizedField(p, 'name', p.name, locale),
                description:
                  localizedField(p, 'description', p.description ?? '', locale) || undefined,
                // Omitted rather than stated as free when there is genuinely
                // nothing to price — see `offerPrice`.
                ...(price !== null
                  ? {
                      offers: {
                        '@type': 'Offer',
                        price: price.toFixed(2),
                        priceCurrency: 'AED',
                      },
                    }
                  : {}),
                url: `${SITE_URL}/${locale}/${c.slug}/${p.slug}`,
              };
            }),
          })),
      },
      // Last, and only when a campaign is actually running. The whole node
      // disappears with the campaign — there is no version of it that outlives
      // the coupon or the programme it describes.
      ...offers,
    ],
  };
}

/** Also the page's `<h1>`: see the note where it is rendered. */
const DEFAULT_TITLE = {
  en: 'Melting Moments Cakes — Brownie & Dessert Delivery Across the UAE',
  ar: 'ملتنج مومنتس — توصيل براوني وحلويات في كل الإمارات',
};

async function getHomeContent(locale: string): Promise<HomeContent> {
  try {
    const page = await cmsApi.getPage('home', locale);
    return page.content as HomeContent;
  } catch {
    return {};
  }
}

/**
 * The bestsellers rail. Throws on a broken API rather than quietly rendering an
 * empty rail — which, cached for a minute, is a homepage that has stopped
 * selling anything. See `lib/fetch-json.ts`.
 */
async function getFeaturedProducts(zoneId: string | null): Promise<Product[]> {
  const items = await fetchJson<Product[]>(
    `${RSC_API_BASE}/products/featured${zoneId ? `?polygon_id=${encodeURIComponent(zoneId)}` : ''}`,
    {
      next: { revalidate: CONTENT_TTL, tags: [CACHE_TAGS.catalogue] },
      signal: AbortSignal.timeout(8000),
    },
  );
  return items ?? [];
}

/**
 * Which of the hero's product deep-links point at a product that is still live.
 *
 * A category slide already disappears with its category; a product slide had no
 * such check, so a launch banner could outlive the product it sells. Each
 * product link in the hero is resolved against the storefront product endpoint
 * — which 404s anything inactive or off the web channel. A product that is
 * sold out everywhere still resolves (a sold-out PDP is a live page, not a
 * 404), so `is_available: false` drops it too: a launch banner must not keep
 * advertising something nobody can order. What is left comes back as the
 * normalised `/category/product` paths `HeroCarousel` filters on. Resolved
 * estate-wide (no branch), matching how the PDP is prerendered, so a slide and
 * its destination page agree.
 */
async function getLiveHeroProductPaths(hero: HeroContent): Promise<Set<string>> {
  const paths = new Set<string>();
  for (const slide of hero.slides ?? []) {
    for (const href of [slide.cta_href, slide.secondary_href]) {
      const path = productPathOf(href);
      if (path) paths.add(path);
    }
  }

  const live = new Set<string>();
  await Promise.all(
    [...paths].map(async path => {
      const slug = path.split('/')[2];
      const product = await fetchJsonOrNull<Product>(
        `${RSC_API_BASE}/products/${encodeURIComponent(slug)}`,
        {
          next: { revalidate: CONTENT_TTL, tags: [CACHE_TAGS.catalogue] },
          signal: AbortSignal.timeout(8000),
        },
      );
      // Sold out everywhere is not live: the PDP still renders (sold-out state),
      // but a hero slide selling it is a dead end for the shopper.
      if (product && product.is_available !== false) live.add(path);
    }),
  );
  return live;
}

export async function generateMetadata({
  params,
}: {
  params: Promise<{ locale: string }>;
}): Promise<Metadata> {
  const { locale } = await params;
  const [c, promo, loyalty] = await Promise.all([
    getHomeContent(locale),
    getFeaturedPromo(),
    loyaltyApi.program(),
  ]);
  const title = c.seo?.title ?? DEFAULT_TITLE[asLang(locale)];
  const base =
    c.seo?.description ??
    'Bakery in Sharjah delivering fudgy brownies, gooey cookies, cookie melts, cakes and desserts to Dubai, Sharjah, Ajman and the rest of the UAE. Baked to order.';

  // The live offer, appended to whatever the description already says.
  //
  // This is the line a search result shows and the line an answer engine is
  // most likely to quote back, so an offer absent from it is an offer that does
  // not exist as far as either is concerned. Appended rather than replacing,
  // because what the bakery sells is still the thing being described — and it
  // reverts on its own the moment the campaign ends, with no copy to go and
  // unwrite.
  //
  // **Held to 160 characters.** It used to allow 320, which published 274 on
  // /en — Bing and Google both cut near 160, so the offer, appended last, was
  // exactly the part no snippet showed. It now goes straight after the CMS
  // description's first sentence, and the sentences after that are kept only
  // while there is room.
  //
  // **In the language of the page.** This shipped English-only and appended a
  // clause about "New customers" to an otherwise Arabic description, which is
  // precisely the string Google prints as the Arabic snippet. The CMS
  // description is per-locale; the offer has to be too.
  const lang = locale === 'ar' ? 'ar' : 'en';
  //
  // **With its end date, when it has one** — the same closing sentence
  // `offerSentence` uses, so the snippet and the JSON-LD cannot disagree on the
  // deadline. Open-ended campaigns say nothing here rather than "limited time",
  // which is not worth its share of 160 characters.
  // Offered to the composer as a preference, with the dateless line as its
  // fallback: a slot that does not fit is dropped whole, and losing the offer
  // from the snippet to make room for its deadline would be the wrong trade.
  const headline = offerHeadline(promo, lang);
  const offerLine = headline
    ? lang === 'ar'
      ? `للعملاء الجدد: ${headline} بكود ${promo!.code}.`
      : `New customers: ${headline} with code ${promo!.code}.`
    : null;
  const offerSlot =
    offerLine && offerEndDate(promo!.valid_until, lang)
      ? [`${offerLine} ${offerClosing(promo!, lang)}`, offerLine]
      : offerLine;
  const [lead = base, ...rest] = splitSentences(base);
  // After the coupon, which is for the reader who has never bought here, and
  // ahead of the rest of the description.
  const loyaltySlot = loyalty ? loyaltyHeadline(loyalty, lang) : null;
  const description = composeMetaDescription(lead, [offerSlot, loyaltySlot, ...rest]);

  return pageMetadata({ locale, path: '', title, description, bare: true });
}

export default async function HomePage({
  params,
}: {
  params: Promise<{ locale: string }>;
}) {
  const { locale } = await params;

  // The rail answers for this shopper's delivery zone, so a bestseller no
  // branch serving them can bake is not the first thing on the page. A visitor
  // with no location — every crawler, and every first visit — keeps the cached,
  // estate-wide homepage.
  const zoneId = await browsingZone();

  // Product deep-links in the hero are gated on the product still being live,
  // the way category slides are gated on their category. They need only the
  // CMS content, so they are chained off it rather than waiting for the whole
  // batch below — otherwise the slowest of four fetches came before they could
  // even start, one extra round trip on every homepage render.
  const content = getHomeContent(locale);
  const [c, featuredProducts, categories, promo, loyalty, business, liveHeroProductPaths] = await Promise.all([
    content,
    getFeaturedProducts(zoneId),
    getCategories(),
    getFeaturedPromo(),
    loyaltyApi.program(),
    getBusinessDetails(),
    content.then(home => getLiveHeroProductPaths(home.hero ?? {})),
  ]);

  const jsonLd = buildJsonLd(
    categories, featuredProducts, promo, asLang(locale), loyalty, business,
  );
  const activeCategories = categories.filter(cat => cat.is_active);

  const sections: Record<SectionKey, React.ReactNode> = {
    hero: (
      <HeroCarousel
        c={c.hero ?? {}}
        locale={locale}
        categories={activeCategories}
        liveProductPaths={liveHeroProductPaths}
      />
    ),
    usps: <UspMarquee c={c.usps ?? {}} />,
    featured: (
      <FeaturedProducts products={featuredProducts} c={c.featured ?? {}} locale={locale} />
    ),
    categories: (
      <CategoryTiles c={c.categories ?? {}} categories={activeCategories} locale={locale} />
    ),
    promos: <PromoBanners c={c.promos ?? {}} locale={locale} categories={activeCategories} />,
    baker: <MeetTheBaker c={c.baker ?? {}} locale={locale} />,
    cater: <CaterSection c={c.cater ?? {}} locale={locale} />,
  };

  return (
    <>
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd) }}
      />
      {/* The page's heading, for a crawler and a screen reader. The `<h1>` used
          to be whichever hero slide was showing ("Cookie melts, still gooey"),
          so the home page's own heading never said what the shop is or where it
          delivers, and it changed every six seconds. */}
      <h1 className="sr-only">{c.seo?.title ?? DEFAULT_TITLE[asLang(locale)]}</h1>
      {/* Above the hero, because what is on offer is the one thing on this page
          a shopper needs to know before they start looking. */}
      <PromoBanner promo={promo} loyalty={loyalty} />
      {/* Scroll reveals start at opacity 0 and are un-hidden by an observer.
          With scripting off there is no observer, so opt out of the whole
          effect rather than serve an invisible page. */}
      <noscript>
        <style>{'.mm-reveal{opacity:1!important;animation:none!important}'}</style>
      </noscript>

      {/* Above the hero, and outside the CMS section order on purpose: it is
          the answer to "do you deliver to me", which is the first question the
          page is asked and the one nobody should have to scroll for. */}
      <DeliveryPromiseBanner />

      {orderedSections(c.layout).map(key => (
        <Fragment key={key}>{sections[key]}</Fragment>
      ))}
    </>
  );
}
