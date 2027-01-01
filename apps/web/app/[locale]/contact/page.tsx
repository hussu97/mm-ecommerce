import type { Metadata } from 'next';
import { cmsApi } from '@/lib/api-server';
import { Breadcrumb } from '@/components/ui';
import { ContactLink } from '@/components/analytics/ContactLink';
import { getBusinessDetails } from '@/lib/business';
import { createT, getTranslations } from '@/lib/i18n/server';
import { hoursLines } from '@/lib/opening-hours';
import { bakeryNode, BUSINESS_ID, SITE_URL } from '@/lib/schema';
import { asLang, breadcrumbLd, pageMetadata } from '@/lib/seo';
import { Icon } from '@/components/ui/Icon';

interface ContactContent {
  header?: { label?: string; title?: string; subtitle?: string };
  info?: {
    phone?: string;
    whatsapp?: string;
    email?: string;
    location?: string;
    location_detail?: string;
    hours?: string;
    hours_detail?: string;
  };
  cards?: {
    whatsapp_title?: string;
    whatsapp_cta?: string;
    email_title?: string;
    email_cta?: string;
    location_title?: string;
    hours_title?: string;
  };
  social?: {
    label?: string;
    instagram_label?: string;
    instagram_handle?: string;
    instagram_url?: string;
  };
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
    .getPage('contact', locale)
    .then((page) => (page.content as ContactContent).seo)
    .catch(() => undefined);
  return pageMetadata({
    locale,
    path: '/contact',
    title: seo?.title ?? 'Contact Us',
    description: seo?.description,
  });
}

