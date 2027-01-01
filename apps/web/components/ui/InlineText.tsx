import { Fragment } from 'react';
import Link from 'next/link';

import { parseInlineLinks } from '@/lib/inline-links';

/** `**bold**` and `*italic*`, which the blog copy has always been written with
 *  and the page used to print, asterisks and all. */
function emphasis(text: string) {
  return text.split(/(\*\*[^*\n]+\*\*|\*[^*\s][^*\n]*\*)/).map((part, i) => {
    if (i % 2 === 0) return part;
    return part.startsWith('**') ? (
      <strong key={i} className="font-semibold">{part.slice(2, -2)}</strong>
    ) : (
      <em key={i}>{part.slice(1, -1)}</em>
    );
  });
}

/** CMS copy with its `[label](/path)` links rendered and the rest as text: an
 *  FAQ answer, a paragraph of a blog post. Site paths get the page's locale. */
export function InlineText({ text, locale }: { text: string; locale: string }) {
  return (
    <>
      {parseInlineLinks(text).map((segment, i) =>
        segment.kind === 'text' ? (
          <Fragment key={i}>{emphasis(segment.text)}</Fragment>
        ) : segment.internal ? (
          <Link
            key={i}
            href={`/${locale}${segment.href}`}
            className="text-primary underline underline-offset-2 hover:opacity-80"
          >
            {segment.text}
          </Link>
        ) : (
          <a
            key={i}
            href={segment.href}
            target="_blank"
            rel="noopener noreferrer"
            className="text-primary underline underline-offset-2 hover:opacity-80"
          >
            {segment.text}
          </a>
        ),
      )}
    </>
  );
}
