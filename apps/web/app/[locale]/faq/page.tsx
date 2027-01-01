import type { Metadata } from 'next';
import Link from 'next/link';
import { cmsApi, deliveryApi, loyaltyApi } from '@/lib/api-server';
import { getContact } from '@/lib/business';
import { deliveryFaq } from '@/lib/delivery-coverage';
import { createT, getTranslations } from '@/lib/i18n/server';
import { ContactLink } from '@/components/analytics/ContactLink';
import { FaqAccordion } from './FaqAccordion';
import { Breadcrumb } from '@/components/ui';
import { asLang, breadcrumbLd, pageMetadata } from '@/lib/seo';
import { Icon } from '@/components/ui/Icon';
import { stripInlineLinks } from '@/lib/inline-links';
import { loyaltyFaq } from '@/lib/loyalty';

interface FaqItem {
  question: string;
  answer: string;
}

interface FaqContent {
  header?: { title?: string; subtitle?: string };
  items?: FaqItem[];
  cta?: { title?: string; subtitle?: string; whatsapp_text?: string; contact_text?: string };
  seo?: { title?: string; description?: string };
}


export async function generateMetadata({
  params,
}: {
  params: Promise<{ locale: string }>;
}): Promise<Metadata> {
  const { locale } = await params;
  // A CMS that cannot answer costs the page its description, never its
  // canonical and language tags.
  const seo = await cmsApi
    .getPage('faq', locale)
    .then((page) => (page.content as FaqContent).seo)
    .catch(() => undefined);
  return pageMetadata({
    locale,
    path: '/faq',
    title: seo?.title ?? 'FAQ',
    description: seo?.description,
  });
}

export default async function FaqPage({
  params,
}: {
  params: Promise<{ locale: string }>;
}) {
  const { locale } = await params;
  let c: FaqContent = {};
  try {
    const page = await cmsApi.getPage('faq', locale);
    c = page.content as FaqContent;
  } catch {
    // fallback to empty
  }

  // Answered from the live fees and terms rather than in the CMS, where a
  // redrawn map or a changed reward would leave the old figure behind.
  const [loyalty, coverage, contact, translations] = await Promise.all([
    loyaltyApi.program(),
    deliveryApi.coverage(),
    getContact(),
    getTranslations(locale),
  ]);
  const t = createT(translations);
  const lang = asLang(locale);
  const items = [
    ...(c.items ?? []),
    deliveryFaq(coverage, lang),
    loyalty && loyaltyFaq(loyalty, lang),
  ].filter((item): item is FaqItem => Boolean(item));

  const jsonLd = {
    '@context': 'https://schema.org',
    '@graph': [
      {
        '@type': 'FAQPage',
        speakable: {
          '@type': 'SpeakableSpecification',
          cssSelector: ['h1'],
        },
        mainEntity: items.map(({ question, answer }) => ({
          '@type': 'Question',
          name: question,
          acceptedAnswer: { '@type': 'Answer', text: stripInlineLinks(answer) },
        })),
      },
      breadcrumbLd(
        [{ name: t('breadcrumb.home'), path: '' }, { name: t('nav.faq'), path: '/faq' }],
        locale,
      ),
    ],
  };

  const faqs = items.map(item => ({ q: item.question, a: item.answer }));

  return (
    <>
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd) }}
      />

      {/* Header */}
      <div className="bg-[#f9f5f0] border-b border-secondary/30">
        <div className="max-w-3xl mx-auto px-4 py-14 text-center">
          <p className="text-xs font-body uppercase tracking-widest text-secondary mb-3">{t('faq.help_centre')}</p>
          <h1 className="font-display text-4xl sm:text-5xl text-primary mb-4">
            {c.header?.title ?? ''}
          </h1>
          <p className="font-body text-sm text-gray-500 max-w-md mx-auto">
            {c.header?.subtitle ?? ''}
          </p>
        </div>
      </div>

      {/* FAQ List */}
      <div className="max-w-3xl mx-auto px-4 py-14">
        <Breadcrumb items={[{ label: t('breadcrumb.home'), href: `/${locale}` }, { label: t('nav.faq') }]} />
        {faqs.length > 0 && <FaqAccordion faqs={faqs} locale={locale} />}

        {/* CTA */}
        <div className="mt-12 text-center border border-secondary/40 py-10 px-6 bg-[#f9f5f0]">
          <p className="text-xs font-body uppercase tracking-widest text-secondary mb-3">{t('faq.still_have_questions')}</p>
          <h2 className="font-display text-2xl text-primary mb-3">{c.cta?.title ?? ''}</h2>
          <p className="font-body text-sm text-gray-500 mb-6 max-w-sm mx-auto">
            {c.cta?.subtitle ?? ''}
          </p>
          <div className="flex flex-col sm:flex-row gap-3 justify-center">
            <ContactLink
              href={contact.whatsapp}
              channel="whatsapp"
              surface="faq"
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center justify-center gap-2 px-6 py-3 bg-primary text-white text-xs font-body uppercase tracking-widest hover:opacity-90 transition-opacity"
            >
              <Icon name="chat" className="text-[16px]" />
              {c.cta?.whatsapp_text ?? 'WhatsApp Us'}
            </ContactLink>
            <Link
              href={`/${locale}/contact`}
              className="inline-flex items-center justify-center gap-2 px-6 py-3 border border-primary text-primary text-xs font-body uppercase tracking-widest hover:bg-primary hover:text-white transition-all duration-200"
            >
              <Icon name="mail" className="text-[16px]" />
              {c.cta?.contact_text ?? 'Contact Form'}
            </Link>
          </div>
        </div>
      </div>
    </>
  );
}
