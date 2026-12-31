import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({ settings: vi.fn(), update: vi.fn(), success: vi.fn() }));
vi.mock('@/lib/api', () => ({ loyaltyApi: { settings: mocks.settings, update: mocks.update } }));
vi.mock('@/components/ui/feedback', () => ({ useToast: () => ({ success: mocks.success }) }));

import { LoyaltySettings } from './LoyaltySettings';

const ROW = { is_active: true, orders_required: 4, reward_amount: 20, starts_on: '2026-12-31' };

describe('LoyaltySettings', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.settings.mockResolvedValue(ROW);
  });

  it('shows the live terms, and saves every one of them', async () => {
    mocks.update.mockImplementation(async (data: object) => ({ ...ROW, ...data }));
    render(<LoyaltySettings />);
    expect(await screen.findByText('every 4 orders')).toBeInTheDocument();
    expect(screen.getByText('Active')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Edit' }));
    fireEvent.change(screen.getByLabelText('Reward every N orders'), { target: { value: '5' } });
    fireEvent.change(screen.getByLabelText('Reward (AED)'), { target: { value: '25.5' } });
    fireEvent.change(screen.getByLabelText('Count orders from'), { target: { value: '2027-01-01' } });
    fireEvent.click(screen.getByRole('checkbox'));
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(mocks.update).toHaveBeenCalledWith({
      is_active: false, orders_required: 5, reward_amount: 25.5, starts_on: '2027-01-01',
    }));
    expect(await screen.findByText('Paused')).toBeInTheDocument();
    expect(screen.getByText('every 5 orders')).toBeInTheDocument();
  });

  it('keeps what was typed when the server refuses it', async () => {
    mocks.update.mockRejectedValue(new Error('Input should be less than or equal to 50'));
    render(<LoyaltySettings />);
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }));
    fireEvent.change(screen.getByLabelText('Reward (AED)'), { target: { value: '30' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText(/less than or equal to 50/)).toBeInTheDocument();
    expect(screen.getByLabelText('Reward (AED)')).toHaveValue(30);
  });
});
