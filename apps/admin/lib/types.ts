import type { Schemas } from '@mm/types';

export interface User {
  id: string;
  email: string;
  phone: string | null;
  is_active: boolean;
  is_admin: boolean;
  is_guest: boolean;
  created_at: string;
  /** Permission slugs this user's role grants; empty without a role (F-ADM-7).
   *  The sidebar shows a screen only when the user holds its slug. */
  permissions: string[];
  /** Sees every screen — the console skips the per-entry slug check. */
  is_superadmin: boolean;
}

/**
 * What `/auth/login`, `/auth/register` and the passkey login answer with.
 *
 * The two token fields are real and nothing here reads them: the console
 * authenticates by httpOnly cookie, which `_set_auth_cookies` sets from these
 * same values server-side before the body is serialised. They are declared
 * because the API sends them, not because a caller wants them — a type that
 * quietly omits a field the wire carries is the drift this codebase spent an
 * audit removing.
 *
 * Worth a separate look: because they are in the body, the tokens are also in
 * JavaScript's reach, which is most of what the httpOnly cookie was chosen to
 * prevent. Dropping them from the response of the three cookie-based endpoints
 * would cost nothing here or in the storefront — neither reads them — but the
 * register's bearer flow needs its own token in its own body, so this is a
 * change to the web/admin endpoints only, and one to make deliberately rather
 * than in passing.
 */
export interface TokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: string;
  user: User;
}

export interface AdminLoginOptions {
  email: string;
  is_admin: boolean;
  has_passkey: boolean;
  password_enabled: boolean;
  passkey_allowed: boolean;
  is_superadmin: boolean;
  /** Whether this account may enter the console — a lower bar than `is_admin`:
   *  any staff member with a role permission qualifies. The login form gates the
   *  password step on this. */
  can_access_console: boolean;
}

export interface AdminPasskey {
  id: string;
  name: string | null;
  created_at: string;
  last_used_at: string | null;
}

export interface AdminUserSummary {
  id: string;
  email: string;
  phone: string | null;
  is_active: boolean;
  is_superadmin: boolean;
  passkey_count: number;
  created_at: string;
}

export interface Language {
  code: string;
  name: string;
  native_name: string;
  direction: 'ltr' | 'rtl';
  is_default: boolean;
  is_active: boolean;
  display_order: number;
}

export interface CmsPage {
  id: string;
  slug: string;
  is_active: boolean;
  content: Record<string, Record<string, unknown>>;
  created_at: string;
  updated_at: string;
}

export interface UiTranslation {
  id: string;
  locale: string;
  namespace: string;
  key: string;
  value: string;
}

export interface ModifierOption {
  id: string;
  modifier_id: string;
  name: string;
  translations: Record<string, Record<string, string>>;
  sku: string;
  price: number;
  /** What the marketplaces charge for this option instead of `price`; null = same. */
  aggregator_price?: number | null;
  calories: number | null;
  is_active: boolean;
  display_order: number;
}

export interface Modifier {
  id: string;
  reference: string;
  name: string;
  translations: Record<string, Record<string, string>>;
  is_active: boolean;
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
  /** Offer the group only while this option (another group's) is picked. */
  requires_option_id?: string | null;
}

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
  /**
   * What the marketplaces (Talabat, Deliveroo, noon, Careem, Keeta) charge
   * instead of `base_price`; null = same as the counter price.
   */
  aggregator_price?: number | null;
  calories: number | null;
  preparation_time: number | null;
  is_sold_by_weight: boolean;
  is_stock_product: boolean;
  stock_quantity: number;
  image_urls: string[];
  is_active: boolean;
  /**
   * Merchandising badges — any subset of {@link PRODUCT_LABELS}. Successor to the
   * old `is_featured` boolean: `bestseller` is what the storefront's homepage
   * rail selects on.
   */
  labels: ProductLabel[];
  /**
   * Which channels sell this product. Empty means it is in the catalogue and
   * sold nowhere yet — a real state, not a missing value.
   */
  sales_channels: SalesChannel[];
  display_order: number;
  /** Offered in the basket's add-on tray. */
  is_cart_addon?: boolean;
  /** What this product asks to have written on it; null asks for nothing. */
  personalisation_type?: 'handwritten_note' | null;
  personalisation_max_length?: number;
  created_at: string;
  updated_at: string;
  product_modifiers: ProductModifier[];
  category: Category | null;
}

/**
 * Where a product's own flag can put it. Only the storefront lives here now:
 * whether an item is on a register is decided by the branch menu tree, and
 * whether it goes to the marketplaces is membership of the integrator menu tree
 * — both edited in the Menu Groups console, not on the product form.
 */
export const SALES_CHANNELS = ['web'] as const;

export type SalesChannel = (typeof SALES_CHANNELS)[number];

export const SALES_CHANNEL_LABELS: Record<SalesChannel, string> = {
  web: 'Website',
};

/**
 * Merchandising badges a product can fly, in priority order (the storefront
 * shows the first one a product carries). Mirrors PRODUCT_LABELS on the API.
 * `bestseller` replaced the old `is_featured` flag — ticking it here is what
 * puts a product in the homepage bestsellers rail.
 */
export const PRODUCT_LABELS = ['website_exclusive', 'bestseller', 'new', 'limited'] as const;

export type ProductLabel = (typeof PRODUCT_LABELS)[number];

export const PRODUCT_LABEL_LABELS: Record<ProductLabel, string> = {
  website_exclusive: 'Website Exclusive',
  bestseller: 'Bestseller (homepage rail)',
  new: 'New',
  limited: 'Limited',
};

export interface ProductListResponse {
  items: Product[];
  total: number;
  page: number;
  per_page: number;
  pages: number;
}

export type OrderStatus =
  | 'created'
  | 'confirmed'
  // On the register and, on a zone we dispatch ourselves, with a courier
  // already booked. The same minute as `confirmed` for most zones and hours
  // later for a batched one, which is why it is a step of its own.
  | 'arrived_at_pos'
  | 'packed'
  // Set by the courier's own pickup event on an integrated zone, and by hand
  // everywhere else.
  | 'out_for_delivery'
  | 'delivered'
  // A rider reached the door and could not hand it over. Paid for and still
  // ours to deliver, so it leads back into the journey rather than ending it.
  | 'undelivered'
  | 'cancelled'
  // Terminal money states. The gateway declined, the shop refunded, or the
  // cardholder raised a chargeback. Reachable from the storefront and the
  // webhooks, so the console has to be able to render them.
  | 'payment_failed'
  | 'refunded'
  | 'disputed';

