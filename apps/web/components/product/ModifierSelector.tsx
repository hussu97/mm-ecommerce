'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { analytics } from '@/lib/analytics';
import { useTranslation } from '@/lib/i18n/TranslationProvider';
import { localizedField } from '@/lib/i18n/entity';
import { isModifierPriced } from '@/lib/pricing';
import { formatPrice } from '@/lib/utils';
import type { Product, ProductModifier } from '@/lib/types';

export interface SelectedOption {
  modifier_id: string;
  option_id: string;
}

interface Props {
  product: Product;
  onChange: (options: SelectedOption[], totalPrice: number, isValid: boolean) => void;
}

/**
 * A group the customer has no real decision to make in: exactly one pick from a
 * required list. Preselecting it means the page opens with a live price and an
 * enabled Add to Cart instead of a greyed-out "Select required options".
 */
function isForcedSingleChoice(pm: ProductModifier): boolean {
  return pm.minimum_options === 1 && pm.maximum_options === 1;
}

/**
 * Sold out for this shopper: every kitchen that could serve them has it marked
 * out. Shown, but never selectable — checkout would refuse the line anyway, and
 * finding that out at the payment step is the worse place to learn it.
 */
export function isSoldOut(option: { is_available?: boolean }): boolean {
  return option.is_available === false;
}

/**
 * Whether a conditional group is on offer: it is shown only while the option
 * that unlocks it is picked (the Christmas sleeve, only with "9 Pieces"). The
 * server refuses a pick from a locked group, so this must agree with
 * `modifier_rules.resolve_links`.
 */
export function isUnlocked(pm: ProductModifier, sel: SelectedOption[]): boolean {
  return !pm.requires_option_id || sel.some(s => s.option_id === pm.requires_option_id);
}

/**
 * Drop picks from groups that are no longer unlocked — choosing "3 Pieces"
 * after a sleeve takes the sleeve off rather than leaving a hidden pick the
 * basket would refuse. Repeated until stable so a chain of conditions unwinds.
 */
export function pruneLocked(groups: ProductModifier[], sel: SelectedOption[]): SelectedOption[] {
  let current = sel;
  for (;;) {
    const locked = new Set(
      groups.filter(pm => !isUnlocked(pm, current)).map(pm => pm.modifier_id),
    );
    const next = current.filter(s => !locked.has(s.modifier_id));
    if (next.length === current.length) return current;
    current = next;
  }
}

