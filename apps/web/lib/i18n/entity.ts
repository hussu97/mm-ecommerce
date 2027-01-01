type TranslatableEntity = {
  translations?: Record<string, Record<string, string>>;
};

/**
 * A field in the page's language, or `fallback` (the entity's own column).
 *
 * English reads its translation too, which is almost never there. It is for a
 * product whose `name` has to stay as the marketplaces list it, because their
 * orders are matched on it, and which the website should spell correctly.
 */
export function localizedField(
  entity: TranslatableEntity,
  field: string,
  fallback: string,
  locale: string
): string {
  return entity.translations?.[locale]?.[field] || fallback;
}
