/**
 * `/menu/<branch>.pdf` (English) and `/menu/<branch>.ar.pdf` (Arabic): the
 * branch's live menu, on our own domain.
 *
 * This is the address printed QR codes carry. It used to be the bucket's own
 * `storage.googleapis.com/.../menus/<branch>-menu-<lang>.pdf`, which tied every
 * sticker in a shop window to the bucket staying public-read. The API now
 * reads the object for us (`GET /menus/{filename}`), so access to the bucket
 * can change without reprinting anything.
 *
 * The dot in the path keeps it clear of the locale proxy (its matcher skips
 * anything that looks like a file), so it is served as-is, not redirected
 * under `/en`.
 */
import { after } from 'next/server';

import { menusApi } from '@/lib/api-server';
import { recordServerPageview } from '@/lib/server-pageview';

/** `<branch>.pdf` or `<branch>.ar.pdf`; the branch slug is `menu_pdf_filename`'s. */
const FILE = /^([a-z0-9]+(?:-[a-z0-9]+)*)(?:\.(ar))?\.pdf$/;

export async function GET(
  request: Request,
  { params }: { params: Promise<{ file: string }> },
): Promise<Response> {
  const match = FILE.exec((await params).file);
  if (!match) return new Response('Menu not found', { status: 404 });

  const [, branch, lang = 'en'] = match;
  const filename = `${branch}-menu-${lang}.pdf`;
  const pdf = await menusApi.pdf(filename);
  if (!pdf) return new Response('Menu not found', { status: 404 });

  // A PDF loads no tracker, so the scan (and the `utm_*` on the printed code)
  // is recorded here, after the response has gone.
  after(() => recordServerPageview(request, `Menu PDF: ${filename}`));

  return new Response(pdf, {
    headers: {
      'Content-Type': 'application/pdf',
      'Content-Disposition': `inline; filename="${filename}"`,
      // Browser-only caching: a CDN hit would never reach this handler, and
      // every scan has to, to be counted. Five minutes matches the publisher.
      'Cache-Control': 'private, max-age=300',
    },
  });
}
