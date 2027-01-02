/**
 * The files answer engines read, and the numbers they must not get wrong.
 */
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';

import { absoluteLinks, productEntry, shopSections, type ShopFacts } from './llms';
import type { Product } from './types';

const option = (name: string, price: number) => ({ id: name, name, price, is_active: true });
const product = (base_price: number, options: object[], extra: object = {}) =>
  ({
    name: 'Fudge Brownies',
    slug: 'fudge-brownies',
    base_price,
    description: 'Rich and chewy',
    is_stock_product: false,
    product_modifiers: options.length
      ? [{ minimum_options: 1, modifier: { name: 'Your Choice of Quantity', options } }]
      : [],
    ...extra,
  }) as unknown as Product;

describe('productEntry', () => {
  it('prices a product sold by size from its sizes, never "AED 0.00"', () => {
    const entry = productEntry(product(0, [option('3 pieces', 50), option('6 pieces', 95)]), 'brownies');

    expect(entry).toContain('Price: From AED 50.00');
    expect(entry).toContain('Your Choice of Quantity: 3 pieces (AED 50.00), 6 pieces (AED 95.00)');
    expect(entry).not.toContain('AED 0.00');
  });

  it('does not call a fixed price "from" because of an optional extra', () => {
    const boxed = product(135, [], {
      product_modifiers: [
        { minimum_options: 0, modifier: { name: 'Add a sleeve', options: [option('Sleeve', 10)] } },
      ],
    });
    expect(productEntry(boxed, 'mix-boxes')).toContain('Price: AED 135.00');
  });

  it('leaves out a price it does not have, and says when it is sold out', () => {
    const entry = productEntry(product(0, [], { is_available: false }), 'brownies');
    expect(entry).not.toContain('Price');
    expect(entry).toContain('sold out');
  });
});

const FACTS: ShopFacts = {
  details: {
    phone: '+971 50 000 0000',
    whatsapp: 'https://wa.me/971500000000',
    email: 'shop@example.com',
    pickupPoints: [],
    coverage: [],
  },
  smallOrderFee: null,
  offers: [],
};

describe('shopSections', () => {
  it('drops a section with nothing to say rather than printing an empty one', () => {
    expect(shopSections(FACTS)).not.toMatch(/## (Offers|Pickup)/);
    expect(shopSections(FACTS)).not.toContain('small-order');
  });

  it('carries the live phone number', () => {
    expect(shopSections(FACTS)).toContain('WhatsApp and phone: +971 50 000 0000');
  });
});

it('turns a site path in CMS copy into a URL', () => {
  expect(absoluteLinks('[contact us](/contact)')).toBe(
    '[contact us](https://meltingmomentscakes.com/en/contact)',
  );
});

/**
 * One phone number and one email, in one file. The number was typed into seven, and changing it in the
 * console changed the contact page and none of the others.
 */
it('has the shop phone and email in lib/business.ts and nowhere else', () => {
  const WEB = join(__dirname, '..');
  const files: string[] = [];
  const walk = (dir: string) => {
    for (const entry of readdirSync(dir)) {
      const full = join(dir, entry);
      if (statSync(full).isDirectory()) walk(full);
      else if (/\.tsx?$/.test(entry) && !/\.test\.tsx?$/.test(entry)) files.push(full);
    }
  };
  ['app', 'components', 'lib', 'hooks'].forEach((d) => walk(join(WEB, d)));

  const offenders = files
    .filter((f) => /wa\.me\/971|368 ?7757|554 ?3052|486 ?5186|@(gmail|hotmail)\.|hello@melting/.test(readFileSync(f, 'utf8')))
    .map((f) => f.slice(WEB.length + 1));
  expect(offenders).toEqual([join('lib', 'business.ts')]);
});