export interface SelectedOptionSnapshot {
  modifier_id: string;
  modifier_name: string;
  option_id: string;
  option_name: string;
  option_price: number;
  /**
   * Counter dialect. `order_items.selected_options_snapshot` is written in two
   * shapes: a website order carries `option_name`/`option_price`, a counter/POS
   * sale carries `name`/`price` (see `services/option_snapshot.py`). Readers
   * must fall back to these, or a POS order shows a blank modifier name.
   */
  name?: string;
  price?: number;
  modifier_option_id?: string;
  sku?: string;
  /**
   * How many of this option are on the line — five fudge brownies in a box of
   * six, not one.
   *
   * Optional because it is: rows written before option quantities existed
   * repeated the option instead and carry no key, so a missing value means one.
   * Mirrors the same default in `schemas/option_snapshot.OptionSnapshot`.
   */
  quantity?: number;
}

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
  /**
   * What the customer asked to have written on this line, verbatim.
   *
   * Distinct from `kitchen_notes`: that one is typed by a cashier. This is the
   * one string on the order that has to be reproduced exactly, spelling
   * included, because somebody is about to copy it onto a card.
   */
  personalisation_note?: string | null;
}

/**
 * Who is carrying an order, as a badge: a stable code, a display name, and a
 * logo served from the DB-backed `couriers` table (so a logo can be swapped in
 * the database without shipping an app). Filled for a dispatched courier and
 * for a marketplace channel alike.
 */
export interface CourierBadge {
  code: string;
  name: string;
  logo_url: string;
  is_aggregator: boolean;
}

export interface Order {
  id: string;
  order_number: string;
  user_id: string | null;
  email: string;
  /** Whether that email belongs to a registered account rather than a guest. */
  email_has_account: boolean;
  /** The language the order was placed in; drives the customer's emails. */
  locale: string;
  delivery_method: 'delivery' | 'pickup';
  delivery_fee: number;
  /**
   * The small-basket surcharge. Part of `total`, so a totals panel that omits
   * it shows a subtotal and a total that do not reconcile.
   */
  low_order_fee: number;
  /** Every non-zero fee on top of goods and delivery, labelled — the generic
   * form of `low_order_fee`. Render these rather than naming each fee. */
  surcharges: Surcharge[];
  subtotal: number;
  discount_amount: number;
  /** The part of `discount_amount` that is the loyalty reward (list rows too). */
  loyalty_discount_amount?: Schemas['AdminOrderListResponse']['loyalty_discount_amount'];
  /** Where the customer stands with this order counted (detail only). */
  loyalty?: Schemas['OrderResponse']['loyalty'];
  total: number;
  vat_rate: number;
  vat_amount: number;
  total_excl_vat: number;
  /**
   * The legal entity (trade licence) this order was issued under — brand, TRN,
   * invoice title and logo. Null on a historical order.
   */
  legal_entity: {
    id: string;
    reference: string;
    legal_name: string;
    brand_name: string;
    vat_registered: boolean;
    tax_number: string | null;
    invoice_title: string;
    logo_url: string | null;
  } | null;
  status: OrderStatus;
  promo_code_used: string | null;
  shipping_address_snapshot: Record<string, string> | null;
  /**
   * The stamps and the promise, as the customer-facing order page already sees
   * them. Built by `fulfilment_service`, so the admin and the customer are
   * looking at one answer rather than two derivations of it.
   */
  fulfilment: OrderFulfilment | null;
  /**
   * When this order reached each status, oldest first, one entry per status.
   *
   * The timeline's only source. It used to read `created_at` for step one and
   * borrow the rest from `order_deliveries`, which only an integrated courier
   * ever fills — so a pickup order, a third-party zone or anything walked
   * through by hand showed one stamp and four blanks.
   */
  status_history: OrderStatusStamp[];
  payment_method: string | null;
  payment_provider: string | null;
  payment_id: string | null;
  /**
   * Why the last payment attempt was declined. Set only while `status` is
   * `payment_failed`. `payment_failure_reason` is a normalised code (Stripe);
   * `payment_failure_message` is the gateway's raw message (Ziina, or Stripe's
   * own sentence alongside the code). Both null for an abandoned checkout.
   */
  payment_failure_reason?: string | null;
  payment_failure_message?: string | null;
  /** How much has been sent back to the card. Zero on almost every order. */
  refunded_amount: number;
  /** When the first refund was recorded. Null when nothing was refunded. */
  refunded_at?: string | null;
  notes: string | null;
  // The internal note is no longer on the order read (F-ORD-10); it comes from
  // the admin-only `/details` endpoint (OrderAdminDetails.admin_notes).
  created_at: string;
  updated_at: string;
  items: OrderItem[];
  item_count?: number;

  // ── which channel, and what that channel needs shown ───────────────────────
  /** `online` for the storefront, `cashier` for the counter. */
  source?: string | null;
  /** The counter lifecycle — a different shape from `status`. */
  pos_status?: string | null;
  order_type?: string | null;
  branch_id?: string | null;
  /** The short number the counter calls out — "order 12". */
  check_number?: number | null;
  customer_name?: string | null;
  /** The customer's number in E.164, shown wherever the name is. */
  customer_phone?: string | null;
  /** ISO region ("AE") and line type ("mobile"/"landline"/"toll_free"), for
   * readability beside the number. */
  customer_phone_country?: string | null;
  customer_phone_type?: string | null;
  /** A code to enter after dialling to reach the customer (Deliveroo) — kept
   * apart from the number and joined only for display. */
  customer_phone_access_code?: string | null;
  /** The gift recipient, when the order was placed for someone else. Their name
   * and number are what the courier was given for the drop-off; the orderer's
   * own contact stays on `customer_*`. Null on an ordinary order. */
  receiver?: {
    name: string;
    phone: string;
    phone_country?: string | null;
    phone_type?: string | null;
  } | null;
  /** For an aggregator order, the marketplace it came in on ("Talabat"…). */
  aggregator_channel?: string | null;
  /** The delivery charge the marketplace showed the customer — theirs, print
   * only, never part of MM sales. Null on web/counter. */
  aggregator_delivery_fee?: number | null;
  /** The short driver-facing pickup code for an aggregator order. */
  aggregator_display_code?: string | null;
  /** The aggregator's own rider, as GrubOps reports it — a name, a mobile, and
   * its delivery-job status verbatim. No live GPS in the payload, so no distance.
   * Null until a rider is assigned and on every non-aggregator order. */
  aggregator_driver_name?: string | null;
  aggregator_driver_phone?: string | null;
  aggregator_driver_status?: string | null;
  /** Why the marketplace cancelled an aggregator order, as GrubOps's own reason
   * code (`TOO_BUSY`, …). Set only when a GrubOps cancellation was mirrored in;
   * null otherwise. */
  aggregator_cancel_reason?: string | null;
  /** The marketplace's own long order id for an aggregator order. */
  external_reference?: string | null;
  /** Who is carrying it — the marketplace for an aggregator order (list); the
   * dispatched courier lives on `OrderDelivery.courier` (detail). */
  courier?: CourierBadge | null;

