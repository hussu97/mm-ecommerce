import type { Schemas } from '@mm/types';

/**
 * A branch's week, in words and as structured data.
 *
 * Read off the branch's own schedule, which is what the register and the
 * delivery apps trade on. The typed copies had the late opening on Sunday; it is
 * Friday, so Google was told the shop was shut on a Sunday morning it was open
 * and open on a Friday morning it was not.
 */

export type OpeningHours = Schemas['OpeningHoursResponse'];

type Lang = 'en' | 'ar';

/** 0=Sunday, as the API sends it. */
const DAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const DAYS_AR = ['الأحد', 'الاثنين', 'الثلاثاء', 'الأربعاء', 'الخميس', 'الجمعة', 'السبت'];

/** "15:00" → "3:00 PM" / "3:00 مساءً". */
function clock(time: string, lang: Lang): string {
  const [h, m] = time.split(':').map(Number);
  const suffix = lang === 'ar' ? (h < 12 ? 'صباحاً' : 'مساءً') : h < 12 ? 'AM' : 'PM';
  return `${h % 12 || 12}:${String(m).padStart(2, '0')} ${suffix}`;
}

/** Consecutive days trading the same hours, the longest run first. */
function runs(week: OpeningHours[]): { days: number[]; window: OpeningHours | null }[] {
  const byDay = DAYS.map((_, d) => week.find((w) => w.weekday === d) ?? null);
  const key = (d: number) => {
    const w = byDay[(d + 7) % 7];
    return w ? `${w.opens}-${w.closes}` : 'closed';
  };
  // Start where the hours change, so a run over the weekend is not cut in two.
  const start = Math.max(0, DAYS.findIndex((_, d) => key(d) !== key(d - 1)));
  const out: { days: number[]; window: OpeningHours | null }[] = [];
  for (let i = 0; i < 7; i++) {
    const day = (start + i) % 7;
    const last = out.at(-1);
    if (last && key(day) === key(day - 1)) last.days.push(day);
    else out.push({ days: [day], window: byDay[day] });
  }
  return out.sort((a, b) => b.days.length - a.days.length);
}

/** ["Saturday to Thursday: 8:00 AM – 11:30 PM", "Friday: 3:00 PM – 11:30 PM"] */
export function hoursLines(week: OpeningHours[] | undefined, lang: Lang = 'en'): string[] {
  if (!week?.length) return [];
  const names = lang === 'ar' ? DAYS_AR : DAYS;
  return runs(week).map(({ days, window }) => {
    const first = names[days[0]];
    const last = names[days[days.length - 1]];
    const label =
      days.length === 7
        ? lang === 'ar' ? 'يومياً' : 'Every day'
        : days.length === 1
          ? first
          : lang === 'ar' ? `${first} إلى ${last}` : `${first} to ${last}`;
    const hours = window
      ? `${clock(window.opens, lang)} – ${clock(window.closes, lang)}`
      : lang === 'ar' ? 'مغلق' : 'closed';
    return `${label}: ${hours}`;
  });
}

export function openingHoursLd(week: OpeningHours[] | undefined) {
  if (!week?.length) return undefined;
  return runs(week)
    .filter((r) => r.window)
    .map(({ days, window }) => ({
      '@type': 'OpeningHoursSpecification' as const,
      dayOfWeek: days.map((d) => DAYS[d]),
      opens: window!.opens,
      closes: window!.closes,
    }));
}
