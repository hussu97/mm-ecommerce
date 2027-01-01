import type { Metadata } from 'next';
import { notFound } from 'next/navigation';
import Link from 'next/link';
import type { BlogPost } from '@/lib/types';
import { Breadcrumb } from '@/components/ui';
import { RSC_API_BASE } from '@/lib/api-server';
import { InlineText } from '@/components/ui/InlineText';
import { BLOG_TTL, CACHE_TAGS } from '@/lib/cache-policy';
import { withFallback } from '@/lib/i18n/fallback';
import { createT, getTranslations } from '@/lib/i18n/server';
import { BRAND, BUSINESS_ID, FOUNDER, OG_IMAGE, SITE_URL } from '@/lib/schema';
import { breadcrumbLd, pageMetadata } from '@/lib/seo';

/**
 * How long a rendered post is held before it is built again. A blog post is the
 * least volatile thing on the site, so this is generous by a wide margin.
 *
 * The literal is not a style choice: Next reads segment config statically, and
 * an imported constant fails the build with "Invalid segment configuration
 * export". It mirrors `CONTENT_TTL`'s ten-minute ceiling in
 * `lib/cache-policy.ts`, where the reasoning lives; a route revalidates on the
 * lowest TTL of anything it fetched, so without the on-demand purge the
 * page's translation and category fetches still bring it down to the minute.
 *
 * On its own this does nothing — see `generateStaticParams` below.
 */
export const revalidate = 600;


/**
 * Prerender the published posts.
 *
 * `revalidate` alone is not enough on a segment with dynamic params: Next
 * renders each path on demand and does not hold the result. This is what turns
 * the route into ISR — the same pairing as the product page.
 *
 * `dynamicParams` stays at its default of true, so a post published after the
 * build still renders; it just does not start warm.
 */
/**
 * The most posts `/blog/public` will hand over at once.
 *
 * Its ceiling, not a preference — the endpoint declares `per_page` as
 * `le=50`. This asked for 200, which is not a large page, it is a 422: the
 * fetch failed, `!res.ok` returned no params at all, and **nothing on this
 * route was prerendered**. The ISR the docstring above describes has therefore
 * never happened; every post has been rendering cold on first request since the
 * day it shipped, and the only trace was four `GET /blog/public 422`s a day in
 * the API log.
 *
 * Paged rather than raised, and paged the same way `sitemap.ts` already pages
 * this endpoint, so a shop that one day writes a fifty-first post prerenders it
 * instead of quietly dropping it.
 */
const BLOG_PAGE_SIZE = 50;

export async function generateStaticParams() {
  const locales = (process.env.NEXT_PUBLIC_SUPPORTED_LOCALES ?? 'en,ar').split(',');
  const slugs: string[] = [];

  try {
    let page = 1;
    for (;;) {
      const res = await fetch(
        `${RSC_API_BASE}/blog/public?per_page=${BLOG_PAGE_SIZE}&page=${page}`,
        { next: { revalidate: BLOG_TTL, tags: [CACHE_TAGS.blog] }, signal: AbortSignal.timeout(15000) },
      );
      if (!res.ok) break;

      const data = (await res.json()) as { items?: { slug: string }[]; pages?: number };
      slugs.push(...(data.items ?? []).map((post) => post.slug));

      if (!data.pages || page >= data.pages) break;
      page++;
    }
  } catch {
    // Whatever was collected before the failure still prerenders. The old code
    // answered `[]` on any error, which turned one slow request into a build
    // that warms nothing; `dynamicParams` stays true, so anything missed here
    // still renders on demand.
  }

  return slugs.flatMap((slug) => locales.map((locale) => ({ locale, slug })));
}

async function fetchPost(slug: string, locale: string): Promise<BlogPost | null> {
  try {
    const res = await fetch(
      `${RSC_API_BASE}/blog/public/${slug}?locale=${locale}`,
      { next: { revalidate: BLOG_TTL, tags: [CACHE_TAGS.blog] }, signal: AbortSignal.timeout(8000) },
    );
    if (!res.ok) return null;
    return res.json();
  } catch {
    return null;
  }
}

export async function generateMetadata({
  params,
}: {
  params: Promise<{ locale: string; slug: string }>;
}): Promise<Metadata> {
  const { locale, slug } = await params;
  const post = await fetchPost(slug, locale);
  if (!post) return { title: 'Post Not Found' };

  const c = post.content;
  const title = c.title ?? slug;
  const description = c.meta_description ?? c.excerpt ?? '';

  return pageMetadata({
    locale,
    path: `/blog/${slug}`,
    title,
    description,
    image: c.cover_image ? { url: c.cover_image, alt: title } : null,
    article: { publishedTime: post.created_at, modifiedTime: post.updated_at },
  });
}

