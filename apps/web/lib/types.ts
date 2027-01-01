import type { Schemas } from '@mm/types';

// ─── Language ─────────────────────────────────────────────────────────────────

export interface Language {
  code: string;
  name: string;
  native_name: string;
  direction: 'ltr' | 'rtl';
  is_default: boolean;
  is_active: boolean;
  display_order: number;
}

// ─── Modifier ─────────────────────────────────────────────────────────────────

export interface ModifierOption {
  id: string;
  modifier_id: string;
  name: string;
  translations: Record<string, Record<string, string>>;
  sku: string;
  price: number;
  calories: number | null;
  is_active: boolean;
  display_order: number;
  /** False when no kitchen that can serve this shopper has it (API sets it on
   * shopper reads). Absent = available. */
  is_available?: boolean;
}

export interface Modifier {
  id: string;
  reference: string;
  name: string;
  translations: Record<string, Record<string, string>>;
  options: ModifierOption[];
}

export interface ProductModifier {
  id: string;
  modifier_id: string;
  modifier: Modifier;
  minimum_options: number;
  maximum_options: number;
  free_options: number;
  unique_options: boolean;
  display_order: number;
  /** Offer this group only while this option (another group's) is picked. */
  requires_option_id?: string | null;
}

// ─── Product ──────────────────────────────────────────────────────────────────

export interface Category {
  id: string;
  name: string;
  translations: Record<string, Record<string, string>>;
  slug: string;
  reference: string | null;
  description: string | null;
  image_url: string | null;
  display_order: number;
  is_active: boolean;
  product_count: number;
  /** ISO timestamp the API's CategoryResponse always sends; the sitemap reads it
   *  for `lastModified` (it used to carry its own inline category type just for
   *  this field — F-WEB-16). */
  updated_at: string;
}

export interface Product {
  id: string;
  category_id: string | null;
  name: string;
  slug: string;
  sku: string | null;
  description: string | null;
  translations: Record<string, Record<string, string>>;
  base_price: number;
  calories: number | null;
  preparation_time: number | null;
  is_sold_by_weight: boolean;
  is_stock_product: boolean;
  stock_quantity: number;
  image_urls: string[];
  is_active: boolean;
  /**
   * False when every kitchen that could serve the shopper is out of it. Only
   * the product page ever sees `false` — listings leave such products out — so
   * a tile can ignore it. Read it through `isSoldOut`, which also covers the
   * counted-stock case.
   */
  is_available?: boolean;
  /**
   * Merchandising badges the product flies — a subset of the known set
   * ("website_exclusive", "bestseller", "new", "limited"). Successor to the old
   * `is_featured` boolean: `bestseller` is what the homepage rail selects on.
   * See `resolveProductBadge` for which one shows when several are set.
   */
  labels: string[];
  display_order: number;
  /** Offered in the basket's add-on tray. */
  is_cart_addon?: boolean;
  /** What this product asks to have written on it, if anything. */
  personalisation_type?: 'handwritten_note' | null;
  personalisation_max_length?: number;
  created_at: string;
  updated_at: string;
  product_modifiers: ProductModifier[];
  category: Category | null;
}

export interface ProductListResponse {
  items: Product[];
  total: number;
  page: number;
  per_page: number;
  pages: number;
}

// ─── Cart ─────────────────────────────────────────────────────────────────────

export interface SelectedOptionSnapshot {
  modifier_id: string;
  modifier_name: string;
  modifier_translations?: Record<string, Record<string, string>>;
  option_id: string;
  option_name: string;
  option_translations?: Record<string, Record<string, string>>;
  option_price: number;
  /**
   * Counter dialect. `selected_options_snapshot` is written in two shapes: a
   * website order carries `option_name`/`option_price`, a counter/POS sale
   * carries `name`/`price` (see api services/option_snapshot.py). Readers must
   * fall back to these, or a counter order shows a blank modifier name.
   */
  name?: string;
  price?: number;
}

/**
 * What a product asks the customer to write on it.
 *
 * A union rather than a string because every member needs a label and a
 * placeholder in both languages before it can be rendered — an unrecognised
 * value has no copy and would draw an unlabelled box.
 */
export type PersonalisationType = 'handwritten_note';