export default async function ContactPage({
  params,
}: {
  params: Promise<{ locale: string }>;
}) {
  const { locale } = await params;
  const [business, translations, c] = await Promise.all([
    getBusinessDetails(),
    getTranslations(locale),
    // Empty copy when the CMS is down; the details below do not depend on it.
    cmsApi.getPage('contact', locale).then(
      (page) => page.content as ContactContent,
      (): ContactContent => ({}),
    ),
  ]);
  const t = createT(translations);
  const lang = asLang(locale);

  // Where the shop is and when it opens come from the branch, not from the copy.
  // The copy said the late opening was at the weekend and, in Arabic, that the
  // shop was in Dubai.
  const [kitchen] = business.pickupPoints;
  const address = (lang === 'ar' && kitchen?.address_ar) || kitchen?.address || c.info?.location;
  const hours = hoursLines(kitchen?.weekly_hours, lang);

  const cards = c.cards ?? {};
  const INFO_CARDS = [
    {
      icon: 'chat',
      title: cards.whatsapp_title ?? 'WhatsApp',
      lines: [business.phone],
      href: business.whatsapp,
      cta: cards.whatsapp_cta ?? null,
      channel: 'whatsapp' as const,
    },
    {
      icon: 'mail',
      title: cards.email_title ?? 'Email',
      lines: [business.email],
      href: `mailto:${business.email}`,
      cta: cards.email_cta ?? null,
      channel: 'email' as const,
    },
    {
      icon: 'location_on',
      title: cards.location_title ?? 'Location',
      lines: [address, c.info?.location_detail].filter((l): l is string => Boolean(l)),
      href: null,
      cta: null,
      channel: null,
    },
    {
      icon: 'schedule',
      title: cards.hours_title ?? 'Hours',
      lines: hours.length ? hours : [c.info?.hours ?? '', c.info?.hours_detail ?? ''].filter(Boolean),
      href: null,
      cta: null,
      channel: null,
    },
  ];

  const jsonLd = {
    '@context': 'https://schema.org',
    // The same node the home page declares — the phone number and the opening
    // hours belong to one bakery, not to whichever page you happened to land on.
    ...bakeryNode(business, locale),
  };

  const pageLd = {
    '@context': 'https://schema.org',
    '@graph': [
      {
        '@type': 'ContactPage',
        '@id': `${SITE_URL}/${locale}/contact`,
        name: c.seo?.title ?? t('nav.contact'),
        description: c.seo?.description,
        url: `${SITE_URL}/${locale}/contact`,
        inLanguage: locale,
        about: { '@id': BUSINESS_ID },
      },
      breadcrumbLd(
        [{ name: t('breadcrumb.home'), path: '' }, { name: t('nav.contact'), path: '/contact' }],
        locale,
      ),
    ],
  };

  return (
    <>
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd) }}
      />
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(pageLd) }}
      />

      {/* Header */}
      <div className="bg-[#f9f5f0] border-b border-secondary/30">
        <div className="max-w-3xl mx-auto px-4 py-14 text-center">
          {c.header?.label && (
            <p className="text-xs font-body uppercase tracking-widest text-secondary mb-3">
              {c.header.label}
            </p>
          )}
          <h1 className="font-display text-4xl sm:text-5xl text-primary mb-4">{c.header?.title ?? ''}</h1>
          <p className="font-body text-sm text-gray-500 max-w-md mx-auto">
            {c.header?.subtitle ?? ''}
          </p>
        </div>
      </div>

      <div className="max-w-6xl mx-auto px-4 py-14">
        <Breadcrumb items={[{ label: t('breadcrumb.home'), href: `/${locale}` }, { label: t('nav.contact') }]} />

        {/* Info Cards */}
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-4 mb-14">
          {INFO_CARDS.map(({ icon, title, lines, href, cta, channel }) => (
            <div
              key={title}
              className="border border-gray-200 p-5 text-center hover:border-primary transition-colors group"
            >
              <Icon name={icon} className="text-2xl text-secondary group-hover:text-primary mb-3 block transition-colors" />
              <h2 className="font-body text-xs font-medium uppercase tracking-widest text-gray-700 mb-2">
                {title}
              </h2>
              {lines.map(line => (
                <p key={line} className="font-body text-xs text-gray-500 leading-relaxed">
                  {/* A phone number in Arabic text has its digit groups
                      reordered without its own direction. */}
                  {channel ? <bdi dir="ltr">{line}</bdi> : line}
                </p>
              ))}
              {href && cta && channel && (
                <ContactLink
                  href={href}
                  channel={channel}
                  target={href.startsWith('http') ? '_blank' : undefined}
                  rel={href.startsWith('http') ? 'noopener noreferrer' : undefined}
                  className="inline-block mt-3 text-[11px] font-body uppercase tracking-widest text-primary hover:underline transition-colors"
                >
                  {cta} →
                </ContactLink>
              )}
            </div>
          ))}
        </div>

        {/* Map */}
        <div className="aspect-[21/9] w-full overflow-hidden border border-gray-200 mb-8">
          <iframe
            src="https://www.google.com/maps/embed?pb=!1m18!1m12!1m3!1d3607.8!2d55.3736131!3d25.3304139!2m3!1f0!2f0!3f0!3m2!1i1024!2i768!4f13.1!3m3!1m2!1s0x3e5f5b6497ee3a03%3A0x5588dafa14259759!2sMelting%20Moments%20Cakes!5e0!3m2!1sen!2sae!4v1700000000000!5m2!1sen!2sae"
            width="100%"
            height="100%"
            style={{ border: 0 }}
            allowFullScreen
            loading="lazy"
            referrerPolicy="no-referrer-when-downgrade"
            title="Melting Moments Cakes — Sharjah, UAE"
          />
        </div>

        {/* Social Links */}
        <div>
          {c.social?.label && (
            <h2 className="text-xs font-body uppercase tracking-widest text-gray-500 mb-4">
              {c.social.label}
            </h2>
          )}
          <div className="flex flex-wrap gap-3">
            {c.social?.instagram_url && (
              <ContactLink
                href={c.social.instagram_url}
                channel="instagram"
                target="_blank"
                rel="noopener noreferrer"
                className="flex items-center gap-3 border border-gray-200 hover:border-primary px-4 py-3 transition-colors group"
              >
                <svg
                  viewBox="0 0 24 24"
                  className="w-5 h-5 text-gray-500 group-hover:text-primary transition-colors"
                  fill="currentColor"
                >
                  <path d="M12 2.163c3.204 0 3.584.012 4.85.07 3.252.148 4.771 1.691 4.919 4.919.058 1.265.069 1.645.069 4.849 0 3.205-.012 3.584-.069 4.849-.149 3.225-1.664 4.771-4.919 4.919-1.266.058-1.644.07-4.85.07-3.204 0-3.584-.012-4.849-.07-3.26-.149-4.771-1.699-4.919-4.92-.058-1.265-.07-1.644-.07-4.849 0-3.204.013-3.583.07-4.849.149-3.227 1.664-4.771 4.919-4.919 1.266-.057 1.645-.069 4.849-.069zm0-2.163c-3.259 0-3.667.014-4.947.072-4.358.2-6.78 2.618-6.98 6.98-.059 1.281-.073 1.689-.073 4.948 0 3.259.014 3.668.072 4.948.2 4.358 2.618 6.78 6.98 6.98 1.281.058 1.689.072 4.948.072 3.259 0 3.668-.014 4.948-.072 4.354-.2 6.782-2.618 6.979-6.98.059-1.28.073-1.689.073-4.948 0-3.259-.014-3.667-.072-4.947-.196-4.354-2.617-6.78-6.979-6.98-1.281-.059-1.69-.073-4.949-.073zm0 5.838c-3.403 0-6.162 2.759-6.162 6.162s2.759 6.163 6.162 6.163 6.162-2.759 6.162-6.163c0-3.403-2.759-6.162-6.162-6.162zm0 10.162c-2.209 0-4-1.79-4-4 0-2.209 1.791-4 4-4s4 1.791 4 4c0 2.21-1.791 4-4 4zm6.406-11.845c-.796 0-1.441.645-1.441 1.44s.645 1.44 1.441 1.44c.795 0 1.439-.645 1.439-1.44s-.644-1.44-1.439-1.44z"/>
                </svg>
                <div>
                  <p className="text-xs font-body font-medium text-gray-700 group-hover:text-primary transition-colors">
                    {c.social.instagram_label ?? 'Instagram'}
                  </p>
                  {c.social.instagram_handle && (
                    <p className="text-[11px] font-body text-gray-400">{c.social.instagram_handle}</p>
                  )}
                </div>
              </ContactLink>
            )}
            {business.whatsapp && (
              <ContactLink
                href={business.whatsapp}
                channel="whatsapp"
                target="_blank"
                rel="noopener noreferrer"
                className="flex items-center gap-3 border border-gray-200 hover:border-primary px-4 py-3 transition-colors group"
              >
                <svg
                  viewBox="0 0 24 24"
                  className="w-5 h-5 text-gray-500 group-hover:text-primary transition-colors"
                  fill="currentColor"
                >
                  <path d="M17.472 14.382c-.297-.149-1.758-.867-2.03-.967-.273-.099-.471-.148-.67.15-.197.297-.767.966-.94 1.164-.173.199-.347.223-.644.075-.297-.15-1.255-.463-2.39-1.475-.883-.788-1.48-1.761-1.653-2.059-.173-.297-.018-.458.13-.606.134-.133.298-.347.446-.52.149-.174.198-.298.298-.497.099-.198.05-.371-.025-.52-.075-.149-.669-1.612-.916-2.207-.242-.579-.487-.5-.669-.51-.173-.008-.371-.01-.57-.01-.198 0-.52.074-.792.372-.272.297-1.04 1.016-1.04 2.479 0 1.462 1.065 2.875 1.213 3.074.149.198 2.096 3.2 5.077 4.487.709.306 1.262.489 1.694.625.712.227 1.36.195 1.871.118.571-.085 1.758-.719 2.006-1.413.248-.694.248-1.289.173-1.413-.074-.124-.272-.198-.57-.347m-5.421 7.403h-.004a9.87 9.87 0 01-5.031-1.378l-.361-.214-3.741.982.998-3.648-.235-.374a9.86 9.86 0 01-1.51-5.26c.001-5.45 4.436-9.884 9.888-9.884 2.64 0 5.122 1.03 6.988 2.898a9.825 9.825 0 012.893 6.994c-.003 5.45-4.437 9.884-9.885 9.884m8.413-18.297A11.815 11.815 0 0012.05 0C5.495 0 .16 5.335.157 11.892c0 2.096.547 4.142 1.588 5.945L.057 24l6.305-1.654a11.882 11.882 0 005.683 1.448h.005c6.554 0 11.89-5.335 11.893-11.893a11.821 11.821 0 00-3.48-8.413z"/>
                </svg>
                <div>
                  <p className="text-xs font-body font-medium text-gray-700 group-hover:text-primary transition-colors">
                    {cards.whatsapp_title ?? 'WhatsApp'}
                  </p>
                  <p className="text-[11px] font-body text-gray-400"><bdi dir="ltr">{business.phone}</bdi></p>
                </div>
              </ContactLink>
            )}
          </div>
        </div>
      </div>
    </>
  );
}