  /**
   * The row's profit & loss (list rows only) — PC3 and its share of GMV, net of
   * VAT, computed in SQL by the same expressions the P&L page sums. Null when
   * the order is not in the P&L (in flight, or cancelled without a charge).
   */
  pnl?: Schemas['OrderPnlBrief'] | null;
}

export interface PaginatedOrders {
  items: Order[];
  total: number;
  page: number;
  per_page: number;
  pages: number;
}

/** When an order reached one status. */
export interface OrderStatusStamp {
  status: OrderStatus;
  at: string;
}

/** What `fulfilment_service` knows about where an order has got to. */
export interface OrderFulfilment {
  stage: string;
  /** When it should arrive. Null once there is nothing left to promise. */
  estimated_at: string | null;
  /**
   * `time` when an hour can be named, `day`/`day_by` when only the date is
   * ours — a third party's van is not on our schedule. `exact` is a stamp of
   * something that already happened.
   */
  precision: string | null;
  packed_at: string | null;
  picked_up_at: string | null;
  delivered_at: string | null;
}

export interface PromoCode {
  id: string;
  code: string;
  /** The same coupon in Arabic — a second name for one row, not a second coupon. */
  code_ar: string | null;
  discount_type: 'percentage' | 'fixed';
  discount_value: number;
  min_order_amount: number | null;
  /** Ceiling on what a percentage can take off, in AED. Meaningless on a fixed amount. */
  max_discount_amount: number | null;
  /** Restricts the code to a customer's first N orders. */
  first_orders_limit: number | null;
  /**
   * Requires a proved mobile number before this code will apply.
   *
   * What makes `first_orders_limit` worth having. That rule counts identities —
   * account, email, phone — and the first two are free to mint; a phone number
   * is the only one in the checkout that costs anything to fake.
   */
  requires_phone_verification: boolean;
  max_uses: number | null;
  /** How many times one customer may redeem this code. */
  max_uses_per_user: number | null;
  current_uses: number;
  is_active: boolean;
  valid_from: string | null;
  valid_until: string | null;
  created_at: string;
}

/**
 * A conditional offer the pricing engine applies itself, as opposed to a coupon
 * the customer types. The console surfaces the counter ones — order-level
 * rewards scoped to `cashier` — and, per branch, whether each runs there
 * automatically (`auto_branch_ids`) or as a one-tap till coupon
 * (`coupon_branch_ids`).
 *
 * The generated contract (`PromotionResponse`), not a hand-written shadow:
 * money fields arrive as decimal strings.
 */
export type Promotion = Schemas['PromotionResponse'];

export interface UploadResponse {
  url: string;
  key: string;
}

// ─── Import ───────────────────────────────────────────────────────────────────

export interface ImportError {
  row: number;
  message: string;
}

export interface ImportResult {
  created: number;
  updated: number;
  skipped: number;
  errors: ImportError[];
}

// ─── Custom-order enquiries (storefront leads, not bookings) ─────────────────
export interface CustomOrderEnquiry {
  id: string;
  customer_name: string;
  customer_phone: string;
  description: string;
  approx_kg: number | null;
  reference_image_urls: string[];
  delivery_by: string | null;
  created_at: string;
}

export interface PaginatedCustomOrderEnquiries {
  items: CustomOrderEnquiry[];
  total: number;
  page: number;
  per_page: number;
  pages: number;
}

// ─── Dashboard (home) ───────────────────────────────────────────────────────

/** One slice of the day — a status, channel, fulfilment or payment method. */
export interface DashboardBreakdownRow {
  label: string;
  orders: number;
  revenue: number;
  /** The raw group value on selector breakdowns (branch, legal entity) so a card
   *  can toggle that filter by id; null for non-selector mixes and unattributed. */
  code?: string | null;
}

/** One carrier's delivered orders and revenue — a courier scorecard. */
export interface DashboardCourierRow {
  /** `counter`, an aggregator marketplace, or a dispatch courier code. */
  code: string;
  label: string;
  logo_url: string | null;
  orders: number;
  revenue: number;
  /** Fees as a percentage of this carrier's revenue (VAT-inclusive): an
   * aggregator's commission + cancellation + marketing, a website courier's
   * actual run cost, plus the payment fee on every card/prepaid order. Null when
   * the carrier had no revenue in the window. */
  fee_rate: number | null;
  /** Some orders still lack their dominant cost of sale (an aggregator not
   * settled yet, or a courier not invoiced/quoted), so fee_rate is a floor. The
   * tile shows "fees pending" instead of a partial number. */
  fee_rate_pending: boolean;
}

export interface DashboardSummary {
  orders: number;
  revenue: number;
  avg_order_value: number;
  delivered: number;
  /** Known VAT-inclusive cost of sale for the selected window. */
  total_fees: number;
  /** Some orders have not settled their main marketplace or courier charge. */
  fees_pending: boolean;
  /** Known fees as a percentage of revenue; a floor when fees_pending is true. */
  fee_rate: number;
  /** Confirmed courier costs for delivery orders in the selected window. */
  courier_fees: number;
  /** Courier quotes that have not yet settled into an actual cost. */
  pending_courier_fees: number;
  /** Confirmed plus pending courier fees as a percentage of revenue. */
  courier_fee_rate: number;
  orders_growth: number;
  revenue_growth: number;
  avg_order_value_growth: number;
  delivered_growth: number;
  total_fees_growth: number;
  courier_fees_growth: number;
}