export interface CartItem {
  id: string;
  cart_id: string;
  product_id: string;
  quantity: number;
  selected_options: SelectedOptionSnapshot[];
  created_at: string;
  product_name: string | null;
  product_image: string | null;
  product_translations?: Record<string, Record<string, string>>;
  unit_price: number | null;
  line_total: number | null;
  /** What the customer has typed so far, or null when they have not. */
  personalisation_note?: string | null;
  /**
   * The product's config, carried on the line so the basket can render the
   * field and its counter without fetching every product a second time.
   */
  personalisation_type?: PersonalisationType | null;
  personalisation_max_length?: number | null;
}

/**
 * Does this line still owe a message before it can be bought?
 *
 * One definition, because three places need the same answer and they must
 * agree: the field's own error, the checkout button's disabled state, and the
 * summary that explains why it is disabled. The server enforces the same rule
 * at order time — this only saves the customer a round trip to hear it.
 */
export function needsPersonalisation(item: CartItem): boolean {
  return Boolean(item.personalisation_type) && !item.personalisation_note?.trim();
}

export interface Cart {
  id: string;
  user_id: string | null;
  session_id: string | null;
  items: CartItem[];
  item_count: number;
  subtotal: number;
  /**
   * The promo code applied in the basket, if any — the code, never the
   * discount. The checkout reads it off the cart it fetches anyway and
   * re-validates, so a failed `sessionStorage` write no longer costs the
   * customer their discount.
   */
  promo_code: string | null;
}

// ─── Order ────────────────────────────────────────────────────────────────────

export type OrderStatus =
  | 'created'
  | 'confirmed'
  // Internal: the shop has been told to make it. The customer's own view stays
  // on "preparing" across both — see `fulfilment.stage`.
  | 'arrived_at_pos'
  | 'packed'
  | 'out_for_delivery'
  | 'delivered'
  // A rider reached the door and could not hand it over. Not settled: the
  // order is paid for and a second attempt is the usual answer.
  | 'undelivered'
  | 'cancelled'
  | 'payment_failed'
  | 'refunded'
  | 'disputed';

/**
 * A place a customer can collect from.
 *
 * Both locales ride on one object because the API does not guess which one to
 * serve — the same payload feeds an English page, an Arabic page and an email
 * with no locale at all.
 */
export interface PickupBranch {
  id: string;
  reference: string;
  name: string;
  name_ar: string | null;
  address: string | null;
  address_ar: string | null;
  city: string | null;
  city_ar: string | null;
  phone: string | null;
  latitude: number | null;
  longitude: number | null;
  /** Google Maps, built from the branch's own pin rather than its address text. */
  maps_url: string | null;
  /** Today's trading window, resolved from the branch's weekly schedule by the
   *  API. Null until a schedule is entered. */
  opening_from: string | null;
  opening_to: string | null;
  /** The whole week; a weekday missing from it is closed. Optional until the
   *  API that sends it is deployed: the two ship separately. */
  weekly_hours?: Schemas['PickupBranchResponse']['weekly_hours'];
}

/** Where an order is in the journey. See `fulfilment_service.Fulfilment`. */
export type FulfilmentStage =
  | 'preparing'
  | 'ready'
  | 'on_the_way'
  | 'collected'
  | 'delivered'
  | 'undelivered'
  | 'settled';

/**
 * How an order reaches its customer.
 *
 * Deliberately narrow: no courier name, no driver, no cost. The API keeps that
 * on a separate admin-only model, and this is the whole of what the storefront
 * is told.
 */
export interface Fulfilment {
  method: DeliveryMethod;
  stage: FulfilmentStage;
  /** When to expect it. Null when there is nothing honest to promise. */
  estimated_at: string | null;
  /**
   * `time` — an hour; `day` — a date only; `day_by` — a date bounded by an
   * hour ("before 10 PM"); `exact` — it already happened.
   *
   * `day_by` was missing here and from `formatMoment`, so it fell through to
   * the date-and-time branch and the storefront rendered "Wed 12 Aug, 10:00 PM"
   * — an appointment — where the email and the admin both said "before
   * 10:00 PM". The API has been sending it for as long as third-party zones
   * have existed.
   */
  precision: 'time' | 'day' | 'day_by' | 'exact' | null;
  /** The courier's live map, once a rider is actually carrying the order. */
  tracking_url: string | null;
  /** Whether a rider we hear back from carries this — decides what we promise. */
  courier_managed: boolean;
  packed_at: string | null;
  picked_up_at: string | null;
  delivered_at: string | null;
  /** The pickup branch. Null for delivery orders. */
  branch: PickupBranch | null;
}
export type DeliveryMethod = 'delivery' | 'pickup';

