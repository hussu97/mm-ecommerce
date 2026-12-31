import type { Metadata } from 'next';
import Link from 'next/link';

import { Breadcrumb } from '@/components/ui';
import { Button } from '@/components/ui/Button';
import { Icon } from '@/components/ui/Icon';
import { loyaltyApi } from '@/lib/api-server';
import { createT, getTranslations } from '@/lib/i18n/server';
import { loyaltyHeadline, loyaltySentence, programParams } from '@/lib/loyalty';
import { loyaltyOffer } from '@/lib/loyalty-schema';
import { composeMetaDescription, splitSentences } from '@/lib/meta-description';
import { OG_IMAGE } from '@/lib/schema';

const SITE_URL = process.env.NEXT_PUBLIC_SITE_URL ?? 'https://meltingmomentscakes.com';

const STEPS = [
  { key: 'step1', icon: 'shopping_bag' },
  { key: 'step2', icon: 'check_circle' },
  { key: 'step3', icon: 'card_giftcard' },
];

/** In the order a customer meets them: who, what counts, what it gives, limits. */
const TERMS = [
  'who', 'since', 'reward', 'items', 'combine', 'expiry', 'cancel', 'change',
];

type Params = { params: Promise<{ locale: string }> };

export async function generateMetadata({ params }: Params): Promise<Metadata> {
  const { locale } = await params;
  const lang = locale === 'ar' ? 'ar' : 'en';
  const [program, translations] = await Promise.all([
    loyaltyApi.programOrThrow(),
    getTranslations(locale),
  ]);
  const title = createT(translations)('loyalty.title');
  // Paused: the page still answers, because it is linked from every footer, but
  // there is nothing here worth sending a searcher to.
  if (!program) return { title, robots: { index: false, follow: true } };

  const [lead, ...rest] = splitSentences(loyaltySentence(program, lang));
  const fullTitle = `${title}: ${loyaltyHeadline(program, lang)}`;
  const description = composeMetaDescription(lead, rest);
  return {
    title: fullTitle,
    description,
    alternates: {
      canonical: `${SITE_URL}/${locale}/loyalty`,
      languages: {
        en: `${SITE_URL}/en/loyalty`,
        ar: `${SITE_URL}/ar/loyalty`,
        'x-default': `${SITE_URL}/en/loyalty`,
      },
    },
    openGraph: { title: fullTitle, description, images: [OG_IMAGE] },
  };
}

/**
 * How the loyalty programme works, and its terms.
 *
 * Every figure is the settings row's, so the terms a customer reads are the
 * terms the checkout applies. The wording lives in the `loyalty.*` UI strings.
 */
export default async function LoyaltyPage({ params }: Params) {
  const { locale } = await params;
  const [program, translations] = await Promise.all([
    loyaltyApi.programOrThrow(),
    getTranslations(locale),
  ]);
  const t = createT(translations);
  const title = t('loyalty.title');
  const crumbs = [
    { label: t('breadcrumb.home'), href: `/${locale}` },
    { label: title },
  ];

  if (!program) {
    return (
      <div className="max-w-3xl mx-auto px-4 py-16">
        <Breadcrumb items={crumbs} />
        <h1 className="font-display text-3xl sm:text-4xl text-primary mb-6">{title}</h1>
        <p className="font-body text-sm text-gray-600">{t('loyalty.page_paused')}</p>
      </div>
    );
  }

  const figures = programParams(program, locale);
  const jsonLd = {
    '@context': 'https://schema.org',
    '@graph': [
      loyaltyOffer(program, locale === 'ar' ? 'ar' : 'en'),
      {
        '@type': 'BreadcrumbList',
        itemListElement: [
          { '@type': 'ListItem', position: 1, name: crumbs[0].label, item: `${SITE_URL}/${locale}` },
          { '@type': 'ListItem', position: 2, name: title, item: `${SITE_URL}/${locale}/loyalty` },
        ],
      },
    ],
  };

  return (
    <div className="max-w-3xl mx-auto px-4 py-16">
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd) }}
      />
      <Breadcrumb items={crumbs} />

      <header className="text-center py-8 sm:py-10">
        <p className="font-body text-xs uppercase tracking-widest text-secondary mb-3">{title}</p>
        <h1 className="font-display text-3xl sm:text-4xl text-primary mb-4">
          {t('loyalty.headline', figures)}
        </h1>
        <p className="font-body text-sm text-gray-500 leading-relaxed max-w-md mx-auto mb-7">
          {t('loyalty.page_intro', figures)}
        </p>
        <Link href={`/${locale}/all-products`}>
          <Button variant="primary" size="lg">{t('loyalty.page_cta')}</Button>
        </Link>
      </header>

      <ol className="grid grid-cols-1 sm:grid-cols-3 gap-8 sm:gap-6 border-y border-secondary/30 py-10">
        {STEPS.map(({ key, icon }) => (
          <li key={key} className="text-center px-2">
            <Icon name={icon} className="text-2xl text-secondary" />
            <h2 className="font-body text-sm font-medium text-gray-900 mt-3 mb-1.5">
              {t(`loyalty.${key}_title`, figures)}
            </h2>
            <p className="font-body text-sm text-gray-500 leading-relaxed">
              {t(`loyalty.${key}_body`, figures)}
            </p>
          </li>
        ))}
      </ol>

      <section id="terms" className="pt-10">
        <h2 className="font-display text-xl text-primary mb-5">{t('loyalty.terms_title')}</h2>
        <ul className="space-y-3 list-disc ps-5 marker:text-secondary">
          {TERMS.map((term) => (
            <li key={term} className="font-body text-sm text-gray-600 leading-relaxed ps-1">
              {t(`loyalty.term_${term}`, figures)}
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
