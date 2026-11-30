import { describe, expect, it } from 'vitest';
import { isSoldOut } from './ModifierSelector';

describe('isSoldOut', () => {
  it('is sold out only when the API says the option is unavailable', () => {
    expect(isSoldOut({ is_available: false })).toBe(true);
    expect(isSoldOut({ is_available: true })).toBe(false);
    // Older payloads (and the admin) carry no flag: treat as available.
    expect(isSoldOut({})).toBe(false);
  });
});