export interface OrderItem {
  id: string;
  product_id: string | null;
  product_name: string;
  product_sku: string;
  product_translations: Record<string, Record<string, string>>;
  quantity: number;
  base_price: number;
  options_price: number;
  unit_price: number;
  total_price: number;
  selected_options_snapshot: SelectedOptionSnapshot[];
}

export interface Order {
  id: string;
  order_number: string;
  user_id: string | null;
  email: string;
  delivery_method: DeliveryMethod;
  delivery_fee: number;
  /**
   * The small-basket surcharge this order was written with. Zero on pickup and
   * on anything above the threshold.
   *
   * Read rather than recomputed wherever an existing order is being shown — a
   * customer coming back to pay for one owes what it was priced at, not what
   * today's settings would charge.
   */
  low_order_fee?: number;
  subtotal: number;
  discount_amount: number;
  /** The part of `discount_amount` that is the loyalty reward. */
  loyalty_discount_amount?: Schemas['OrderResponse']['loyalty_discount_amount'];
  /** Loyalty standing with this order counted; null when it does not count. */
  loyalty?: Schemas['OrderResponse']['loyalty'];
  total: number;
  vat_rate: number;
  vat_amount: number;
  total_excl_vat: number;
  status: OrderStatus;
  promo_code_used: string | null;
  shipping_address_snapshot: Record<string, string> | null;
  payment_method: string | null;
  payment_provider: string | null;
  payment_id: string | null;
  /**
   * Why the last payment attempt was declined, for the customer to read. Set
   * only while `status === 'payment_failed'`; both null once a later attempt
   * pays, and on an order abandoned rather than declined.
   *
   * `payment_failure_reason` is a normalised code (see
   * `paymentFailureMessage`) localised into one honest sentence — Stripe fills
   * it. `payment_failure_message` is a gateway's own human message shown
   * verbatim when there is no code — Ziina fills it. Prefer the code, fall back
   * to the message.
   */
  payment_failure_reason?: string | null;
  payment_failure_message?: string | null;
  notes: string | null;
  // The internal note is never sent to the customer; only its cancellation-note
  // use survives, as `cancellation_reason` on a settled order (F-ORD-10).
  cancellation_reason: string | null;
  created_at: string;
  updated_at: string;
  items: OrderItem[];
  /**
   * Whether this order's email already belongs to a real (non-guest) account.
   * Decides whether the confirmation page offers to create one or to sign in.
   */
  email_has_account?: boolean;
  /** When it arrives, where to collect it, and whether there is a rider to watch. */
  fulfilment?: Fulfilment | null;
  /** The language it was placed in. */
  locale?: string;
}

// ─── Auth ─────────────────────────────────────────────────────────────────────

export interface User {
  id: string;
  email: string;
  phone: string | null;
  is_active: boolean;
  is_admin: boolean;
  is_guest: boolean;
  created_at: string;
}

export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: string;
  user: User;
}

// ─── Promo ────────────────────────────────────────────────────────────────────

export interface PromoValidateResponse {
  valid: boolean;
  discount_amount: number;
  message: string | null;
  /**
   * Whether this coupon carries the phone gate at all — a property of the
   * offer, true even for somebody who verified months ago.
   */
  requires_phone_verification?: boolean;
  /**
   * Whether the number we sent satisfies that gate. True whenever the gate does
   * not apply — a pickup order is never asked — so `pendingVerification` below
   * is the only thing a caller has to reason about.
   */
  phone_verified?: boolean;
}

/**
 * Is a verified number still owed on this coupon?
 *
 * One definition, because the two flags are meaningless apart and every screen
 * that shows the discount has to agree about whether it is safe yet. The
 * default of `true` for `phone_verified` matters: an older API build that does
 * not send the field must not read as "outstanding" and block a checkout.
 */
export function pendingVerification(r: PromoValidateResponse): boolean {
  return Boolean(r.requires_phone_verification) && r.phone_verified === false;
}

/**
 * The new-customer coupon the shop is currently advertising, as the storefront
 * is allowed to see it.
 *
 * Every number here is the coupon row's own. Nothing about the offer is written
 * into the browser, so changing the percentage, the cap or the number of orders
 * in the admin changes every surface that quotes them at once — which is the
 * only way a tray, a checkout line and an email can be trusted to agree.
 */
