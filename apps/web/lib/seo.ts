import type { Metadata } from 'next';

import { OG_IMAGE, SITE_URL } from '@/lib/schema';

/**
 * The tags every indexable page needs, built in one place.
 *
 * Each page used to write its own, and they had drifted in the way copies do.
 * Next *replaces* an inherited `openGraph` object rather than merging it, so a
 * page that set a title and an image silently lost `og:type`, `og:site_name`
 * and `og:locale`; half the site had no locale, one Arabic page claimed
 * `en_AE`, and no page had `og:url`.
 */

export const LOCALES = ['en', 'ar'] as const;
export type Lang = (typeof LOCALES)[number];

export const asLang = (locale: string): Lang => (locale === 'ar' ? 'ar' : 'en');

/** The name as it is written in each language. */
export const BRAND_NAME: Record<Lang, string> = {
  en: 'Melting Moments Cakes',
  ar: 'ملتنج مومنتس',
};

const OG_LOCALE: Record<Lang, string> = { en: 'en_AE', ar: 'ar_AE' };

/** Roughly where Google cuts a title on a desktop result. */
const TITLE_MAX = 65;

/**
 * The page's own title, then the brand where there is room for it. A long blog
 * title plus the brand was 86 characters, so the end of the headline was what
 * got cut, to make room for a name Google already prints above the link.
 */
export function pageTitle(title: string, lang: Lang): string {
  const full = `${title} | ${BRAND_NAME[lang]}`;
  return full.length <= TITLE_MAX ? full : title;
}

type OgImage = { url: string; alt?: string; width?: number; height?: number };

export function pageMetadata({
  locale,
  path,
  title,
  description,
  image,
  page = 1,
  bare = false,
  article,
}: {
  locale: string;
  /** Everything after the locale: `''` for the home page, `/faq`, `/blog/x`. */
  path: string;
  title: string;
  description?: string;
  /** A real photograph of what the page is about; the share card otherwise. */
  image?: OgImage | null;
  /** Past the first, a listing page is its own canonical: its products are on
   *  no other URL, and pointing it at page one tells a crawler to drop them. */
  page?: number;
  /** The title already names the brand. */
  bare?: boolean;
  article?: { publishedTime: string; modifiedTime: string };
}): Metadata {
  const lang = asLang(locale);
  const query = page > 1 ? `?page=${page}` : '';
  const url = (l: Lang) => `${SITE_URL}/${l}${path}${query}`;
  const fullTitle = bare ? title : pageTitle(title, lang);
  const shared = {
    title: fullTitle,
    description,
    url: url(lang),
    siteName: BRAND_NAME[lang],
    locale: OG_LOCALE[lang],
    alternateLocale: LOCALES.filter((l) => l !== lang).map((l) => OG_LOCALE[l]),
    images: [image ?? OG_IMAGE],
  };
  return {
    title: { absolute: fullTitle },
    description,
    alternates: {
      canonical: url(lang),
      languages: { en: url('en'), ar: url('ar'), 'x-default': url('en') },
    },
    openGraph: article
      ? { ...shared, type: 'article', ...article }
      : { ...shared, type: 'website' },
  };
}

/** Breadcrumbs, as the trail above the page shows them. */
export function breadcrumbLd(items: { name: string; path?: string }[], locale: string) {
  return {
    '@type': 'BreadcrumbList' as const,
    itemListElement: items.map(({ name, path }, i) => ({
      '@type': 'ListItem' as const,
      position: i + 1,
      name,
      ...(path === undefined ? {} : { item: `${SITE_URL}/${asLang(locale)}${path}` }),
    })),
  };
}
