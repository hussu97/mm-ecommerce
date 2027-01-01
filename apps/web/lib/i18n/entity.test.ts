import { expect, it } from 'vitest';

import { localizedField } from './entity';

it("spells a product's name for the website without touching the name orders match on", () => {
  const product = {
    name: 'Lemon Rasberry Cake Slice',
    translations: { en: { name: 'Lemon Raspberry Cake Slice' }, ar: { name: 'كعكة' } },
  };
  expect(localizedField(product, 'name', product.name, 'en')).toBe('Lemon Raspberry Cake Slice');
  expect(localizedField(product, 'name', product.name, 'ar')).toBe('كعكة');
});

it('falls back to the column when there is no translation', () => {
  expect(localizedField({ translations: {} }, 'name', 'Brookies', 'en')).toBe('Brookies');
  expect(localizedField({}, 'name', 'Brookies', 'ar')).toBe('Brookies');
});
