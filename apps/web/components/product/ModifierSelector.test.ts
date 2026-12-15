import { describe, expect, it } from 'vitest';
import { isSoldOut, isUnlocked, pruneLocked } from './ModifierSelector';
import type { ProductModifier } from '@/lib/types';

describe('isSoldOut', () => {
  it('is sold out only when the API says the option is unavailable', () => {
    expect(isSoldOut({ is_available: false })).toBe(true);
    expect(isSoldOut({ is_available: true })).toBe(false);
    // Older payloads (and the admin) carry no flag: treat as available.
    expect(isSoldOut({})).toBe(false);
  });
});

function group(modifier_id: string, requires_option_id: string | null = null): ProductModifier {
  return {
    id: `pm-${modifier_id}`,
    modifier_id,
    modifier: { id: modifier_id, reference: modifier_id, name: modifier_id, is_active: true, options: [] },
    minimum_options: 0,
    maximum_options: 1,
    free_options: 0,
    unique_options: false,
    display_order: 0,
    requires_option_id,
  } as unknown as ProductModifier;
}

describe('conditional groups (sleeve only with 9 Pieces)', () => {
  const size = group('size');
  const sleeve = group('sleeve', 'opt-9');
  const nine = { modifier_id: 'size', option_id: 'opt-9' };
  const three = { modifier_id: 'size', option_id: 'opt-3' };
  const sleevePick = { modifier_id: 'sleeve', option_id: 'opt-sleeve' };

  it('offers an unconditional group always and a conditional one only once unlocked', () => {
    expect(isUnlocked(size, [])).toBe(true);
    expect(isUnlocked(sleeve, [three])).toBe(false);
    expect(isUnlocked(sleeve, [nine])).toBe(true);
  });

  it('keeps the sleeve with 9 Pieces and drops it when the size changes', () => {
    expect(pruneLocked([size, sleeve], [nine, sleevePick])).toEqual([nine, sleevePick]);
    expect(pruneLocked([size, sleeve], [three, sleevePick])).toEqual([three]);
  });

  it('unwinds a chain of conditions', () => {
    const ribbon = group('ribbon', 'opt-sleeve');
    const ribbonPick = { modifier_id: 'ribbon', option_id: 'opt-ribbon' };
    expect(pruneLocked([size, sleeve, ribbon], [three, sleevePick, ribbonPick])).toEqual([three]);
  });
});
