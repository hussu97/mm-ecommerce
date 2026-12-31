'use client';

import { useCallback, useEffect, useState } from 'react';
import type { Schemas } from '@mm/types';
import { loyaltyApi } from '@/lib/api';
import { Badge, Button, Input, LoadError, Spinner } from '@/components/ui';
import { useToast } from '@/components/ui/feedback';
import { formatCurrency } from '@/lib/utils';

type Settings = Schemas['LoyaltySettingsResponse'];

interface FormState {
  isActive: boolean;
  ordersRequired: string;
  rewardAmount: string;
  startsOn: string;
}

const formFrom = (s: Settings): FormState => ({
  isActive: s.is_active,
  ordersRequired: String(s.orders_required),
  rewardAmount: String(Number(s.reward_amount)),
  startsOn: s.starts_on,
});

/**
 * The website loyalty programme's terms.
 *
 * Saving changes the discount, the homepage strip, the basket and checkout
 * cards, the emails, the terms page and the structured data together: they all
 * read this one row.
 */
export function LoyaltySettings() {
  const toast = useToast();
  const [settings, setSettings] = useState<Settings | null>(null);
  const [form, setForm] = useState<FormState | null>(null);
  const [loadError, setLoadError] = useState('');
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    setLoadError('');
    try {
      setSettings(await loyaltyApi.settings());
    } catch (err) {
      setLoadError((err as Error).message || 'Could not load the loyalty settings.');
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  const patch = (partial: Partial<FormState>) => setForm(f => (f ? { ...f, ...partial } : f));

  async function save(e: React.FormEvent) {
    e.preventDefault();
    if (!form) return;
    setSaving(true);
    setError('');
    try {
      setSettings(await loyaltyApi.update({
        is_active: form.isActive,
        orders_required: Number(form.ordersRequired),
        reward_amount: Number(form.rewardAmount),
        starts_on: form.startsOn,
      }));
      setForm(null);
      toast.success('Loyalty programme saved. The website updates within seconds.');
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="bg-white border border-gray-200 p-5 mb-8">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h2 className="font-display text-base text-gray-800 flex items-center gap-2">
            Loyalty programme
            {settings && (
              <Badge variant={settings.is_active ? 'success' : 'neutral'}>
                {settings.is_active ? 'Active' : 'Paused'}
              </Badge>
            )}
          </h2>
          <p className="text-xs text-gray-400 font-body mt-0.5">
            Website orders only, counted by phone number. Never combined with a coupon code.
          </p>
        </div>
        {settings && !form && (
          <Button variant="secondary" size="sm" onClick={() => setForm(formFrom(settings))}>
            Edit
          </Button>
        )}
      </div>

      <LoadError message={loadError} onRetry={() => void load()} />

      {!settings && !loadError && (
        <div className="flex justify-center py-6"><Spinner /></div>
      )}

      {settings && !form && (
        <dl className="mt-4 flex flex-wrap gap-x-10 gap-y-3 font-body">
          {[
            ['Reward on', `every ${settings.orders_required} orders`],
            ['Off the items', formatCurrency(settings.reward_amount)],
            ['Counting since', settings.starts_on],
          ].map(([label, value]) => (
            <div key={label}>
              <dt className="text-[10px] uppercase tracking-widest text-gray-400">{label}</dt>
              <dd className="mt-0.5 text-sm text-gray-800">{value}</dd>
            </div>
          ))}
        </dl>
      )}

      {form && (
        <form onSubmit={save} className="mt-4">
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
            <Input
              label="Reward every N orders"
              type="number"
              min="2"
              max="50"
              step="1"
              required
              value={form.ordersRequired}
              onChange={e => patch({ ordersRequired: e.target.value })}
              helper="4 means the 4th, 8th, 12th…"
            />
            <Input
              label="Reward (AED)"
              type="number"
              min="0.01"
              max="1000"
              step="any"
              required
              value={form.rewardAmount}
              onChange={e => patch({ rewardAmount: e.target.value })}
              helper="Off the items, never off a fee."
            />
            <Input
              label="Count orders from"
              type="date"
              required
              value={form.startsOn}
              onChange={e => patch({ startsOn: e.target.value })}
              helper="Moving it re-counts everybody."
            />
          </div>
          <label className="mt-4 flex items-start gap-2 cursor-pointer">
            <input
              type="checkbox"
              className="mt-0.5 accent-primary"
              checked={form.isActive}
              onChange={e => patch({ isActive: e.target.checked })}
            />
            <span>
              <span className="block font-body text-sm text-gray-800">Active</span>
              <span className="block font-body text-xs text-gray-500">
                Paused hides it on the website and gives no rewards. Orders placed meanwhile
                still count if you switch it back on.
              </span>
            </span>
          </label>
          {error && <p className="text-xs text-red-500 mt-3">{error}</p>}
          <div className="flex gap-2 mt-4">
            <Button type="submit" loading={saving}>Save</Button>
            <Button type="button" variant="ghost" onClick={() => { setForm(null); setError(''); }}>
              Cancel
            </Button>
          </div>
        </form>
      )}
    </section>
  );
}