export interface DashboardOps {
  out_for_delivery: number;
  undelivered: number;
  payment_failed_today: number;
  refunds_today: number;
  refunds_amount_today: number;
  open_custom_orders: number;
  custom_orders_due_today: number;
  low_stock_items: number;
  pending_purchase_orders: number;
  open_tills: number;
  active_couriers: number;
}

/** One point on the dashboard sales/orders trend line. */
export interface DashboardSeriesPoint {
  /** Shop-local start of the interval (ISO 8601) — an hour or a day. */
  bucket: string;
  orders: number;
  revenue: number;
}

export interface DashboardHeatmapCell {
  /** Shop-local day of week, PostgreSQL `extract(dow)`: 0 = Sunday … 6 = Saturday. */
  dow: number;
  /** Shop-local hour of day, 0–23. */
  hour: number;
  orders: number;
  revenue: number;
}

export interface DashboardToday {
  business_date: string;
  /** The range end (ISO date), or null for the live single-day view. */
  business_date_to: string | null;
  timezone: string;
  generated_at: string;
  summary: DashboardSummary;
  by_status: DashboardBreakdownRow[];
  by_courier: DashboardCourierRow[];
  /** By branch, across every channel — every order resolves to a branch. */
  by_branch: DashboardBreakdownRow[];
  /** By legal entity billed under (a selector, like by_branch); null-entity
   *  orders fall in an "Unknown" bucket with no code. */
  by_legal_entity: DashboardBreakdownRow[];
  /** By product category, item-level (revenue = sum of matching lines, orders =
   *  distinct orders touching it). A selector, like by_branch; a line with no
   *  category falls in an "Uncategorised" bucket with no code. */
  by_category: DashboardBreakdownRow[];
  by_channel: DashboardBreakdownRow[];
  by_fulfillment: DashboardBreakdownRow[];
  by_payment: DashboardBreakdownRow[];
  /** Orders and revenue over time, following the page's status/courier filters. */
  series: DashboardSeriesPoint[];
  /** Interval of each `series` point: `hour` (single day) or `day` (range). */
  series_granularity: 'hour' | 'day';
  /** Orders + revenue by shop-local day-of-week × hour-of-day over the window.
   *  Sparse — only cells with orders are present; zero-fill the 7×24 grid. */
  heatmap: DashboardHeatmapCell[];
  ops: DashboardOps;
}

// ─── Analytics ────────────────────────────────────────────────────────────────

export interface AnalyticsOverview {
  total_revenue: number;
  total_orders: number;
  avg_order_value: number;
  total_customers: number;
  revenue_growth: number;
  orders_growth: number;
}

export interface RevenuePoint {
  date: string;
  revenue: number;
}

export interface OrdersPoint {
  date: string;
  count: number;
}

export interface TopProduct {
  product_name: string;
  product_sku: string;
  revenue: number;
  quantity: number;
}

export interface FunnelData {
  created: number;
  confirmed: number;
  packed: number;
  cancelled: number;
  conversion_rate: number;
}

export interface PageviewPoint { date: string; views: number; }
export interface TopPage { path: string; views: number; }
/** One custom event the storefront tracks, and how often it fired. */
export interface EventCount { name: string; count: number; }
export interface TrafficData {
  visitors: number;
  sessions: number;
  pageviews: number;
  bounce_rate: number;
  avg_duration: number;
  pageviews_chart: PageviewPoint[];
  top_pages: TopPage[];
  events: EventCount[];
  configured: boolean;
  /** Set when Umami itself refused or could not be reached. */
  error: string | null;
}

export interface CustomerBreakdown {
  registered: number;
  guest: number;
  new_customers: number;
  returning_customers: number;
}

export interface BreakdownItem { label: string; orders: number; revenue: number; }
export interface RevenueBreakdown {
  by_delivery_method: BreakdownItem[];
  /** How customers chose to pay: `card` or `cod`. The commercial split. */
  by_payment_method: BreakdownItem[];
  /**
   * Which processor settled the card orders: `stripe`, `ziina` or `paymob`.
   * Card only — cash has no gateway, and a `cod` slice here would make the
   * chart answer neither question.
   */
  by_payment_gateway: BreakdownItem[];
  /** @deprecated The old combined split. Now identical to `by_payment_method`. */
  by_payment_provider: BreakdownItem[];
}

/** Sales grouped by the delivery zone that priced each order. */
export interface ZoneSalesData { zone: string; orders: number; revenue: number; }

export interface PromoPerformance {
  code: string;
  uses: number;
  revenue_driven: number;
  discount_given: number;
}

// ─── Live baskets ─────────────────────────────────────────────────────────────

/** One line of a basket somebody is still holding. */
export interface LiveCartLine {
  product_id: string;
  product_name: string;
  product_sku: string | null;
  quantity: number;
  unit_price: number;
  line_total: number;
  /** The chosen options as words, e.g. `Filling: Ferrero ×2`. */
  options: string[];
  personalisation_note: string | null;
}

/**
 * A basket that currently holds items.
 *
 * Every figure is the server's — see `/analytics/live-carts`. Nothing on this
 * screen recomputes a price, and `estimated_total` deliberately excludes any
 * promo discount: the code is stored on the basket, the discount is decided at
 * the checkout, and quoting one here would be a second answer.
 */
export interface LiveCart {
  id: string;
  user_id: string | null;
  session_id: string | null;
  email: string | null;
  /** `account` | `checkout` — where the address above came from. */
  email_source: string | null;
  is_registered: boolean;
  lines: LiveCartLine[];
  item_count: number;
  subtotal: number;
  low_order_fee: number;
  delivery_fee: number | null;
  delivery_zone: string | null;
  estimated_total: number;
  promo_code: string | null;
  created_at: string;
  last_activity_at: string | null;
  idle_minutes: number | null;
}

/** The header figures — `reachable_value` against `total_value` is the case. */
export interface LiveCartsSummary {
  carts: number;
  total_value: number;
  with_email: number;
  reachable_value: number;
  idle_over_1h: number;
  idle_over_24h: number;
}

export interface PaginatedLiveCarts {
  items: LiveCart[];
  total: number;
  page: number;
  per_page: number;
  pages: number;
  summary: LiveCartsSummary;
}

// ─── Email Logs ───────────────────────────────────────────────────────────────

export type EmailLogStatus = 'sent' | 'failed' | 'skipped';

