'use client';

import Link from 'next/link';
import { ContactLink } from '@/components/analytics/ContactLink';
import Image from 'next/image';
import { useTranslation } from '@/lib/i18n/TranslationProvider';
import { withFallback } from '@/lib/i18n/fallback';
import { LEGAL_ENTITY } from '@/lib/schema';

const SERVICE_AREA_KEY = 'footer.service_area';

export function Footer({ whatsapp }: { whatsapp: string }) {
  const { locale, t } = useTranslation();
  const currentYear = new Date().getFullYear();
  const serviceArea = t(SERVICE_AREA_KEY);
  // Falls back until the API's boot seed adds the row (the web can deploy first).
  const legalLine = withFallback(
    t,
    'footer.legal_entity',
    'a trading name of {legal_name} · TRN {trn}',
    { legal_name: LEGAL_ENTITY.name, trn: LEGAL_ENTITY.trn },
  );

  return (
    <footer className="bg-[#f9f5f0] border-t-2 border-secondary">
      <div className="max-w-7xl mx-auto px-4 py-12">

        {/* Top section */}
        <div className="flex flex-col items-center gap-5 mb-10">
          <Image
            src="/images/logos/color_logo.jpeg"
            alt="Melting Moments"
            width={56}
            height={56}
            className="object-contain"
          />
          <p className="text-sm text-gray-500 font-body italic text-center max-w-xs">
            {t('footer.tagline')}
          </p>
          {/* Where the business is and where it reaches. On every page because
              that is what a local search has to be able to find.

              `t` falls back to the key itself when a translation is missing, so
              this stays hidden until the i18n seed has run rather than printing
              "footer.service_area" across the bottom of the site. */}
          {serviceArea !== SERVICE_AREA_KEY && (
            <p className="text-xs text-gray-400 font-body text-center max-w-sm leading-relaxed">
              {serviceArea}
            </p>
          )}

          {/* Social */}
          <div className="flex items-center gap-4">
            <a
              href="https://www.instagram.com/meltingmomentscakes"
              target="_blank"
              rel="noopener noreferrer"
              className="text-primary hover:opacity-70 transition-opacity"
              aria-label="Instagram"
            >
              <svg className="w-5 h-5" fill="currentColor" viewBox="0 0 24 24">
                <path d="M12 2.163c3.204 0 3.584.012 4.85.07 3.252.148 4.771 1.691 4.919 4.919.058 1.265.069 1.645.069 4.849 0 3.205-.012 3.584-.069 4.849-.149 3.225-1.664 4.771-4.919 4.919-1.266.058-1.644.07-4.85.07-3.204 0-3.584-.012-4.849-.07-3.26-.149-4.771-1.699-4.919-4.92-.058-1.265-.07-1.644-.07-4.849 0-3.204.013-3.583.07-4.849.149-3.227 1.664-4.771 4.919-4.919 1.266-.057 1.645-.069 4.849-.069zM12 0C8.741 0 8.333.014 7.053.072 2.695.272.273 2.69.073 7.052.014 8.333 0 8.741 0 12c0 3.259.014 3.668.072 4.948.2 4.358 2.618 6.78 6.98 6.98C8.333 23.986 8.741 24 12 24c3.259 0 3.668-.014 4.948-.072 4.354-.2 6.782-2.618 6.979-6.98.059-1.28.073-1.689.073-4.948 0-3.259-.014-3.667-.072-4.947-.196-4.354-2.617-6.78-6.979-6.98C15.668.014 15.259 0 12 0zm0 5.838a6.162 6.162 0 100 12.324 6.162 6.162 0 000-12.324zM12 16a4 4 0 110-8 4 4 0 010 8zm6.406-11.845a1.44 1.44 0 100 2.881 1.44 1.44 0 000-2.881z" />
              </svg>
            </a>
            <ContactLink
              href={whatsapp}
              channel="whatsapp"
              surface="footer"
              target="_blank"
              rel="noopener noreferrer"
              className="text-primary hover:opacity-70 transition-opacity"
              ariaLabel="WhatsApp"
            >
              <svg className="w-5 h-5" fill="currentColor" viewBox="0 0 24 24">
                <path d="M17.472 14.382c-.297-.149-1.758-.867-2.03-.967-.273-.099-.471-.148-.67.15-.197.297-.767.966-.94 1.164-.173.199-.347.223-.644.075-.297-.15-1.255-.463-2.39-1.475-.883-.788-1.48-1.761-1.653-2.059-.173-.297-.018-.458.13-.606.134-.133.298-.347.446-.52.149-.174.198-.298.298-.497.099-.198.05-.371-.025-.52-.075-.149-.669-1.612-.916-2.207-.242-.579-.487-.5-.669-.51-.173-.008-.371-.01-.57-.01-.198 0-.52.074-.792.372-.272.297-1.04 1.016-1.04 2.479 0 1.462 1.065 2.875 1.213 3.074.149.198 2.096 3.2 5.077 4.487.709.306 1.262.489 1.694.625.712.227 1.36.195 1.871.118.571-.085 1.758-.719 2.006-1.413.248-.694.248-1.289.173-1.413-.074-.124-.272-.198-.57-.347m-5.421 7.403h-.004a9.87 9.87 0 01-5.031-1.378l-.361-.214-3.741.982.998-3.648-.235-.374a9.86 9.86 0 01-1.51-5.26c.001-5.45 4.436-9.884 9.888-9.884 2.64 0 5.122 1.03 6.988 2.898a9.825 9.825 0 012.893 6.994c-.003 5.45-4.437 9.884-9.885 9.884m8.413-18.297A11.815 11.815 0 0012.05 0C5.495 0 .16 5.335.157 11.892c0 2.096.547 4.142 1.588 5.945L.057 24l6.305-1.654a11.882 11.882 0 005.683 1.448h.005c6.554 0 11.89-5.335 11.893-11.893a11.821 11.821 0 00-3.48-8.413z" />
              </svg>
            </ContactLink>
          </div>
        </div>

        {/* Divider */}
        <div className="h-px bg-secondary/40 mb-8" />

        {/* Bottom links */}
        <div className="flex flex-col sm:flex-row items-center justify-between gap-4">
          <p className="text-xs text-gray-400 font-body">
            {/* The registered entity behind the brand, on every page — domain
                ownership checks look for the legal name and TRN on the site. */}
            &copy; {currentYear} Melting Moments Cakes, {legalLine}. {t('footer.copyright')}
          </p>
          <nav className="flex flex-wrap items-center justify-center gap-x-5 gap-y-2">
            {[
              { href: `/${locale}/about`,   label: t('nav.about') },
              { href: `/${locale}/faq`,     label: t('nav.faq') },
              // Falls back for the same reason the legal line does.
              { href: `/${locale}/loyalty`, label: withFallback(t, 'loyalty.title', 'Loyalty rewards') },
              { href: `/${locale}/contact`, label: t('nav.contact') },
              { href: `/${locale}/privacy`, label: t('nav.privacy') },
            ].map(({ href, label }) => (
              <Link
                key={href}
                href={href}
                className="text-xs text-gray-400 hover:text-primary transition-colors font-body uppercase tracking-widest"
              >
                {label}
              </Link>
            ))}
          </nav>
        </div>
      </div>
    </footer>
  );
}
