import { getContact } from '@/lib/business';

export const revalidate = 86400;

/** RFC 9116. `Expires` must stay under a year away: move it on when it nears. */
export async function GET() {
  const { email } = await getContact();
  const body = `Contact: mailto:${email}
Preferred-Languages: en, ar
Canonical: https://meltingmomentscakes.com/.well-known/security.txt
Expires: 2027-12-31T00:00:00.000Z
`;

  return new Response(body, {
    headers: {
      'Content-Type': 'text/plain; charset=utf-8',
      'Cache-Control': 'public, max-age=86400',
    },
  });
}
