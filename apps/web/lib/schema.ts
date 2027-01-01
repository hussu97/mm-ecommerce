import { shippingService, type DeliveryBand } from '@/lib/delivery-coverage';
import { openingHoursLd } from '@/lib/opening-hours';
import type { PickupBranch } from '@/lib/types';

export const SITE_URL = process.env.NEXT_PUBLIC_SITE_URL ?? 'https://meltingmomentscakes.com';

/**
 * One id for the business, shared by every page that describes it.
 *
 * The home page, the contact page and the about page each used to declare their
 * own unnamed business node. A crawler has no way to tell those three apart
 * from three different bakeries, so the opening hours on one page and the phone
 * number on another never joined up. Pointing all of them at this id makes them
 * statements about a single entity.
 */
export const BUSINESS_ID = `${SITE_URL}/#bakery`;
export const FOUNDER_ID = `${SITE_URL}/#fatema`;

/**
 * The share card, for pages that have no better picture of their own.
 *
 * `app/opengraph-image.tsx` renders this at 1200×630. The file convention
 * alone is not enough: any page whose `generateMetadata` returns an
 * `openGraph` object *replaces* the inherited one, images included, so a page
 * that sets a title and description and nothing else ends up sharing with no
 * image at all. Pages that have a real photograph — a product, a category, a
 * blog cover — should keep using it and ignore this.
 */
export const OG_IMAGE = {
  url: '/opengraph-image',
  width: 1200,
  height: 630,
  alt: 'Melting Moments Cakes — brownies, cookies and desserts delivered across the UAE',
};

/**
 * The registered business behind the brand, as it appears on the trade licence
 * and every tax invoice (`legal_entities.legal_name` / `tax_number`). Shown in
 * the footer and published as `legalName`/`vatID`, so anyone verifying the
 * domain (Meta, Apple, a payment gateway) finds the entity on the site itself.
 */
export const LEGAL_ENTITY = {
  name: 'Fatema Cake Sweets',
  trn: '104711479600003',
} as const;

const LOGO = `${SITE_URL}/images/logos/color_logo.jpeg`;

export const BRAND = {
  '@type': 'Organization' as const,
  '@id': BUSINESS_ID,
  name: 'Melting Moments Cakes',
  legalName: LEGAL_ENTITY.name,
  vatID: LEGAL_ENTITY.trn,
  url: SITE_URL,
  logo: LOGO,
};

// For Product.brand — Google Merchant listings requires @type: Brand (not Organization)
export const PRODUCT_BRAND = {
  '@type': 'Brand' as const,
  name: 'Melting Moments Cakes',
};

/**
 * Where the delivery actually goes.
 *
 * This was the single string 'AE'. Every city below is a place someone types
 * into a search box next to the word "delivery", and none of them appeared
 * anywhere in the markup. Emirates and cities are both listed because people
 * search for the emirate ("dessert delivery Sharjah") and for the town inside
 * it ("Al Ain") interchangeably.
 */
export const SERVICE_AREA = [
  'Dubai',
  'Sharjah',
  'Ajman',
  'Abu Dhabi',
  'Al Ain',
  'Ras Al Khaimah',
  'Fujairah',
  'Umm Al Quwain',
  'United Arab Emirates',
].map(name => ({ '@type': 'AdministrativeArea' as const, name }));

/** What the bakery sells, in the words people search for. */
export const KNOWS_ABOUT = [
  'Brownie delivery',
  'Cookie delivery',
  'Cookie melts',
  'Dessert delivery',
  'Birthday cakes',
  'Eggless baking',
  'Dessert gift boxes',
  'Corporate gifting',
  'Eid and Ramadan sweets',
  'Christmas gift boxes',
  'Halal baking',
];

export const FOUNDER = {
  '@type': 'Person' as const,
  '@id': FOUNDER_ID,
  name: 'Fatema Abbasi',
  jobTitle: 'Founder & Baker',
  sameAs: ['https://www.instagram.com/meltingmomentscakes'],
};

