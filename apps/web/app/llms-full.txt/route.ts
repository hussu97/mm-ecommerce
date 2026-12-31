import { NextResponse } from 'next/server';
import { loyaltyApi, RSC_API_BASE } from '@/lib/api-server';
import { FEED_TTL } from '@/lib/cache-policy';
import { stripInlineLinks } from '@/lib/inline-links';
import { loyaltyFaq, loyaltySentence } from '@/lib/loyalty';
import { getFeaturedPromo, offerSentence } from '@/lib/offer';
import type { BlogPost, BlogPostListResponse, Category, Product, ProductListResponse } from '@/lib/types';

const SITE_URL = process.env.NEXT_PUBLIC_SITE_URL ?? 'https://meltingmomentscakes.com';

export const revalidate = 3600;

interface FaqItem { question: string; answer: string }

export async function GET() {
  // Fetch categories, products, FAQ, and blog posts in parallel
  const [categories, allProducts, cmsFaq, blogPosts, promo, loyalty] = await Promise.all([
    fetchCategories(),
    fetchAllProducts(),
    fetchFaq(),
    fetchBlogPosts(),
    getFeaturedPromo(),
    loyaltyApi.program(),
  ]);
  // Off the row rather than written here, so this file cannot keep
  // advertising a campaign that has ended. See `lib/offer.ts`.
  const offers = [
    offerSentence(promo),
    loyalty && `${loyaltySentence(loyalty)} Terms: ${SITE_URL}/en/loyalty`,
  ].filter(Boolean);
  const loyaltyAnswer = loyalty && loyaltyFaq(loyalty);
  const faqItems = loyaltyAnswer
    ? [...cmsFaq, { ...loyaltyAnswer, answer: stripInlineLinks(loyaltyAnswer.answer) }]
    : cmsFaq;

  // Group products by category
  const categoryMap = new Map<string, { category: Category; products: Product[] }>();
  for (const cat of categories.filter(c => c.is_active)) {
    categoryMap.set(cat.id, { category: cat, products: [] });
  }
  for (const p of allProducts) {
    if (p.category_id && categoryMap.has(p.category_id)) {
      categoryMap.get(p.category_id)!.products.push(p);
    }
  }

  const sections: string[] = [];

  // Header
  sections.push(`# Melting Moments Cakes — Full Product Catalogue

> A bakery in Sharjah, UAE. Brownies, cookies, cookie melts, cakes and desserts, baked to order and delivered to all seven emirates. Run by Fatema Abbasi.
> Website: ${SITE_URL}
> WhatsApp: +971 50 368 7757
> Instagram: @meltingmomentscakes
> Location: Sharjah, UAE — delivers to every emirate

## Business Information

### Ordering
- Order online at ${SITE_URL}/en
- Order via WhatsApp: +971 50 368 7757
- No minimum order value
- 24–48 hours' notice is best. Large, custom or event orders need 5–7 days.

### Delivery
- Delivers to all seven emirates: Dubai, Sharjah, Ajman, Abu Dhabi, Al Ain, Fujairah, Ras Al Khaimah, Umm Al Quwain
- The fee depends on how far the address is from the Sharjah kitchen, and the checkout prices it from the pin:
  - Sharjah city: free, at any basket size, delivered in about an hour
  - Sharjah's Dubai-facing edge (Al Nahda, Al Rahmaniya): AED 20, free from AED 75, same day
  - Sharjah's east coast and interior (Al Dhaid, Kalba, Khor Fakkan): AED 80, free from AED 200, next day
  - Dubai: AED 20, free from AED 75, same day
  - Ajman city: AED 10, free from AED 75, same day
  - Umm Al Quwain city: AED 30, free from AED 75
  - Ras Al Khaimah city: AED 50, free from AED 100
  - Abu Dhabi, Al Ain, Fujairah and the far areas: AED 80, free from AED 200, next day
- Orders of AED 35 or less carry a AED 15 small-order fee. It disappears above AED 35 and never applies to pickup.
- Store pickup from Sharjah is free

${offers.length ? `### Offers\n${offers.map((o) => `- ${o}`).join('\n')}\n\n` : ''}### Payment Methods
- Card online: Visa, Mastercard, Apple Pay
- Cash is accepted on pickup orders only. There is no cash on delivery.
- Tabby and Tamara (buy now, pay later) are not live yet

### Business Hours
- Monday to Saturday: 8:00 AM – 11:30 PM
- Sunday: 3:00 PM – 11:30 PM

### Dietary
- Everything is halal. No alcohol-based flavourings.
- There is an eggless range.
- Baked in one kitchen that also handles nuts, dairy, eggs and gluten — an allergen-free environment cannot be guaranteed.

### Returns & Refunds
- All sales are final — no returns or refunds on perishable baked goods
- If you receive a damaged or incorrect order, contact us within 24 hours via WhatsApp

### Pricing
- Price range: AED 15 – AED 200
- Currency: UAE Dirhams (AED)
- Prices shown include VAT`);

  // Products by category
  for (const { category, products } of categoryMap.values()) {
    if (products.length === 0) continue;
    sections.push(`\n## ${category.name}\n`);
    if (category.description) sections.push(category.description);
    sections.push('');
    for (const p of products) {
      let line = `### ${p.name}\n`;
      line += `- Price: AED ${Number(p.base_price).toFixed(2)}\n`;
      if (p.calories) line += `- Calories: ${p.calories} cal\n`;
      if (p.sku) line += `- SKU: ${p.sku}\n`;
      if (p.description) line += `- Description: ${p.description}\n`;
      line += `- URL: ${SITE_URL}/en/${category.slug}/${p.slug}`;
      sections.push(line);
    }
  }

  // FAQ
  if (faqItems.length > 0) {
    sections.push('\n## Frequently Asked Questions\n');
    for (const { question, answer } of faqItems) {
      sections.push(`**Q: ${question}**\nA: ${answer}\n`);
    }
  }

  // Blog posts
  if (blogPosts.length > 0) {
    sections.push('\n## Blog — Recent Articles\n');
    for (const post of blogPosts) {
      const c = post.content;
      let entry = `### ${c.title ?? post.slug}\n`;
      if (c.excerpt) entry += `${c.excerpt}\n`;
      entry += `- URL: ${SITE_URL}/en/blog/${post.slug}`;
      if (c.tags && c.tags.length > 0) entry += `\n- Tags: ${c.tags.join(', ')}`;
      sections.push(entry);
    }
  }

  return new NextResponse(sections.join('\n'), {
    headers: { 'Content-Type': 'text/plain; charset=utf-8' },
  });
}