export interface AdvertisedPromo {
  code: string;
  /** The same coupon spelled in Arabic, where it has one. */
  code_ar: string | null;
  discount_type: 'percentage' | 'fixed';
  discount_value: number;
  /** The ceiling on one order's discount, in AED. Null means uncapped. */
  max_discount_amount: number | null;
  /** How many of a customer's first orders it covers. */
  first_orders_limit: number | null;
  requires_phone_verification: boolean;
  /**
   * ISO timestamp for when the campaign closes, or null when it is open-ended.
   * Stated in the homepage's structured data so an offer published to search
   * and answer engines does not read as perpetual.
   */
  valid_until?: string | null;
}

// ─── Address ──────────────────────────────────────────────────────────────────

/**
 * An address as the app holds one, tracking the API contract (`@mm/types`) with
 * one deliberate widening on the coordinates.
 *
 * The API returns `latitude`/`longitude` as required decimal **strings** — a
 * `Decimal` serialised, never a `number`. This shape used to type them
 * `number | null`, which was wrong on both counts and is the field that prices
 * delivery (F-WEB-13): code read `address.latitude` as a number the runtime
 * never held. Every other field now comes straight from `AddressResponse`, so a
 * contract change surfaces here rather than drifting; `types.contract.test.ts`
 * holds the two in step with `expectTypeOf`.
 *
 * The one difference from `AddressResponse` is that the coordinates are
 * `string | null` rather than a required `string`: this same shape is reused for
 * guest addresses in localStorage, which may have no pin yet. `null` is the
 * pinless case every consumer already guards, and `toLatLng()` in `lib/address`
 * is the single place a stored string becomes a number.
 */
export type Address = Omit<
  Schemas['AddressResponse'],
  'latitude' | 'longitude'
> & {
  latitude: string | null;
  longitude: string | null;
};

export interface AddressCreate {
  label?: string;
  first_name: string;
  last_name: string;
  phone: string;
  address_line_1: string;
  address_line_2?: string;
  unit_number?: string;
  country?: string;
  is_default?: boolean;
  /**
   * The pin is required, not optional — Pydantic rejects a create without it
   * and zone pricing is derived from it. A form that may not have one yet
   * holds `AddressFormDraft` and narrows to this only on submit.
   */
  latitude: number;
  longitude: number;
}

/** `AddressCreate` while the customer has not dropped a pin yet. */
export type AddressFormDraft = Omit<AddressCreate, 'latitude' | 'longitude'> & {
  latitude: number | null;
  longitude: number | null;
};

// ─── Order (create) ───────────────────────────────────────────────────────────

/** Who is collecting a store-pickup order. Required for a pickup order. */
export interface PickupContactCreate {
  first_name: string;
  last_name: string;
  phone: string;
}

/**
 * A gift recipient — someone other than the orderer receiving a delivery.
 * Optional, delivery only. Drives the courier drop-off contact; the orderer's
 * own number stays what the coupon limits key on.
 */
export interface ReceiverCreate {
  name: string;
  phone: string;
}

export interface OrderCreate {
  /** Optional — a phone number is enough to run a delivery. */
  email?: string;
  delivery_method: DeliveryMethod;
  shipping_address?: AddressCreate;
  /** Which branch the customer is coming to. Pickup orders only. */
  pickup_branch_id?: string;
  /** Name + phone for a pickup order. Required when `delivery_method` is pickup. */
  pickup_contact?: PickupContactCreate;
  /** An optional gift recipient. Delivery only; ignored for pickup. */
  receiver?: ReceiverCreate;
  /** The checkout's language. Every email about this order is written in it. */
  locale?: string;
  promo_code?: string;
  payment_method: string;
  notes?: string;
  session_id?: string;
  /**
   * Idempotency key for this checkout attempt — a UUID minted client-side and
   * kept stable across retries of the same attempt. A `POST /orders` that times
   * out is replayed with the same value, and the API returns the existing order
   * instead of writing a second one (F-WEB-5), so a flaky connection cannot
   * double-order.
   */
  client_request_id?: string;
  /** The loyalty reward on screen; the API refuses rather than give less. */
  loyalty_discount_shown?: number;
}

/** What the public track lookup returns for an order number + email. */
export interface TrackResult {
  order_number: string;
  status: OrderStatus;
  delivery_method: DeliveryMethod;
  items_count: number;
  created_at: string;
  total: number;
  fulfilment: Fulfilment | null;
}

