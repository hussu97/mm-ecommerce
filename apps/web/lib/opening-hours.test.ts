import { expect, it } from 'vitest';

import { hoursLines, openingHoursLd } from './opening-hours';

const day = (weekday: number, opens = '08:00', closes = '23:30') => ({ weekday, opens, closes });
/** The kitchen's real week: late opening on Friday (5), not Sunday (0). */
const KITCHEN = [0, 1, 2, 3, 4].map((d) => day(d)).concat(day(5, '15:00'), day(6));

it('reads a run of days across the weekend as one', () => {
  expect(hoursLines(KITCHEN)).toEqual([
    'Saturday to Thursday: 8:00 AM – 11:30 PM',
    'Friday: 3:00 PM – 11:30 PM',
  ]);
  expect(hoursLines(KITCHEN, 'ar')[1]).toBe('الجمعة: 3:00 مساءً – 11:30 مساءً');
});

it('puts the late opening on Friday in the structured data', () => {
  expect(openingHoursLd(KITCHEN)).toContainEqual(
    expect.objectContaining({ dayOfWeek: ['Friday'], opens: '15:00' }),
  );
});

it('says closed for a missing day, and leaves it out of the structured data', () => {
  const week = KITCHEN.filter((d) => d.weekday !== 5);
  expect(hoursLines(week)).toContain('Friday: closed');
  expect(openingHoursLd(week)!.flatMap((s) => s.dayOfWeek)).not.toContain('Friday');
});

it('handles one window all week, and no schedule', () => {
  expect(hoursLines([0, 1, 2, 3, 4, 5, 6].map((d) => day(d)))).toEqual([
    'Every day: 8:00 AM – 11:30 PM',
  ]);
  expect(hoursLines([])).toEqual([]);
  expect(openingHoursLd(undefined)).toBeUndefined();
});
