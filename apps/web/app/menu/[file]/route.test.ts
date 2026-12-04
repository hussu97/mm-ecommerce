import { beforeEach, describe, expect, it, vi } from 'vitest';

const pdf = vi.fn();
const pageview = vi.fn();
vi.mock('@/lib/api-server', () => ({ menusApi: { pdf: (name: string) => pdf(name) } }));
vi.mock('@/lib/server-pageview', () => ({
  recordServerPageview: (req: Request, title: string) => pageview(req.url, title),
}));
vi.mock('next/server', () => ({ after: (fn: () => unknown) => fn() }));

import { GET } from './route';

const get = (file: string) => GET(new Request(`https://x/menu/${file}`), { params: Promise.resolve({ file }) });

describe('/menu/<branch>.pdf', () => {
  beforeEach(() => {
    pdf.mockReset();
    pageview.mockReset();
    pdf.mockResolvedValue(new TextEncoder().encode('%PDF').buffer);
  });

  it('serves the English menu inline', async () => {
    const res = await get('barsha-heights.pdf');
    expect(pdf).toHaveBeenCalledWith('barsha-heights-menu-en.pdf');
    expect(res.status).toBe(200);
    expect(res.headers.get('content-type')).toBe('application/pdf');
    expect(res.headers.get('content-disposition')).toBe('inline; filename="barsha-heights-menu-en.pdf"');
    expect(res.headers.get('cache-control')).toBe('private, max-age=300');
    expect(await res.text()).toBe('%PDF');
  });

  it('records the scan with its campaign', async () => {
    await GET(new Request('https://x/menu/barsha-heights.pdf?utm_source=qr'), {
      params: Promise.resolve({ file: 'barsha-heights.pdf' }),
    });
    expect(pageview).toHaveBeenCalledWith(
      'https://x/menu/barsha-heights.pdf?utm_source=qr',
      'Menu PDF: barsha-heights-menu-en.pdf',
    );
  });

  it('serves the Arabic menu from .ar.pdf', async () => {
    await get('sharjah-kitchen.ar.pdf');
    expect(pdf).toHaveBeenCalledWith('sharjah-kitchen-menu-ar.pdf');
  });

  it('404s a branch with no menu', async () => {
    pdf.mockResolvedValue(null);
    expect((await get('karama.pdf')).status).toBe(404);
    expect(pageview).not.toHaveBeenCalled();
  });

  it.each(['barsha-heights', 'barsha-heights.fr.pdf', 'Barsha.pdf', '..%2Fx.pdf', '-x.pdf'])(
    'refuses %s without asking the API',
    async (file) => {
      expect((await get(file)).status).toBe(404);
      expect(pdf).not.toHaveBeenCalled();
    },
  );
});