// ─── Blog ─────────────────────────────────────────────────────────────────────

export interface BlogPostContent {
  title?: string;
  excerpt?: string;
  body?: string;
  cover_image?: string;
  meta_description?: string;
  tags?: string[];
}

export interface BlogPost {
  slug: string;
  content: BlogPostContent;
  created_at: string;
  updated_at: string;
}

export interface BlogPostListResponse {
  items: BlogPost[];
  total: number;
  page: number;
  per_page: number;
  pages: number;
}

// ─── Delivery ─────────────────────────────────────────────────────────────────

/**
 * The delivery numbers that hold before a pin exists.
 *
 * Deliberately not a list of areas and prices: the fee comes from where the
 * marker lands, and a table here would invite guessing one from the address
 * text — which is the guess the zone map replaced.
 */
export interface DeliveryRates {
  /**
   * No `free_threshold` and no `default_delivery_fee`. Both were national
   * numbers answering what every zone now answers for itself, so quoting them
   * before there is a pin was quoting a figure true in none of the fifteen
   * zones. The threshold arrives with the quote, once an address exists.
   */
  pickup_fee: number;
  /** The small-basket surcharge. Zero switches it off. */
  low_order_fee: number;
  /**
   * The basket at or below which the surcharge applies, inclusive.
   * Null also switches it off — distinct from zero, which would mean
   * "free above nothing".
   */
  low_order_threshold: number | null;
}

// ─── Payment ──────────────────────────────────────────────────────────────────

/**
 * What the customer chooses. Not who processes it.
 *
 * There is one card option on the checkout and there always was — the customer
 * never had an opinion about Stripe. Which processor settles the card is chosen
 * on the server from the `payment_gateways` table, so it can be changed during
 * an incident without shipping anything, and it is deliberately not a value
 * this app can name.
 */
export type PaymentMethod = 'card' | 'cod';

/**
 * A stored `payment_method`, read as one of the two things it can mean.
 *
 * Orders written before methods and gateways were separated carry `stripe`
 * here, and the retry path feeds exactly that value back in — so a customer
 * retrying last week's failed payment would otherwise send a word this app no
 * longer has a branch for. Anything unrecognised is a card, which is the only
 * option available for delivery and the historical default.
 */
export function toPaymentMethod(value: string | null | undefined): PaymentMethod {
  return value?.toLowerCase() === 'cod' ? 'cod' : 'card';
}

/**
 * The word to put on the wire for a payment method.
 *
 * `card` internally, `stripe` over HTTP — for one release only, and for a
 * specific reason: **the web and the API deploy independently and in parallel.**
 * `deploy-web` goes to Vercel and needs only `lint-web`; `deploy-gcp` goes to
 * the VM behind migrations and health checks, and takes minutes longer. The web
 * is therefore live against the *previous* API for the whole of that window.
 *
 * The previous API validates `payment_method` against an enum of
 * `{stripe, cod, tabby, tamara}` and resolves a payment provider by exact
 * string. Sending it `card` fails twice over — a 422 on order creation, then a
 * "Unknown payment provider 'card'" on the session — so every card checkout
 * would fail from the moment the frontend shipped until the API caught up.
 *
 * `stripe` is understood by both: the old API takes it literally, the new one
 * normalises it to `card` (`payment_methods.normalise_method`), which is the
 * legacy-alias path that exists for exactly this. Nothing is stored as `stripe`
 * either way — the API writes `card`.
 *
 * **Safe to delete once the API carrying `card` is deployed.** It buys nothing
 * after that, and leaving it is how a gateway name lives on in a client that
 * has no business naming one.
 */
export function toWireMethod(method: PaymentMethod): 'stripe' | 'cod' {
  return method === 'cod' ? 'cod' : 'stripe';
}

export interface PaymentSessionResponse {
  /**
   * The gateway that was actually used — `stripe`, `ziina`, `paymob`, `cod`, `none`.
   * Reported so a failure can be attributed to a processor in analytics; it is
   * never shown to the customer.
   */
  provider: string;
  session_id: string | null;
  checkout_url: string | null;
  confirmed?: boolean;
}

/**
 * Whether in-page Apple Pay may be *offered* — the server's half of the
 * decision: Stripe is the active card gateway. The browser's own "can this
 * device do Apple Pay" is the client's to check on top of this.
 */