/** What the bakery node needs that the business can change: see `lib/business.ts`. */
export interface BusinessDetails {
  phone: string;
  whatsapp: string;
  email: string;
  /** The Sharjah kitchen first; any other counter after it. */
  pickupPoints: PickupBranch[];
  coverage: DeliveryBand[];
}

/** E.164, from a number typed for people to read. */
export const e164 = (phone: string) => `+${phone.replace(/\D/g, '')}`;

function place(branch: PickupBranch) {
  return {
    address: {
      '@type': 'PostalAddress' as const,
      ...(branch.address ? { streetAddress: branch.address } : {}),
      addressLocality: branch.city ?? 'Sharjah',
      addressRegion: branch.city ?? 'Sharjah',
      addressCountry: 'AE',
    },
    ...(branch.latitude != null && branch.longitude != null
      ? {
          geo: {
            '@type': 'GeoCoordinates' as const,
            latitude: branch.latitude,
            longitude: branch.longitude,
          },
        }
      : {}),
    ...(branch.maps_url ? { hasMap: branch.maps_url } : {}),
    openingHoursSpecification: openingHoursLd(branch.weekly_hours),
  };
}

/**
 * The bakery, for every page that describes it.
 *
 * Address, pin, hours, phone and delivery policy are the live rows. Each of them
 * used to be typed here, and by the time anybody compared, the pin was 260
 * metres off, the address had no street, the phone was not the one on the
 * contact page and the late opening was on the wrong day.
 */
export function bakeryNode(details: BusinessDetails, locale: string = 'en') {
  const [kitchen, ...others] = details.pickupPoints;
  const telephone = e164(details.phone);
  const shipping = shippingService(details.coverage);
  return {
    '@type': 'Bakery' as const,
    '@id': BUSINESS_ID,
    name: 'Melting Moments Cakes',
    alternateName: ['Melting Moments', 'ملتنج مومنتس'],
    legalName: LEGAL_ENTITY.name,
    vatID: LEGAL_ENTITY.trn,
    url: SITE_URL,
    telephone,
    email: details.email,
    image: [
      `${SITE_URL}/images/banners/hero-brownies.jpg`,
      `${SITE_URL}/images/banners/hero-cookie-melt.jpg`,
      `${SITE_URL}/images/banners/hero-mix-box.jpg`,
    ],
    logo: LOGO,
    ...(kitchen
      ? place(kitchen)
      : {
          address: {
            '@type': 'PostalAddress' as const,
            addressLocality: 'Sharjah',
            addressRegion: 'Sharjah',
            addressCountry: 'AE',
          },
        }),
    // The other counters a customer can collect from.
    ...(others.length
      ? { hasPOS: others.map((b) => ({ '@type': 'Place' as const, name: b.name, ...place(b) })) }
      : {}),
    currenciesAccepted: 'AED',
    priceRange: '$$',
    servesCuisine: ['Brownies', 'Cookies', 'Cakes', 'Desserts'],
    hasMenu: `${SITE_URL}/${locale}/all-products`,
    paymentAccepted: 'Credit Card, Debit Card, Apple Pay, Cash on pickup',
    areaServed: SERVICE_AREA,
    knowsAbout: KNOWS_ABOUT,
    founder: FOUNDER,
    contactPoint: {
      '@type': 'ContactPoint' as const,
      contactType: 'customer service',
      telephone,
      email: details.email,
      url: details.whatsapp,
      areaServed: 'AE',
      availableLanguage: ['English', 'Arabic'],
    },
    hasMerchantReturnPolicy: RETURN_POLICY,
    ...(shipping ? { hasShippingService: shipping } : {}),
    sameAs: ['https://www.instagram.com/meltingmomentscakes'],
  };
}

export const RETURN_POLICY = {
  '@type': 'MerchantReturnPolicy' as const,
  applicableCountry: 'AE',
  returnPolicyCategory: 'https://schema.org/MerchantReturnNotPermitted',
};