export interface EmailLog {
  id: string;
  template: string;
  recipient: string;
  subject: string;
  order_number: string | null;
  /** A non-order email's subject (inventory report, transfer, PO). Not a link. */
  reference: string | null;
  status: EmailLogStatus;
  resend_id: string | null;
  error: string | null;
  sent_at: string;
}

/**
 * One inbound courier webhook, as it arrived and as it was answered.
 *
 * Distinct from the events ledger, which only records what we accepted. This
 * covers everything that reached the URL — including the pushes that matched no
 * order, carried an unfamiliar key, or blew up inside the handler, which are
 * the ones worth looking at.
 */
export interface WebhookLog {
  id: string;
  provider: string;
  endpoint: string;
  received_at: string;
  remote_ip: string | null;
  /** Four characters either end of the key they sent. Never the key. */
  api_key_fingerprint: string | null;
  signature_valid: boolean | null;
  event_type: string | null;
  order_number: string | null;
  /** Their id for whatever the push was about: a courier booking, a payment intent. */
  external_id: string | null;
  /** Whether the push found an order at all. A run of `false` is a real problem. */
  matched: boolean | null;
  error: string | null;
  http_status: number | null;
  duration_ms: number | null;
}

/** The same row with its bodies, fetched one at a time. */
export interface WebhookLogDetail extends WebhookLog {
  payload: unknown;
  result: unknown;
}

export interface PaginatedWebhookLogs {
  items: WebhookLog[];
  total: number;
  page: number;
  per_page: number;
  pages: number;
}

export interface WebhookLogFacets {
  providers: string[];
  endpoints: string[];
  event_types: string[];
}

export interface PaginatedEmailLogs {
  items: EmailLog[];
  total: number;
  page: number;
  per_page: number;
  pages: number;
}

/**
 * Who carries an order out of the kitchen.
 *
 * `slider_bike` and `slider_car` are the two Slider fleets, priced apart because
 * a bike run inside Sharjah and a car to Jebel Ali cost nothing like each other.
 * (The bare legacy `slider` was retired — its rows were migrated to `slider_car`
 * in `241_drop_legacy_slider`.)
 */
export type FulfilmentProvider =
  | 'lalamove'
  | 'noon_send'
  | 'slider_bike'
  | 'slider_car'
  | 'third_party';

/**
 * Where a zone's fee comes from. `static` charges the zone's own published
 * price; `dynamic` charges the courier's quote for the customer's exact pin,
 * rounded up — and refuses the order outright when there is no quote.
 */
export type DeliveryPricingMode = 'static' | 'dynamic';

/** One zone on a delivery map: a shape, a price, and a courier. */
export interface DeliveryZone {
  id: string;
  name: string;
  /** Only charged when `pricing_mode` is `static`. */
  delivery_fee: number;
  /** The kitchen that bakes this zone's orders. Null = the default pickup branch. */
  branch_id: string | null;
  pricing_mode: DeliveryPricingMode;
  /**
   * Whether a qualifying basket delivers free here. Independent of the fee and
   * of the courier — a fixed-fee third-party zone is not automatically an
   * offer, and inferring it from either of those is how it last went wrong.
   */
  free_delivery_eligible: boolean;
  /**
   * The basket that earns free delivery *here*.
   *
   * Per zone, because one national number was simultaneously too high for a
   * bike run inside Sharjah at AED 13 and too low for a car to Jebel Ali at
   * AED 59. Zero is a real value and means free at any basket — Sharjah — and
   * is not the same as the zone making no offer, which is what
   * `free_delivery_eligible` says.
   */
  free_delivery_threshold: number;
  /**
   * The courier this zone's orders are priced and dispatched against.
   *
   * The *preferred* one. `alternate_providers` is what makes that word mean
   * something.
   */
  fulfilment_provider: FulfilmentProvider;
  /**
   * Where an order in this zone may be *moved* when the preferred courier will
   * not carry it — a booking nobody picks up, a fleet that has gone quiet.
   *
   * Deliberately not "every other courier". noon Send cannot cross an emirate
   * boundary or carry a run past 20 km, so a Dubai zone lists a third party and
   * not them.
   */
  alternate_providers: FulfilmentProvider[];
  display_order: number;
  point_count: number;
}

/** One courier an order could be moved to, and whether it actually can. */
export interface FulfilmentTarget {
  provider: FulfilmentProvider;
  available: boolean;
  /** Why not, in words for the person reading them. Null when available. */
  reason: string | null;
}

/**
 * Whether calling off the current booking is likely to cost anything.
 *
 * Carries no figure on purpose: neither courier quotes a cancellation fee over
 * an API, and a number worked out from a published tariff would sit next to
 * real quoted costs and read as one of them.
 */
export interface CancellationExposure {
  will_be_charged: boolean;
  reason: string;
}

/** Where this order may go, and what stands in the way. */
export interface FulfilmentOptions {
  current: FulfilmentProvider;
  /** What the zone chose. The gap between this and `current` is the interesting part. */
  preferred: FulfilmentProvider;
  targets: FulfilmentTarget[];
  /** An order-level refusal, which blocks every target at once. */
  blocked: string | null;
  /** The one refusal a person can clear, by abandoning the booking in the way. */
  must_abandon_first: boolean;
  exposure: CancellationExposure | null;
}

/** What moving this order to one courier would cost **us**. */
export interface FulfilmentQuote {
  provider: FulfilmentProvider;
  /** Null for a third party, whom we neither book nor price. */
  cost: number | null;
  currency: string | null;
  distance_m: number | null;
  /**
   * Lalamove issue one and will only book against it. noon Send price from a
   * rate card, so this is null — which is not an error.
   */
  quotation_id: string | null;
  expires_at: string | null;
  fee_charged: number | null;
  /** Counted in `margin` beside `fee_charged`. */
  surcharges: Surcharge[];
  margin: number | null;
  cancels_booking: string | null;
}

/**
 * A complete delivery map. Only one is live; the rest are drafts and history,
 * which is what makes a bad price a one-click rollback.
 */
export interface DeliveryMapVersion {
  id: string;
  name: string;
  notes: string | null;
  is_active: boolean;
  created_at: string;
  activated_at: string | null;
  polygons: DeliveryZone[];
}

/**
 * One page of a version's zones, from `GET /delivery-zones/polygons`.
 *
 * The map now carries ~97 per-area zones, far too many to hand over whole and
 * far too many to scroll as one table — so this endpoint pages, searches, sorts
 * and filters them in SQL. Geometry is deliberately absent: the rows are for
 * pricing, and the outlines are the Map tab's job. `version` echoes which map
 * these rows belong to (the active one when no `version_id` was asked for).
 */
