import { afterEach, describe, expect, it, vi } from 'vitest';

import { recordServerPageview, trackedPath } from './server-pageview';

describe('trackedPath', () => {
  it('keeps utm_* and drops everything else', () => {
    expect(trackedPath(new URL('https://x/menu/a.pdf?utm_source=qr&email=a@b.c&utm_campaign=poster'))).toBe(
      '/menu/a.pdf?utm_source=qr&utm_campaign=poster',
    );
    expect(trackedPath(new URL('https://x/menu/a.pdf?email=a@b.c'))).toBe('/menu/a.pdf');
  });
});

describe('recordServerPageview', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  it('posts a page view with the visitor attached', async () => {
    vi.stubEnv('NEXT_PUBLIC_UMAMI_WEBSITE_ID', 'site-1');
    const fetchMock = vi.fn().mockResolvedValue(new Response('{}'));
    vi.stubGlobal('fetch', fetchMock);

    await recordServerPageview(
      new Request('https://meltingmomentscakes.com/menu/a.pdf?utm_source=qr&x=1', {
        headers: {
          'user-agent': 'Phone',
          'x-forwarded-for': '94.200.1.1, 10.0.0.1',
          'x-vercel-ip-country': 'AE',
          'accept-language': 'ar-AE,ar;q=0.9',
        },
      }),
      'Menu PDF: a-menu-en.pdf',
    );

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://cloud.umami.is/api/send');
    expect(init.headers).toMatchObject({ 'user-agent': 'Phone', 'x-umami-client-country': 'AE', 'x-umami-client-ip': '94.200.1.1' });
    expect(JSON.parse(init.body)).toEqual({
      type: 'event',
      payload: {
        website: 'site-1',
        hostname: 'meltingmomentscakes.com',
        url: '/menu/a.pdf?utm_source=qr',
        referrer: '',
        title: 'Menu PDF: a-menu-en.pdf',
        language: 'ar-AE',
        ip: '94.200.1.1',
      },
    });
  });

  it('does nothing without a website id, and never throws', async () => {
    const fetchMock = vi.fn().mockRejectedValue(new Error('down'));
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_UMAMI_WEBSITE_ID', '');
    await recordServerPageview(new Request('https://x/a.pdf'), 't');
    expect(fetchMock).not.toHaveBeenCalled();

    vi.stubEnv('NEXT_PUBLIC_UMAMI_WEBSITE_ID', 'site-1');
    await expect(recordServerPageview(new Request('https://x/a.pdf'), 't')).resolves.toBeUndefined();
  });
});
