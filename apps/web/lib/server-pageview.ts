/**
 * A page view recorded from the server, for responses the Umami tracker can
 * never run in.
 *
 * The tracker is a script on our HTML pages. A QR code that opens a PDF
 * directly (`/menu/<branch>.pdf`) loads no page, so without this a scan — and
 * the `utm_*` campaign on the printed code — would never reach Umami. This
 * posts the same event the tracker would have, with the visitor's address and
 * Vercel's geolocation attached as `/vague/api/send` does.
 *
 * Only `utm_*` survives from the query string, the same backstop the relay
 * applies. Never throws and gives up after 2s: a lost analytics event must not
 * cost anybody their menu.
 */
import 'server-only';

const UMAMI_SEND_URL = 'https://cloud.umami.is/api/send';

const GEO_HEADERS: [from: string, to: string][] = [
  ['x-vercel-ip-country', 'x-umami-client-country'],
  ['x-vercel-ip-country-region', 'x-umami-client-region'],
  ['x-vercel-ip-city', 'x-umami-client-city'],
];

const PRIVATE_IP =
  /^(?:::1|::ffff:127\.|127\.|10\.|192\.168\.|169\.254\.|172\.(?:1[6-9]|2\d|3[01])\.|f[cd])/i;

/** The path plus any `utm_*` parameters, and nothing else from the query. */
export function trackedPath(url: URL): string {
  const utm = new URLSearchParams();
  for (const [key, value] of url.searchParams) {
    if (key.toLowerCase().startsWith('utm_')) utm.append(key, value);
  }
  const kept = utm.toString();
  return kept ? `${url.pathname}?${kept}` : url.pathname;
}

export async function recordServerPageview(request: Request, title: string): Promise<void> {
  const website = process.env.NEXT_PUBLIC_UMAMI_WEBSITE_ID;
  if (!website) return;

  const url = new URL(request.url);
  const h = request.headers;
  const ip = h.get('x-forwarded-for')?.split(',')[0].trim() || h.get('x-real-ip')?.trim();

  const headers: Record<string, string> = {
    'content-type': 'application/json',
    // Umami drops an event with no user agent; the scanning phone's is the honest one.
    'user-agent': h.get('user-agent') ?? 'Mozilla/5.0',
  };
  for (const [from, to] of GEO_HEADERS) {
    const value = h.get(from);
    if (value) headers[to] = value;
  }
  if (ip && !PRIVATE_IP.test(ip)) headers['x-umami-client-ip'] = ip;

  try {
    await fetch(UMAMI_SEND_URL, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        type: 'event',
        payload: {
          website,
          hostname: url.hostname,
          url: trackedPath(url),
          referrer: '',
          title,
          language: (h.get('accept-language') ?? '').split(',')[0].trim(),
          ...(ip && !PRIVATE_IP.test(ip) ? { ip } : {}),
        },
      }),
      signal: AbortSignal.timeout(2000),
    });
  } catch {
    // Analytics is best-effort; the menu has already been served.
  }
}