export interface PolygonPage {
  items: DeliveryZone[];
  total: number;
  page: number;
  per_page: number;
  pages: number;
  version: { id: string; name: string; is_active: boolean } | null;
}

/** GeoJSON as the API hands it over — [lng, lat], MultiPolygon, holes after the outline. */
export interface ZoneGeometry {
  type: 'MultiPolygon';
  coordinates: number[][][][];
}

export interface DeliveryZoneShape {
  id: string;
  name: string;
  delivery_fee: number;
  pricing_mode: DeliveryPricingMode;
  free_delivery_eligible: boolean;
  /**
   * The basket that earns free delivery *here*.
   *
   * Per zone, because one national number was simultaneously too high for a
   * bike run inside Sharjah at AED 13 and too low for a car to Jebel Ali at
   * AED 59. Zero is a real value and means free at any basket — Sharjah — and
   * is not the same as the zone making no offer, which is what
   * `free_delivery_eligible` says.
   */
  free_delivery_threshold: number;
  /** The preferred (rank-1) courier — what the "Preferred" map view colours by. */
  fulfilment_provider: FulfilmentProvider;
  display_order: number;
  /**
   * The branches that serve this zone, in rank order, each on its own courier.
   * Drives the per-branch map views: a branch tab colours every zone by that
   * branch's courier for it and greys the zones it does not serve.
   */
  branch_fulfilments: DeliveryZoneBranchFulfilment[];
  geometry: ZoneGeometry;
}

export interface DeliveryZoneBranchFulfilment {
  branch_id: string;
  rank: number;
  fulfilment_provider: FulfilmentProvider;
}

export interface DeliveryZoneMap {
  version: { id: string; name: string } | null;
  zones: DeliveryZoneShape[];
  /** The kitchens any zone on this map is served from — the per-branch tabs. */
  branches: { id: string; reference: string; name: string }[];
  bounds: { min_lat: number; max_lat: number; min_lng: number; max_lng: number } | null;
}

/**
 * A carrier, and the two numbers that decide what a zone of its own is quoted.
 *
 * Only one of them is ever read: `unbatched_promise_kind` says which. A courier
 * we dispatch ourselves leaves when we say so, and the honest answer is minutes
 * from ready; one that collects on its own schedule is one we cannot see, and
 * the only thing we can commit to is a number of days.
 */
export interface Courier {
  code: string;
  name: string;
  unbatched_promise_kind: 'minutes' | 'next_day';
  unbatched_promise_minutes: number | null;
  unbatched_promise_days: number;
  /**
   * How close to the promised time a rider may collect a website order before
   * it is a delayed delivery and its estimate is rebuilt. Null: rebuilt on
   * every pickup.
   */
  delay_window_minutes: number | null;
  is_active: boolean;
  /** Zones on the live map currently carried by this courier. */
  zone_count: number;
  /**
   * True for a marketplace channel (Talabat, Noon Food, Keeta…) — a carrier
   * badge with no delivery promise MM quotes. Its fees are scraped from the
   * channel's own statement, never configured here, so the Estimates screen
   * lists only couriers MM dispatches.
   */
  is_aggregator: boolean;
}

export type CourierWrite = Partial<
  Pick<
    Courier,
    | 'unbatched_promise_kind'
    | 'unbatched_promise_minutes'
    | 'unbatched_promise_days'
    | 'delay_window_minutes'
    | 'is_active'
  >
>;

/** The live map, flattened, plus the settings that apply to every zone in it. */
export interface DeliveryZoneSummary {
  version: { id: string; name: string } | null;
  zones: Array<{
    name: string;
    /** Zero, and meaningless, when `pricing_mode` is `dynamic`. */
    delivery_fee: number;
    pricing_mode: DeliveryPricingMode;
    fulfilment_provider: FulfilmentProvider;
  }>;
  /** The same everywhere — free delivery does not depend on the zone. */
  free_threshold: number;
  default_delivery_fee: number;
  pickup_fee: number;
}

/**
 * The fulfilment side of an order. Admin-only — the storefront is never told
 * which courier is carrying the box.
 */
export interface OrderDelivery {
  provider: FulfilmentProvider;
  /** The carrier as a badge (code, name, logo), built from `provider`, so the
   * fulfilment panel can show a courier logo. */
  courier: CourierBadge | null;
  /**
   * Who the zone originally chose, when that is no longer who is carrying it.
   * Null on all but an order an admin moved onto Lalamove by hand.
   */
  original_provider: FulfilmentProvider | null;
  zone_name: string | null;
  fee_charged: number | null;
  quoted_cost: number | null;
  quoted_currency: string | null;
  quoted_distance_m: number | null;
  cost_total: number | null;
  /** What this delivery cost us, VAT inclusive — the P&L's courier cost. Render
   * this rather than re-deriving it: a third party's quote is never a cost. */
  courier_cost: number | null;
  /** A third party carried it and it is delivered: the cost may be entered. */
  courier_cost_editable: boolean;
  /** The other fees the customer paid alongside delivery (small order fee). */
  surcharges: Surcharge[];
  /** Fee charged plus `surcharges`, minus what the courier cost. Negative loses money. */
  margin: number | null;
  /** The seven digits the driver quotes. Null on a third-party zone. */
  courier_reference: string | null;
  courier_order_id: string | null;
  courier_status: string | null;
  share_link: string | null;
  driver_name: string | null;
  driver_phone: string | null;
  driver_plate: string | null;
  /** When the current driver took the order. */
  driver_assigned_at: string | null;
  /**
   * Which driver this is — 1 for the first, 2 for whoever took over from them.
   * Zero until a courier matches anybody.
   */
  driver_assignment_count: number;
  /**
   * Everyone who held this order before the current driver, oldest first. Empty
   * on the overwhelming majority, which are carried by the driver they started
   * with.
   */
  previous_drivers: PreviousDriver[];
  /**
   * Roughly how far the driver still is from the branch, in kilometres, with
   * the moment that position was true.
   *
   * Null unless a named driver is on the way *to the kitchen*: after collection
   * the number would only grow, and a position the courier has stopped
   * refreshing is withheld rather than shown stale. An estimate — say so
   * wherever it is rendered.
   */
  driver_distance_km: number | null;
  /**
   * Minutes of driving against live traffic. Null where only the straight-line
   * estimate exists — never derived from the distance, because a duration got
   * by dividing a guess by an assumed speed is a guess wearing the clothes of a
   * measurement.
   */
  driver_eta_minutes: number | null;
  driver_location_at: string | null;
  pod_status: string | null;
  pod_image_url: string | null;
  booked_at: string | null;
  picked_up_at: string | null;
  delivered_at: string | null;
  cancelled_at: string | null;
  cancel_reason: string | null;
  last_error: string | null;
  needs_attention: boolean;
}

