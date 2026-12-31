import { render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import en from '@/lib/i18n/seed/en.json';
import { interpolate } from '@/lib/i18n/interpolate';
import type { LoyaltyStatus } from '@/lib/loyalty';

const mocks = vi.hoisted(() => ({ shown: vi.fn() }));
vi.mock('@/lib/analytics', () => ({ analytics: { loyaltyCardShown: mocks.shown } }));
vi.mock('@/lib/i18n/TranslationProvider', () => ({
  useTranslation: () => ({
    locale: 'en',
    // The real strings, so what these read is what a customer reads.
    t: (key: string, params?: Record<string, string | number>) =>
      interpolate((en as Record<string, string>)[key] ?? key, params),
  }),
}));

import { LoyaltyCard } from './LoyaltyCard';

const PROGRAM = { orders_required: 4, reward_amount: 20, starts_on: '2026-12-31' };
const status = (over: Partial<LoyaltyStatus>): LoyaltyStatus => ({
  orders_required: 4, reward_amount: 20, completed: 2, orders_left: 2,
  reward_applied: false, reward_saved: false, discount_amount: 0, ...over,
});

describe('LoyaltyCard', () => {
  beforeEach(() => mocks.shown.mockClear());

  it('tells a stranger what the reward is and that there is nothing to join', () => {
    render(<LoyaltyCard program={PROGRAM} status={null} surface="cart" />);
    expect(screen.getByText('AED 20 off every 4th order')).toBeInTheDocument();
    expect(screen.getByText(/Nothing to join/)).toBeInTheDocument();
    expect(screen.queryByRole('progressbar')).toBeNull();
    expect(screen.getByRole('link')).toHaveAttribute('href', '/en/loyalty');
    expect(mocks.shown).toHaveBeenCalledWith({
      surface: 'cart', state: 'generic', completed: undefined,
    });
  });

  it('shows a known customer where this order takes them', () => {
    render(<LoyaltyCard program={PROGRAM} status={status({})} surface="checkout" />);
    const bar = screen.getByRole('progressbar', { name: 'Loyalty progress' });
    expect(bar).toHaveAttribute('aria-valuenow', '2');
    expect(bar).toHaveAttribute('aria-valuemax', '4');
    expect(bar.querySelectorAll('.bg-primary')).toHaveLength(2);
    expect(screen.getByText('2 of 4')).toBeInTheDocument();
    expect(
      screen.getByText("Place this order and you're 2 orders away from AED 20 off."),
    ).toBeInTheDocument();
  });

  it.each([
    ['cart', { completed: 3, orders_left: 1 }, 'Place this order and your next one gets AED 20 off.'],
    ['cart', { completed: 4, orders_left: 4, reward_applied: true, discount_amount: 15 },
      'Your reward is on this order. AED 15 off.'],
    ['cart', { completed: 4, orders_left: 1, reward_saved: true },
      "Your AED 20 reward is saved for your next order. It can't be used with a promo code."],
    ['confirmation', {}, '2 more orders until AED 20 off.'],
    ['confirmation', { completed: 3, orders_left: 1 }, 'Your next order gets AED 20 off.'],
    ['confirmation', { completed: 4, orders_left: 1, reward_saved: true }, 'Your next order gets AED 20 off.'],
    ['confirmation', { completed: 4, orders_left: 4, reward_applied: true, discount_amount: 20 },
      'Your reward took AED 20 off this order. 4 more orders until the next one.'],
    ['confirmation', { completed: 4, orders_left: 1, reward_applied: true, discount_amount: 20 },
      'Your reward took AED 20 off this order, and your next order gets AED 20 off too.'],
  ] as const)('%s %o', (surface, over, sentence) => {
    render(<LoyaltyCard status={status(over)} surface={surface} />);
    expect(screen.getByText(sentence)).toBeInTheDocument();
  });

  it('renders nothing with nothing to say', () => {
    const { container } = render(<LoyaltyCard surface="cart" />);
    expect(container).toBeEmptyDOMElement();
    expect(mocks.shown).not.toHaveBeenCalled();
  });
});