/** Render a plain-text body with ## headings, paragraph breaks and inline links */
function BlogBody({ body, locale }: { body: string; locale: string }) {
  const blocks = body.split('\n\n').filter(Boolean);
  return (
    <div className="space-y-5">
      {blocks.map((block, i) => {
        if (block.startsWith('## ')) {
          return (
            <h2 key={i} className="font-display text-2xl text-primary mt-8 mb-2">
              {block.replace(/^## /, '')}
            </h2>
          );
        }
        if (block.startsWith('# ')) {
          return (
            <h2 key={i} className="font-display text-3xl text-primary mt-8 mb-2">
              {block.replace(/^# /, '')}
            </h2>
          );
        }
        return (
          <p key={i} className="font-body text-sm text-gray-600 leading-relaxed whitespace-pre-line">
            <InlineText text={block} locale={locale} />
          </p>
        );
      })}
    </div>
  );
}

function formatDate(iso: string, locale: string): string {
  try {
    return new Date(iso).toLocaleDateString(locale === 'ar' ? 'ar-AE' : 'en-AE', {
      year: 'numeric',
      month: 'long',
      day: 'numeric',
    });
  } catch {
    return iso.slice(0, 10);
  }
}

export default async function BlogPostPage({
  params,
}: {
  params: Promise<{ locale: string; slug: string }>;
}) {
  const { locale, slug } = await params;
  const post = await fetchPost(slug, locale);
  if (!post) notFound();

  const c = post.content;
  const title = c.title ?? slug;
  const t = createT(await getTranslations(locale));
  const blogLabel = locale === 'ar' ? 'المدونة' : 'Blog';
  const url = `${SITE_URL}/${locale}/blog/${slug}`;

  const jsonLd = {
    '@context': 'https://schema.org',
    '@graph': [
      breadcrumbLd(
        [
          { name: t('breadcrumb.home'), path: '' },
          { name: blogLabel, path: '/blog' },
          { name: title, path: `/blog/${slug}` },
        ],
        locale,
      ),
      {
        '@type': 'BlogPosting',
        '@id': `${url}#article`,
        mainEntityOfPage: url,
        inLanguage: locale,
        headline: title,
        description: c.meta_description ?? c.excerpt ?? '',
        datePublished: post.created_at,
        dateModified: post.updated_at,
        // The same two entities the home and about pages describe.
        author: { ...FOUNDER, url: `${SITE_URL}/${locale}/about` },
        publisher: BRAND,
        about: { '@id': BUSINESS_ID },
        url,
        image: c.cover_image ?? `${SITE_URL}${OG_IMAGE.url}`,
        ...(c.tags && c.tags.length > 0 ? { keywords: c.tags.join(', ') } : {}),
      },
    ],
  };

  return (
    <>
      <script
        type="application/ld+json"
        dangerouslySetInnerHTML={{ __html: JSON.stringify(jsonLd) }}
      />

      <div className="max-w-3xl mx-auto px-4 py-12">
        <Breadcrumb
          items={[
            { label: t('breadcrumb.home'), href: `/${locale}` },
            { label: blogLabel, href: `/${locale}/blog` },
            { label: title },
          ]}
        />

        <article>
          {/* Meta */}
          <header className="mb-8">
            <p className="font-body text-[11px] uppercase tracking-widest text-secondary mb-4">
              <time dateTime={post.created_at}>{formatDate(post.created_at, locale)}</time>
              {' · '}
              <Link href={`/${locale}/about`} className="hover:text-primary transition-colors">
                {withFallback(t, 'blog.byline', 'By Fatema Abbasi')}
              </Link>
            </p>
            <h1 className="font-display text-3xl sm:text-4xl text-primary leading-snug mb-4">
              {title}
            </h1>
            {c.excerpt && (
              <p className="font-body text-base text-gray-500 leading-relaxed border-s-2 border-secondary ps-4">
                {c.excerpt}
              </p>
            )}
            {c.tags && c.tags.length > 0 && (
              <div className="flex flex-wrap gap-2 mt-5">
                {c.tags.map((tag) => (
                  <span
                    key={tag}
                    className="font-body text-[10px] uppercase tracking-widest border border-secondary/50 text-secondary px-2 py-0.5"
                  >
                    {tag}
                  </span>
                ))}
              </div>
            )}
            <div className="h-px bg-secondary/40 mt-6" />
          </header>

          {/* Body */}
          {c.body && <BlogBody body={c.body} locale={locale} />}
        </article>

        {/* Back link */}
        <div className="mt-12 pt-8 border-t border-gray-100">
          <Link
            href={`/${locale}/blog`}
            className="font-body text-xs uppercase tracking-widest text-primary hover:underline inline-flex items-center gap-1"
          >
            <span aria-hidden="true" className="inline-block rtl:rotate-180">←</span>{' '}
            {withFallback(t, 'blog.back', 'Back to Journal')}
          </Link>
        </div>
      </div>
    </>
  );
}