/** A driver who used to be on this order, and when they stopped being. */
export interface PreviousDriver {
  sequence: number;
  name: string | null;
  phone: string | null;
  plate: string | null;
  assigned_at: string | null;
  replaced_at: string | null;
}

/** One fee the customer paid on top of goods and delivery (`order_surcharges`). */
export interface Surcharge {
  /** The orders column it came from, e.g. `low_order_fee`. */
  code: string;
  label: string;
  amount: number;
}

/** What Lalamove would charge to carry a third-party order, and the margin. */
export interface LalamoveQuote {
  quotation_id: string;
  cost: number;
  currency: string;
  distance_m: number | null;
  /** Five minutes out. Past it the booking is refused and we re-quote. */
  expires_at: string | null;
  /** What the customer paid. Assigning does not change it. */
  fee_charged: number | null;
  /** `fee_charged` plus the order's surcharges, less `cost`. Negative loses money. */
  margin: number | null;
}

/** One transition, with who caused it. Admin only. */
export interface OrderStatusEvent {
  status: OrderStatus;
  previous_status: OrderStatus | null;
  at: string;
  /** `checkout | admin | pos | payment | courier | system | backfill` */
  source: string;
  actor_label: string | null;
  note: string | null;
}

export interface DeliverySettings {
  id: string;
  /** The same in every zone, on purpose. */
  free_delivery_threshold: number;
  pickup_fee: number;
  /** Charged when a pin falls outside every zone we have drawn. */
  default_delivery_fee: number;
  /** The small-basket surcharge. Delivery only, never pickup. */
  low_order_fee: number;
  /**
   * The basket at or below which the surcharge applies, inclusive.
   * Null switches the fee off — distinct from zero, which would charge it on
   * everything.
   */
  low_order_threshold: number | null;
}

// ─── Audit Logs ───────────────────────────────────────────────────────────────

export type AuditAction = 'CREATE' | 'UPDATE' | 'DELETE' | 'STATUS_CHANGE';

export interface AuditLog {
  id: string;
  action: AuditAction;
  entity_type: string;
  entity_id: string;
  entity_label: string;
  admin_id: string;
  admin_email: string;
  changes: Record<string, unknown> | null;
  ip_address: string | null;
  created_at: string;
}

export interface PaginatedAuditLogs {
  items: AuditLog[];
  total: number;
  page: number;
  per_page: number;
  pages: number;
}

// ─── Payment Gateways ─────────────────────────────────────────────────────────

/**
 * A card processor and the terms on which it is sent traffic.
 *
 * The customer never sees any of this. They chose "card"; which of Stripe,
 * Ziina or Paymob settles it is an operations decision, and this is the shape
 * of it.
 */
export interface PaymentGateway {
  code: string;
  name: string;
  /** Whether an operator has switched it on. */
  is_active: boolean;
  /** Lower goes first — both when choosing and when falling back. */
  priority: number;
  /**
   * Whether it may be reached for *automatically* after another gateway failed.
   *
   * Not the same question as `is_active`. A processor with worse rates is a
   * fine deliberate choice and a bad reflex.
   */
  supports_failover: boolean;
  min_amount: number | null;
  max_amount: number | null;
  /** Sends sandbox payments that take test cards and charge nothing. */
  test_mode: boolean;
  /**
   * Whether this *environment* holds credentials for it.
   *
   * Computed on the server, never stored — it is a fact about the running
   * container. A gateway that is not configured cannot be activated, which is
   * what lets the Ziina and Paymob toggles exist on production and do nothing.
   */
  is_configured: boolean;
  /** Whether the router would actually pick it right now. */
  is_routable: boolean;
}

export interface PaymentGatewayUpdate {
  is_active?: boolean;
  priority?: number;
  supports_failover?: boolean;
  min_amount?: number | null;
  max_amount?: number | null;
  test_mode?: boolean;
}

/**
 * What the shop kept on one order. **Admin only.**
 *
 * Its own type rather than fields on `Order`, mirroring the API: what a courier
 * cost and what a processor keeps are not the customer's business, and the
 * separation is what keeps that structural rather than a rule to remember.
 */
export interface OrderEconomics {
  charged: number;
  items_value: number;
  /** Null on a third-party zone — nobody invoices us per order there. */
  courier_cost: number | null;
  /**
   * What the marketplace took — an aggregator order's cost of sale, in place of
   * the courier cost it never has. Null on web/counter, and on a channel whose
   * commission rate is not configured yet.
   */
  aggregator_fee: number | null;
  processing_fee: number;
  /** Whether the fee is the gateway's rate or its invoice. */
  processing_fee_is_estimated: boolean;
  refunded: number;
  /**
   * What can still be handed back on a card order — the goods not yet refunded.
   * The cap the Refund dialog holds the admin's amount against, so the client
   * never mirrors the server's refund arithmetic. Zero once everything
   * refundable has gone back, and on orders this path cannot refund.
   */
  refundable_remaining: number;
  net: number;
  /** Null when the base is zero — a full-discount order has no percentage. */
  margin_on_charged: number | null;
  margin_on_items: number | null;
  /** The goods at menu price, before discount, and net as a share of it. */
  items_before_discount: number;
  cost_cover: number | null;
  /**
   * Whether the order cleared `direct_cost_threshold`. **Three-valued** — null
   * means unknowable (an unconfigured commission rate) and must render as a
   * dash, never a cross: an unfilled rate is not a loss-making order.
   */
  covers_direct_cost: boolean | null;
  direct_cost_threshold: number;
}

/** The outcome of one admin refund on a delivered website order. */
export interface OrderRefundResponse {
  order: Order;
  /** What this refund handed back, as the gateway acknowledged it. */
  refunded_now: number;
  /** The order's cumulative refunded total after this refund. */
  refunded_amount: number;
  /** What is still refundable afterwards — zero on a now-fully-refunded order. */
  refundable_remaining: number;
  /**
   * Whether this refund unwound everything refundable — in which case the order
   * has moved from delivered to cancelled.
   */
  fully_refunded: boolean;
}