export interface ApplePayEligibility {
  eligible: boolean;
  /**
   * The *other* in-page Apple Pay: the active card gateway is the one whose
   * Apple Pay is drawn by its embedded SDK (see `usePaymobApplePay`), not by
   * Stripe.js. `eligible` keeps meaning Stripe, so a bundle that predates this
   * field is unaffected by it. Optional because an API older than this bundle
   * does not send it — absent reads as "no".
   */
  paymob_apple_pay?: boolean;
}

/**
 * An Apple-Pay-only payment intention for an order, as the embedded SDK needs
 * it at mount: the account's public key and the intention's client secret.
 * `amount` is the server-computed figure (never re-derived here), carried for
 * the record rather than for display — the SDK reads the amount off the
 * intention itself.
 */
export interface PaymobApplePaySession {
  public_key: string;
  client_secret: string;
  amount: string;
  currency: 'AED';
  order_number: string;
}

/**
 * A Stripe PaymentIntent for an order, ready for the browser to confirm with an
 * Apple Pay token. `amount` is the server-computed figure so the Apple Pay
 * sheet displays what the card is actually charged.
 */
export interface ApplePayIntent {
  client_secret: string;
  amount: string;
  currency: string;
  order_number: string;
}

/** Result of pricing delivery against the active zone map. */
export interface DeliveryQuote {
  /**
   * What the customer pays — already zero when free delivery applies.
   *
   * Null when there is nothing to price: no pin yet, or a pin nothing can be
   * delivered to. `serviceable` is what tells those two apart.
   */
  delivery_fee: number | null;
  /** What it would have cost, so the total can be struck through. */
  base_fee: number | null;
  free_delivery_applied: boolean;
  /**
   * Whether free delivery reaches this pin at all. False in the areas priced
   * from a live courier quote — there is no fee of ours to waive there, so an
   * upsell towards the threshold would be advertising something that will not
   * happen.
   */
  free_delivery_available: boolean;
  /** Null until a pin resolves to a zone — there is no national number now. */
  free_threshold: number | null;
  /**
   * True while the threshold above is the national default standing in for a
   * zone we have not resolved yet — no pin dropped. Copy driven by it has to
   * stay hedged until it turns false.
   */
  free_threshold_provisional?: boolean;
  remaining_for_free: number;
  zone_name: string | null;
  in_known_zone: boolean;
  /**
   * When the order should arrive. Null until there is a pin to read a schedule
   * off. `precision` is `"time"` where the schedule is ours — the order joins a
   * run whose departure we set — and `"day"` where the van belongs to a partner
   * and an hour would be a promise we cannot keep.
   */
  // `day_by` (a partner van's "before X" upper bound) and `exact` are real
  // precisions the API sends here, not just on the order Fulfilment — omitting
  // them let the checkout render a `day_by` estimate as a fixed appointment
  // (F-WEB-15). Kept in step with `Fulfilment.precision`.
  delivery_estimate: {
    at: string;
    precision: 'time' | 'day' | 'day_by' | 'exact';
  } | null;
  /**
   * False when we cannot deliver to this pin at all. The order endpoint refuses
   * it too, so blocking the button here is a courtesy rather than the guard.
   */
  serviceable: boolean;
}

// ─── Order preview ────────────────────────────────────────────────────────────

/** What the server makes of the code on this basket, from `POST /orders/preview`. */
export interface OrderPreviewPromo {
  code: string;
  valid: boolean;
  /** The server's own reason for a refusal. Shown verbatim; null when it gave none. */
  message: string | null;
  discount_amount: number;
  requires_phone_verification: boolean;
  phone_verified: boolean;
}

/**
 * The exact totals an order placed right now would be written with.
 *
 * The checkout renders this and computes nothing. It used to derive the grand
 * total twice in one file from different inputs, mirror the server's
 * small-basket fee rule in TypeScript, and print a VAT line from
 * `(subtotal - discount) * 5 / 105` that ignored both fees — so the "VAT
 * included" figure was not 5/105 of the total printed directly above it. Four
 * numbers a browser kept in step with a server it could not see, on the one
 * screen where a disagreement is money.
 *
 * The delivery block rides along rather than coming from `POST /delivery/quote`
 * as a second call: both are priced from one `delivery_service.price`, which
 * reaches a courier's live pricing API in the outer zones. Two calls meant two
 * quotes for one basket.
 */
