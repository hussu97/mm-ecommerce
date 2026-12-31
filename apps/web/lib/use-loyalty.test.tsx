import { renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  program: vi.fn(), status: vi.fn(), addresses: vi.fn(),
}));
vi.mock('@/lib/api-client', () => ({ loyaltyApi: { program: mocks.program, status: mocks.status } }));
vi.mock('@/lib/guest-addresses', () => ({ guestAddresses: { list: mocks.addresses } }));

import { useLoyalty } from './use-loyalty';

const PROGRAM = { orders_required: 4, reward_amount: 20, starts_on: '2026-12-31' };
const STATUS = { completed: 2 };

describe('useLoyalty', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    sessionStorage.clear();
    mocks.program.mockResolvedValue(PROGRAM);
    mocks.status.mockResolvedValue(STATUS);
    mocks.addresses.mockReturnValue([]);
  });

  it('asks with the number on the saved address, and the typed one before it', async () => {
    mocks.addresses.mockReturnValue([
      { phone: '+971500000001', is_default: false }, { phone: '+971500000002', is_default: true },
    ]);
    const { result, unmount } = renderHook(() => useLoyalty({ subtotal: 80, promoApplied: false }));
    await waitFor(() => expect(result.current).toEqual({ program: PROGRAM, status: STATUS }));
    expect(mocks.status).toHaveBeenLastCalledWith({
      phone: '+971500000002', order_subtotal: 80, promo_applied: false,
    });
    unmount();

    sessionStorage.setItem('mm_checkout', JSON.stringify({ phone: ' +971500000003 ' }));
    renderHook(() => useLoyalty({ subtotal: 80, promoApplied: true }));
    await waitFor(() => expect(mocks.status).toHaveBeenLastCalledWith({
      phone: '+971500000003', order_subtotal: 80, promo_applied: true,
    }));
  });

  it('leaves an unknown shopper to the server', async () => {
    renderHook(() => useLoyalty({ subtotal: 80, promoApplied: false }));
    await waitFor(() => expect(mocks.status).toHaveBeenCalledWith(
      expect.objectContaining({ phone: null }),
    ));
  });

  it('says nothing while no programme runs, or before there is a basket', async () => {
    mocks.program.mockResolvedValue(null);
    const { result } = renderHook(() => useLoyalty({ subtotal: 80, promoApplied: false }));
    await waitFor(() => expect(mocks.program).toHaveBeenCalled());
    expect(result.current).toBeNull();
    mocks.program.mockClear();
    renderHook(() => useLoyalty({ subtotal: 0, promoApplied: false }));
    expect(mocks.program).not.toHaveBeenCalled();
  });
});