function ModifierGroup({
  pm,
  selected,
  onSelect,
  onIncrement,
  onDecrement,
  absolutePrices,
  t,
  locale,
}: {
  pm: ProductModifier;
  selected: SelectedOption[];
  onSelect: (modifierId: string, optionId: string, checked: boolean) => void;
  onIncrement: (modifierId: string, optionId: string) => void;
  onDecrement: (modifierId: string, optionId: string) => void;
  absolutePrices: boolean;
  t: (key: string, params?: Record<string, string | number>) => string;
  locale: string;
}) {
  const activeOptions = pm.modifier.options.filter(o => o.is_active);
  const selectedForThis = selected.filter(s => s.modifier_id === pm.modifier_id);
  const isSingle = pm.maximum_options === 1;
  // Agrees with the server's `effective_unique`: a pick-one group cannot repeat.
  const effectiveUnique = pm.unique_options || pm.maximum_options <= 1;
  // An optional pick-one (a paid add-on) is a checkbox, not a radio: a ticked
  // radio cannot be unticked, so the customer could never take the add-on off.
  const inputType = isSingle && pm.minimum_options > 0 ? 'radio' : 'checkbox';

  const modifierName = localizedField(pm.modifier, 'name', pm.modifier.name, locale);

  let pickLabel: string;
  if (pm.minimum_options > 0) {
    if (pm.minimum_options === pm.maximum_options) {
      pickLabel = t('product.pick_exactly', { n: pm.minimum_options });
    } else {
      pickLabel = t('product.pick_range', { min: pm.minimum_options, max: pm.maximum_options });
    }
  } else if (pm.maximum_options === 1) {
    pickLabel = t('product.optional');
  } else {
    pickLabel = t('product.up_to', { n: pm.maximum_options });
  }

  const total = selectedForThis.length;
  const short = pm.minimum_options - total;

  // When the product has no base price the option price IS the price, so a
  // "+" turns "From 40.00 AED" into something that reads like 80. That is true
  // only of the groups that make up the price: an optional add-on (a +10
  // sleeve on a 9-piece box) is always a surcharge.
  const priceLabel = (price: number) =>
    `${absolutePrices && pm.minimum_options > 0 ? '' : '+'}${formatPrice(price, locale)}`;

  return (
    <div className="space-y-2">
      <div className="flex items-baseline justify-between">
        <h4 className="text-xs font-body uppercase tracking-widest text-gray-600">{modifierName}</h4>
        <span
          className={`text-[11px] font-body ${short > 0 ? 'text-primary' : 'text-gray-400'}`}
        >
          {/*
            A box of three is easy to leave at two and hard to notice. The
            running count sits where the rule is stated rather than only
            surfacing as a disabled button with no explanation.
          */}
          {total > 0 ? `${total} / ${pm.maximum_options} — ${pickLabel}` : pickLabel}
        </span>
      </div>
      <div className="space-y-1.5">
        {activeOptions.map(opt => {
          const optionName = localizedField(opt, 'name', opt.name, locale);

          if (!effectiveUnique) {
            // Multi-qty stepper mode
            const qty = selectedForThis.filter(s => s.option_id === opt.id).length;
            const soldOut = isSoldOut(opt);
            return (
              <div
                key={opt.id}
                className={`flex items-center justify-between p-2.5 border transition-colors ${
                  qty > 0 ? 'border-primary bg-primary/5' : 'border-gray-200'
                } ${soldOut ? 'opacity-50' : ''}`}
              >
                <span className="text-sm font-body text-gray-700">
                  {optionName}
                  {soldOut && (
                    <span className="ms-2 text-[11px] uppercase tracking-wider text-gray-500">
                      {t('product.out_of_stock')}
                    </span>
                  )}
                </span>
                <div className="flex items-center gap-3">
                  {opt.price > 0 && (
                    <span className="text-xs font-body text-primary">{priceLabel(opt.price)}</span>
                  )}
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => onDecrement(pm.modifier_id, opt.id)}
                      disabled={qty === 0}
                      className="w-6 h-6 flex items-center justify-center border border-gray-300 text-gray-600 disabled:opacity-30 hover:border-primary hover:text-primary transition-colors"
                    >
                      −
                    </button>
                    <span className="w-5 text-center text-sm font-body text-gray-700">{qty}</span>
                    <button
                      type="button"
                      onClick={() => onIncrement(pm.modifier_id, opt.id)}
                      disabled={soldOut || total >= pm.maximum_options}
                      className="w-6 h-6 flex items-center justify-center border border-gray-300 text-gray-600 disabled:opacity-30 hover:border-primary hover:text-primary transition-colors"
                    >
                      +
                    </button>
                  </div>
                </div>
              </div>
            );
          }

          // Unique mode: existing radio / checkbox UI
          const isSelected = selectedForThis.some(s => s.option_id === opt.id);
          const soldOut = isSoldOut(opt);
          return (
            <label
              key={opt.id}
              className={`flex items-center justify-between p-2.5 border transition-colors ${
                soldOut
                  ? 'border-gray-200 opacity-50 cursor-not-allowed'
                  : isSelected
                    ? 'border-primary bg-primary/5 cursor-pointer'
                    : 'border-gray-200 hover:border-gray-300 cursor-pointer'
              }`}
            >
              <div className="flex items-center gap-2.5">
                <input
                  type={inputType}
                  name={inputType === 'radio' ? `mod-${pm.modifier_id}` : undefined}
                  checked={isSelected}
                  disabled={soldOut}
                  onChange={e => onSelect(pm.modifier_id, opt.id, e.target.checked)}
                  aria-label={`${optionName}${opt.price > 0 ? ` — ${priceLabel(opt.price)}` : ''}${soldOut ? ` — ${t('product.out_of_stock')}` : ''}`}
                  className="accent-primary"
                />
                <span className="text-sm font-body text-gray-700">{optionName}</span>
                {soldOut && (
                  <span className="text-[11px] font-body uppercase tracking-wider text-gray-500">
                    {t('product.out_of_stock')}
                  </span>
                )}
              </div>
              {opt.price > 0 && (
                <span className="text-xs font-body text-primary">{priceLabel(opt.price)}</span>
              )}
            </label>
          );
        })}
      </div>
    </div>
  );
}

