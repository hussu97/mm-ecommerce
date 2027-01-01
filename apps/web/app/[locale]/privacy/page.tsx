import type { Metadata } from 'next';
import { cmsApi } from '@/lib/api-server';
import { Breadcrumb } from '@/components/ui';
import { getContact } from '@/lib/business';
import { createT, getTranslations } from '@/lib/i18n/server';
import { breadcrumbLd as breadcrumbs, pageMetadata } from '@/lib/seo';

interface Section {
  title: string;
  body: string;
}

interface PrivacyContent {
  header?: { title?: string; subtitle?: string };
  intro?: string;
  sections?: Section[];
  contact?: { email?: string; phone?: string };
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
    .getPage('privacy', locale)
    .then((page) => (page.content as PrivacyContent).seo)
    .catch(() => undefined);
  return pageMetadata({
    locale,
    path: '/privacy',
    title: seo?.title ?? 'Privacy Policy',
    description: seo?.description,
  });
}

export default async function PrivacyPage({
  params,
}: {
  params: Promise<{ locale: string }>;
}) {
  const { locale } = await params;
  let c: PrivacyContent = {};
  try {
    const page = await cmsApi.getPage('privacy', locale);
    c = page.content as PrivacyContent;
  } catch {
    // fallback to empty
  }

  // The contact page's number: a second copy of it here had gone stale.
  const [translations, { phone }] = await Promise.all([getTranslations(locale), getContact()]);
  const t = createT(translations);
  const sections = c.sections ?? [];

  const breadcrumbLd = {
    '@context': 'https://schema.org',
    ...breadcrumbs(
      [{ name: t('breadcrumb.home'), path: '' }, { name: t('nav.privacy'), path: '/privacy' }],
      locale,
    ),
  };

  return (
    <div className="max-w-3xl mx-auto px-4 py-16">
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(breadcrumbLd) }}
      />
      <Breadcrumb items={[{ label: t('breadcrumb.home'), href: `/${locale}` }, { label: t('nav.privacy') }]} />
      {/* Header */}
      <h1 className="font-display text-3xl sm:text-4xl text-primary mb-2">
        {c.header?.title ?? 'Privacy Policy'}
      </h1>
      {c.header?.subtitle && (
        <p className="font-body text-xs text-gray-400 uppercase tracking-widest mb-6">
          {c.header.subtitle}
        </p>
      )}
      <div className="h-px bg-secondary/40 mb-8" />

      {/* Intro */}
      {c.intro && (
        <div className="mb-10">
          {c.intro.split('\n\n').filter(Boolean).map((p, i) => (
            <p key={i} className="font-body text-sm text-gray-600 leading-relaxed mb-4 last:mb-0">
              {p}
            </p>
          ))}
        </div>
      )}

      {/* Sections */}
      {sections.length > 0 && (
        <div className="space-y-10">
          {sections.map((section, i) => (
            <div key={i}>
              {section.title && (
                <h2 className="font-display text-xl text-primary mb-4">{section.title}</h2>
              )}
              <div className="space-y-3">
                {section.body.split('\n\n').filter(Boolean).map((para, j) => (
                  <p key={j} className="font-body text-sm text-gray-600 leading-relaxed whitespace-pre-line">
                    {para}
                  </p>
                ))}
              </div>
            </div>
          ))}
        </div>
      )}

      {/* Contact */}
      {c.contact && (
        <div className="mt-12 border border-secondary/40 bg-[#f9f5f0] p-6">
          <h2 className="font-display text-xl text-primary mb-4">{t('nav.contact')}</h2>
          <div className="space-y-2">
            {c.contact.email && (
              <p className="font-body text-sm text-gray-600">
                {t('contact.email_label')}:{' '}
                <a href={`mailto:${c.contact.email}`} className="text-primary hover:underline">
                  {c.contact.email}
                </a>
              </p>
            )}
            {phone && (
              <p className="font-body text-sm text-gray-600">
                {t('contact.whatsapp')}:{' '}
                <a href={`tel:${phone.replace(/\s/g, '')}`} className="text-primary hover:underline">
                  <bdi dir="ltr">{phone}</bdi>
                </a>
              </p>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