// ─── Per-branch availability ──────────────────────────────────────────────────

/**
 * One branch's override of the catalogue, for one product.
 *
 * These tables are exception-only: a row exists where a branch differs, and
 * "no row" means "sells it as the catalogue says". That is why the console
 * indexes them by `product_id + branch_id` and treats a miss as in stock —
 * reading absence as unavailable would show every branch as out of everything.
 */
export interface BranchProductAvailability {
  branch_id: string;
  product_id: string;
  is_in_stock: boolean;
  is_active: boolean;
  price: number | null;
  /**
   * When it comes back, or null for "until somebody puts it back".
   *
   * Only meaningful while `is_in_stock` is false: putting something back clears
   * the clock as well as the flag, and a CHECK constraint refuses a row that is
   * available and still counting down.
   */
  out_of_stock_until: string | null;
  /**
   * Who has it off sale: `staff`, `auto` (a produced good in its active recipe
   * ran out at this branch — the experimental auto-availability pilot), or null
   * while on sale. Mirrors `BranchProductResponse` in `@mm/types`.
   */
  unavailable_source?: 'staff' | 'auto' | null;
  /** A person put an auto-off row back on sale; it stays on until restock. */
  staff_override_until_restock?: boolean;
}

/**
 * One branch's override of the catalogue, for one modifier option.
 *
 * The option-level twin of `BranchProductAvailability` and exactly as
 * exception-only: a row exists where a branch has 86'd one filling/flavour, and
 * "no row" means the option is offered there. Indexed by
 * `modifier_option_id + branch_id`; a miss is in stock.
 */
export interface BranchModifierOptionAvailability {
  branch_id: string;
  modifier_option_id: string;
  is_in_stock: boolean;
  /** When it comes back, or null for "until somebody puts it back". */
  out_of_stock_until: string | null;
  /** `staff`, `auto`, or null while on sale — as `BranchProductAvailability`. */
  unavailable_source?: 'staff' | 'auto' | null;
  staff_override_until_restock?: boolean;
}

/**
 * How long a stockout lasts. The same three the register offers, because they
 * are the same three answers a shop actually gives — and a console that
 * invented a fourth would be describing a state no terminal can produce.
 */
export type StockDuration = 'one_hour' | 'end_of_day' | 'indefinite';

export const STOCK_DURATIONS: { value: StockDuration; label: string }[] = [
  { value: 'one_hour', label: 'For an hour' },
  { value: 'end_of_day', label: 'Until tomorrow' },
  { value: 'indefinite', label: 'Until I put it back' },
];

/**
 * One old URL and where it goes now.
 *
 * `from_path` and `to_path` are stored without a locale prefix — `/cat-brownies`,
 * not `/en/cat-brownies` — and apply to both languages, because a slug rename
 * breaks both at once. A rule that genuinely concerns one language can still be
 * written out in full, and the storefront tries that exact form first.
 */
export interface UrlRedirect {
  id: string;
  from_path: string;
  to_path: string;
  /** Whether everything below `from_path` moves with it — see the model docstring. */
  is_prefix: boolean;
  status_code: 301 | 308;
  is_active: boolean;
  /** 'manual' | 'category_rename' | 'seed'. Renaming a category writes its own. */
  source: string;
  note: string | null;
  hit_count: number;
  last_hit_at: string | null;
  created_at: string;
  updated_at: string;
}


// ─── GrubOps (aggregator out-of-stock sync) ───────────────────────────────────

/** One branch, and whether its stock is mirrored onto the aggregators. */
export interface GrubOpsLocation {
  id: string;
  branch_id: string;
  branch_name: string | null;
  branch_reference: string | null;
  grubops_location_id: string;
  grubops_partner_id: string;
  is_active: boolean;
}

// The item map (our catalogue ↔ theirs) moved to the unified `/item-mappings`
// API and the generated `ItemMapping*` contract types (@mm/types); the old
// hand-written GrubOpsMapping / GrubOpsMappingList / GrubOpsSyncSummary shapes
// were removed with the `/grubops/mappings` endpoints they described.

export interface GrubOpsOrderRow {
  id: string;
  grubops_order_id: string;
  external_id: string | null;
  source_channel: string | null;
  location_id: string | null;
  mm_order_id: string | null;
  mm_order_number: string | null;
  last_grubops_status: string | null;
  last_pushed_status: string | null;
  last_push_error: string | null;
  has_unmapped_lines: boolean;
  created_at: string;
  updated_at: string;
}

export interface GrubOpsOrderList {
  items: GrubOpsOrderRow[];
  total: number;
  error_count: number;
  unmapped_count: number;
}

// ─── Aggregator reconciliation & outlet↔branch mappings ───────────────────────
//
// The row/list/summary/mapping shapes are the generated contract, imported from
// `@mm/types` (`AggregatorReconciliationOut`, `AggregatorReconciliationList`,
// `ReconSummaryRow`, `ReconSummaryOut`, `AggregatorBranchMapOut`,
// `AggregatorBranchMapIn`) by the reconciliation/mappings pages and `lib/api.ts`
// rather than shadowed here (rule 8). The hand-written copies that used to live
// here typed the money fields as `number | null`; on the wire they are
// `string | null` — Decimals serialised as strings — so read them through
// `Number(...)` / `formatCurrency`, which is exactly the drift these duplicates
// carried before they were removed.
//
// The two unions below stay local: the contract types both `match_status` and
// `channel` as a bare `string`, so these are the console's own record of the
// value set — they drive the channel `<Select>` and the match-status
// badge/label lookups, and have no generated counterpart to move onto.

/**
 * Which sides the reconciler could line up.
 *
 * `matched` — both sides present and paired. `unmatched_agg` — an aggregator
 * order with no MM order behind it; `unmatched_mm` — the reverse. `no_maker_side`
 * — neither side could be established, so nothing was compared.
 */
export type ReconMatchStatus = 'matched' | 'unmatched_agg' | 'unmatched_mm' | 'no_maker_side';

/** The five marketplaces a branch can be mapped to — same set the reconciler knows. */
export type BranchMapChannel = 'careem' | 'deliveroo' | 'talabat' | 'noon' | 'keeta';