export function ModifierSelector({ product, onChange }: Props) {
  const { t, locale } = useTranslation();

  // Memoised because `recordPick` closes over it: the `?? []` produces a fresh
  // array on every render, which would rebuild the callback on every render too.
  const productModifiers = useMemo(
    () => product.product_modifiers ?? [],
    [product.product_modifiers],
  );
  const absolutePrices = isModifierPriced(product);

  // Open with the cheapest option already chosen for any group that only ever
  // allows one answer. The customer can still change it, but they are no longer
  // made to click twice — and never meets a disabled Add to Cart button.
  const [selected, setSelectedRaw] = useState<SelectedOption[]>(() =>
    productModifiers.flatMap((pm) => {
      if (!isForcedSingleChoice(pm)) return [];
      const active = pm.modifier.options
        .filter((o) => o.is_active && !isSoldOut(o))
        .sort((a, b) => Number(a.price) - Number(b.price) || a.display_order - b.display_order);
      const cheapest = active[0];
      return cheapest ? [{ modifier_id: pm.modifier_id, option_id: cheapest.id }] : [];
    }),
  );
  // Every change goes through `pruneLocked`, so a pick never outlives the
  // option that unlocked its group.
  const setSelected = useCallback(
    (update: (prev: SelectedOption[]) => SelectedOption[]) =>
      setSelectedRaw(prev => pruneLocked(productModifiers, update(prev))),
    [productModifiers],
  );

  // Compute validity and total price.
  //
  // This has to agree with `modifier_rules.resolve` on the server, which is
  // what the basket is actually charged. It previously ignored `free_options`
  // and quoted a price the cart then contradicted.
  function compute(sel: SelectedOption[]) {
    let valid = true;
    let optionsPrice = 0;

    for (const pm of productModifiers) {
      // A locked group asks nothing and costs nothing (`pruneLocked` has
      // already dropped any pick from it).
      if (!isUnlocked(pm, sel)) continue;
      const chosen = sel.filter(s => s.modifier_id === pm.modifier_id);
      if (chosen.length < pm.minimum_options || chosen.length > pm.maximum_options) {
        valid = false;
      }

      // The free allowance is spent in the order the options are laid out, so
      // which picks are free never depends on the order they were tapped in.
      const priced = chosen
        .map(s => pm.modifier.options.find(o => o.id === s.option_id))
        .filter((o): o is NonNullable<typeof o> => Boolean(o))
        .sort((a, b) => a.display_order - b.display_order);
      const free = Math.max(pm.free_options ?? 0, 0);
      priced.forEach((opt, index) => {
        if (index >= free) optionsPrice += Number(opt.price);
      });
    }

    const totalPrice = Number(product.base_price) + optionsPrice;
    return { valid, totalPrice };
  }

  useEffect(() => {
    const { valid, totalPrice } = compute(selected);
    onChange(selected, totalPrice, valid);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected]);

  /**
   * Record a pick, in the untranslated names.
   *
   * Deliberately not fired for the preselected cheapest option, and not for
   * clearing one: what is being counted is a decision a customer made, and a
   * default nobody touched is not one. English names throughout so an Arabic
   * session and an English session land on the same row — the dashboard is read
   * by one team, and two spellings of "Box of 6" is two products that do not
   * add up.
   */
  const recordPick = useCallback(
    (modifierId: string, optionId: string) => {
      const pm = productModifiers.find(p => p.modifier_id === modifierId);
      const option = pm?.modifier.options.find(o => o.id === optionId);
      if (!pm || !option) return;
      analytics.modifierSelected({
        product_name: product.name,
        group_name: pm.modifier.name,
        option_name: option.name,
        price_delta: Number(option.price),
      });
    },
    [productModifiers, product.name],
  );

  const isOptionSoldOut = (modifierId: string, optionId: string) => {
    const option = productModifiers
      .find(p => p.modifier_id === modifierId)
      ?.modifier.options.find(o => o.id === optionId);
    return option ? isSoldOut(option) : false;
  };

  const handleSelect = (modifierId: string, optionId: string, checked: boolean) => {
    if (checked && isOptionSoldOut(modifierId, optionId)) return;
    // Same reasoning as `handleIncrement`: only a tick that will actually stick
    // counts, and the decision is made out here so the updater stays pure.
    if (checked) {
      const group = productModifiers.find(p => p.modifier_id === modifierId);
      const atMax =
        group !== undefined &&
        group.maximum_options > 1 &&
        selected.filter(s => s.modifier_id === modifierId).length >= group.maximum_options;
      if (!atMax) recordPick(modifierId, optionId);
    }
    setSelected(prev => {
      const pm = productModifiers.find(p => p.modifier_id === modifierId);
      const isSingle = pm ? pm.maximum_options === 1 : false;

      if (isSingle) {
        // Replace any selection for this modifier
        const without = prev.filter(s => s.modifier_id !== modifierId);
        return checked ? [...without, { modifier_id: modifierId, option_id: optionId }] : without;
      } else {
        if (checked) {
          // Check max constraint
          const current = prev.filter(s => s.modifier_id === modifierId);
          if (pm && current.length >= pm.maximum_options) return prev;
          return [...prev, { modifier_id: modifierId, option_id: optionId }];
        } else {
          return prev.filter(s => !(s.modifier_id === modifierId && s.option_id === optionId));
        }
      }
    });
  };

  const handleIncrement = (modifierId: string, optionId: string) => {
    if (isOptionSoldOut(modifierId, optionId)) return;
    // A press that hits the group's ceiling changes nothing, so it is not a
    // pick. Checked out here rather than inside the updater: React may run an
    // updater more than once, and an event fired from inside one is an event
    // sent twice.
    const pm = productModifiers.find(p => p.modifier_id === modifierId);
    if (pm && selected.filter(s => s.modifier_id === modifierId).length >= pm.maximum_options) {
      return;
    }
    recordPick(modifierId, optionId);
    setSelected(prev => {
      const total = prev.filter(s => s.modifier_id === modifierId).length;
      if (pm && total >= pm.maximum_options) return prev;
      return [...prev, { modifier_id: modifierId, option_id: optionId }];
    });
  };

  const handleDecrement = (modifierId: string, optionId: string) => {
    setSelected(prev => {
      const idx = [...prev].reverse().findIndex(
        s => s.modifier_id === modifierId && s.option_id === optionId
      );
      if (idx === -1) return prev;
      const realIdx = prev.length - 1 - idx;
      return [...prev.slice(0, realIdx), ...prev.slice(realIdx + 1)];
    });
  };

  return (
    <div className="space-y-5">
      {productModifiers.filter(pm => isUnlocked(pm, selected)).map(pm => (
        <ModifierGroup
          key={pm.id}
          pm={pm}
          selected={selected}
          onSelect={handleSelect}
          onIncrement={handleIncrement}
          onDecrement={handleDecrement}
          absolutePrices={absolutePrices}
          t={t}
          locale={locale}
        />
      ))}
    </div>
  );
}
