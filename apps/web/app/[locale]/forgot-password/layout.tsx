import type { Metadata } from 'next';

/**
 * Crawled and then refused, like the basket: see `cart/layout.tsx`. The page is a
 * client component and cannot export metadata, so without this it was indexable
 * under the home page's own title and description.
 */
export const metadata: Metadata = {
  robots: { index: false, follow: false },
};

export default function ForgotPasswordLayout({ children }: { children: React.ReactNode }) {
  return children;
}
