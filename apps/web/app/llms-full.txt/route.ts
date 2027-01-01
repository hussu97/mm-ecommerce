import { NextResponse } from 'next/server';

import { cmsApi, feedApi, loyaltyApi } from '@/lib/api-server';
import { loyaltyFaq } from '@/lib/loyalty';
import { absoluteLinks, productEntry, shopSections, SUMMARY } from '@/lib/llms';
import { getShopFacts } from '@/lib/llms-server';
import { SITE_URL } from '@/lib/schema';

/**
 * Everything, as text: the shop, the whole menu with real prices and sizes, the
 * FAQ and the articles. Facts come from `lib/llms.ts`; see the note there.
 *
 * Every fetch of content throws, so ISR keeps the last good copy rather than
 * caching a file with the menu missing.
 */
export const revalidate = 3600;

interface FaqItem { question: string; answer: string }

export async function GET() {
  const [facts, categories, products, faqPage, posts, loyalty] = await Promise.all([
    getShopFacts(),
    feedApi.categories(),
    feedApi.products(),
    cmsApi.getPage('faq', 'en'),
    feedApi.posts(),
    loyaltyApi.program(),
  ]);

  const faq = [
    ...((faqPage.content.items as FaqItem[] | undefined) ?? []),
    ...(loyalty ? [loyaltyFaq(loyalty)] : []),
  ];

  const sections = [
    `# Melting Moments Cakes\n\n> ${SUMMARY}\n\n${shopSections(facts)}`,
    ...categories
      .filter((c) => c.is_active)
      .map((c) => {
        const entries = products.filter((p) => p.category_id === c.id);
        if (entries.length === 0) return '';
        return [
          `## ${c.name}`,
          c.description ?? '',
          ...entries.map((p) => productEntry(p, c.slug)),
        ]
          .filter(Boolean)
          .join('\n\n');
      }),
    faq.length &&
      `## Frequently asked questions\n\n${faq
        .map(({ question, answer }) => `### ${question}\n${absoluteLinks(answer)}`)
        .join('\n\n')}`,
    posts.length &&
      `## Articles\n\n${posts
        .map(({ slug, content }) =>
          [
            `### ${content.title ?? slug}`,
            `${SITE_URL}/en/blog/${slug}`,
            content.excerpt,
            // The article's own headings, two levels down under this one.
            content.body && absoluteLinks(content.body).replace(/^#{1,2} /gm, '#### '),
          ]
            .filter(Boolean)
            .join('\n\n'),
        )
        .join('\n\n')}`,
  ];

  return new NextResponse(`${sections.filter(Boolean).join('\n\n')}\n`, {
    headers: { 'Content-Type': 'text/plain; charset=utf-8' },
  });
}