export interface OrderPreview {
  subtotal: number;
  discount_amount: number;
  /**
   * Null when there is no fee to name — nowhere we can deliver to, or no pin
   * dropped yet. `total` then excludes delivery, which is what this screen has
   * always shown while the address is still being typed.
   */
  delivery_fee: number | null;
  low_order_fee: number;
  vat_rate: number;
  /** On the goods alone. Both fees sit outside it, per UAE rules. */
  vat_amount: number;
  total_excl_vat: number;
  total: number;
  /** Null when no code was sent. Present and invalid when one was refused. */
  promo: OrderPreviewPromo | null;
  /** The part of `discount_amount` that is the loyalty reward. */
  loyalty_discount_amount?: Schemas['OrderPreviewResponse']['loyalty_discount_amount'];
  /** Null until a valid phone number is typed, or while no programme runs. */
  loyalty?: Schemas['OrderPreviewResponse']['loyalty'];
  delivery: DeliveryQuote;
  /**
   * Basket lines the branch serving this address has run out of.
   *
   * Empty on an ordinary day. The catalogue cannot filter these out while the
   * customer browses — there is no address yet, so no branch, and a product is
   * hidden from browsing only when *every* branch is out of it — so this is
   * where a stockout at one shop first becomes visible. It is also what a
   * changed address produces: editing the pin at the checkout can move the
   * order to a different kitchen after the basket was filled.
   *
   * `POST /orders` refuses the same basket with
   * `code = "items_unavailable_at_branch"`. This is the courtesy; that is the
   * guarantee.
   */
  unavailable_items: UnavailableItem[];
}

/** One basket line the branch serving this address cannot make. */
export interface UnavailableItem {
  product_id: string;
  product_name: string;
  /**
   * The sentence to show beside the line, written server-side because it
   * depends on why — a filling that ran out reads differently from a cake no
   * branch here makes, and only one of them the customer can fix by choosing
   * again.
   */
  reason: string;
  /** The specific options that are out, where that is the cause. */
  unavailable_options: string[];
}

/**
 * What delivery looks like at a point, before there is a basket.
 *
 * From `GET /delivery/area`. Names a place and a speed, never a carrier.
 */
export interface DeliveryArea {
  serviceable: boolean;
  zone_name: string | null;
  /** Null where the fee is a live courier quote and needs a basket to exist. */
  delivery_fee: number | null;
  /** The basket that earns free delivery *here*. Zero is real, not "unset". */
  free_threshold: number | null;
  free_delivery_available: boolean;
  /** `express` is inside the hour, `same_day` today, `next_day` tomorrow. */
  speed: 'express' | 'same_day' | 'next_day';
  /**
   * For an `express` pin, the courier's promised minutes ready-to-door — the
   * number the badge says, sourced from the same courier row the checkout
   * quotes. Null for `same_day`/`next_day` and for an express zone whose courier
   * promises a day rather than minutes.
   */
  express_minutes?: number | null;
  /**
   * The preferred (rank-1) kitchen this pin resolves to, or null where we do
   * not serve it. For the pre-cart estimate display only — the winning branch
   * for a real basket is chosen server-side at preview/placement time.
   */
  branch_id?: string | null;
  /**
   * The delivery polygon this pin falls in, or null where we do not serve it.
   *
   * `LocationProvider` writes it to the `mm_zone` cookie so the server-rendered
   * catalogue can narrow to the union of every branch that serves this polygon
   * — see `lib/location/branch-cookie.ts`. Null is an answer, read as "show what
   * any branch can make".
   */
  polygon_id?: string | null;
}

// ─── Custom-order enquiries ("We cater to" section) ──────────────────────────
// A lead a customer sends from the home page. NOT an order — see the API's
// custom_order_enquiry model. `reference_image_urls` are public GCS URLs the
// upload endpoint returned, at most four.
export interface CustomOrderEnquiryCreate {
  customer_name: string;
  customer_phone: string;
  description: string;
  approx_kg?: number | null;
  reference_image_urls?: string[];
  delivery_by?: string | null; // YYYY-MM-DD
  turnstile_token?: string;
}

export interface CustomOrderEnquiryResponse {
  id: string;
  created_at: string;
}

export interface EnquiryImageUploadResponse {
  /** `enquiries/pending/<uuid>.<ext>` — what the form sends back on submit. */
  key: string;
  /** A short-lived signed link, or null. Never the preview source. */
  url: string | null;
}