async function fetchCategories(): Promise<Category[]> {
  try {
    const res = await fetch(`${RSC_API_BASE}/categories`, {
      next: { revalidate: FEED_TTL },
      signal: AbortSignal.timeout(5000),
    });
    if (!res.ok) return [];
    return res.json();
  } catch {
    return [];
  }
}

async function fetchAllProducts(): Promise<Product[]> {
  const all: Product[] = [];
  let page = 1;
  let hasMore = true;
  try {
    while (hasMore) {
      const res = await fetch(
        `${RSC_API_BASE}/products?per_page=100&page=${page}&is_active=true`,
        { next: { revalidate: FEED_TTL }, signal: AbortSignal.timeout(5000) },
      );
      if (!res.ok) break;
      const data: ProductListResponse = await res.json();
      all.push(...data.items);
      hasMore = page < data.pages;
      page++;
    }
  } catch {
    // return what we have
  }
  return all;
}

async function fetchBlogPosts(): Promise<BlogPost[]> {
  try {
    const res = await fetch(`${RSC_API_BASE}/blog/public?locale=en&per_page=50`, {
      next: { revalidate: FEED_TTL },
      signal: AbortSignal.timeout(5000),
    });
    if (!res.ok) return [];
    const data: BlogPostListResponse = await res.json();
    return data.items;
  } catch {
    return [];
  }
}

async function fetchFaq(): Promise<FaqItem[]> {
  try {
    const res = await fetch(`${RSC_API_BASE}/cms/public/faq?locale=en`, {
      next: { revalidate: FEED_TTL },
      signal: AbortSignal.timeout(5000),
    });
    if (!res.ok) return [];
    const data = await res.json();
    return (data.content?.items as FaqItem[]) ?? [];
  } catch {
    return [];
  }
}
