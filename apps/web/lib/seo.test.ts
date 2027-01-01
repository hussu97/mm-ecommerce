import { describe, expect, it } from 'vitest';

import { breadcrumbLd, pageMetadata, pageTitle } from './seo';

const META = { locale: 'ar', path: '/faq', title: 'الأسئلة الشائعة', description: 'وصف' };

describe('pageMetadata', () => {
  it('gives every page the same complete set of tags', () => {
    const meta = pageMetadata(META);

    expect(meta.alternates).toEqual({
      canonical: 'https://meltingmomentscakes.com/ar/faq',
      languages: {
        en: 'https://meltingmomentscakes.com/en/faq',
        ar: 'https://meltingmomentscakes.com/ar/faq',
        'x-default': 'https://meltingmomentscakes.com/en/faq',
      },
    });
    // Next replaces an inherited `openGraph`, so what is missing here is missing.
    expect(meta.openGraph).toMatchObject({
      type: 'website',
      url: 'https://meltingmomentscakes.com/ar/faq',
      locale: 'ar_AE',
      alternateLocale: ['en_AE'],
      siteName: 'ملتنج مومنتس',
      images: [{ url: '/opengraph-image' }],
    });
  });

  it('makes a later listing page its own canonical', () => {
    const meta = pageMetadata({ locale: 'en', path: '/brownies', title: 'Brownies', page: 2 });
    expect(meta.alternates?.canonical).toBe('https://meltingmomentscakes.com/en/brownies?page=2');
    expect(meta.openGraph).toMatchObject({ url: 'https://meltingmomentscakes.com/en/brownies?page=2' });
  });
});

describe('pageTitle', () => {
  it('names the brand in the language of the page', () => {
    expect(pageTitle('FAQ', 'en')).toBe('FAQ | Melting Moments Cakes');
    expect(pageTitle('المدونة', 'ar')).toBe('المدونة | ملتنج مومنتس');
  });

  it('gives a long headline the room instead of the brand', () => {
    const long = "Delivering dessert across the UAE when it's 42 degrees outside";
    expect(pageTitle(long, 'en')).toBe(long);
  });
});

it('numbers a breadcrumb trail and leaves the current page unlinked when asked', () => {
  const trail = breadcrumbLd([{ name: 'Home', path: '' }, { name: 'Fudge Brownies' }], 'en');
  expect(trail.itemListElement).toEqual([
    { '@type': 'ListItem', position: 1, name: 'Home', item: 'https://meltingmomentscakes.com/en' },
    { '@type': 'ListItem', position: 2, name: 'Fudge Brownies' },
  ]);
});
