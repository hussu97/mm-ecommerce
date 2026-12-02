// Types for the POS domain. Kept separate from `types.ts` so the original
// storefront/admin surface stays easy to read as the POS side grows.

import type { Schemas, paths } from '@mm/types';

export type Translations = Record<string, Record<string, string>>;

// Counter orders are all `pickup` now — the register dropped its order-type
// choice and `dine_in`/`drive_thru` were retired. `delivery` survives for
// online and aggregator orders.
export type OrderType = 'pickup' | 'delivery';
export type PosOrderStatus =
  | 'draft' | 'pending' | 'active' | 'closed'
  | 'declined' | 'void' | 'returned' | 'joined';

export const ORDER_TYPE_LABELS: Record<OrderType, string> = {
  pickup: 'Pickup',
  delivery: 'Delivery',
};

// ─── Configuration ────────────────────────────────────────────────────────────

export interface Branch {
  id: string;
  name: string;
  name_localized: string | null;
  translations: Translations;
  reference: string;
  type: 'restaurant' | 'kitchen' | 'warehouse';
  latitude: number | null;
  longitude: number | null;
  phone: string | null;
  address: string | null;
  address_localized: string | null;
  /** The city, as a customer would name it. Shown on the collection picker. */
  city: string | null;
  city_localized: string | null;
  business_day_start: string;
  inventory_end_of_day_time: string;
  receipt_header: string | null;
  receipt_footer: string | null;
  tax_number: string | null;
  tax_registration_name: string | null;
  tax_group_id: string | null;
  /** What noon Send calls this branch. Null = it cannot dispatch through them. */
  noon_send_outlet_code: string | null;
  /** Optional address revision for that outlet, `addr::…::CODE::2`. */
  noon_send_outlet_address_code: string | null;
  receives_online_orders: boolean;
  /** Whether customers may choose to collect from here. Not implied by the flag above. */
  offers_pickup: boolean;
  /** Whether this branch handles cash and runs a till drawer. Off = cashless kitchen; the POS skips the opening float and end-of-shift cash count. */
  cash_enabled: boolean;
  /** Whether this branch runs the POS. Off = a branch with no till (DSO, Karama); a transfer/return to it is auto-received on its behalf. */
  uses_pos: boolean;
  /** Whether this branch's POS terminals show the read-only Recipes tab (shop-floor reference for how made items are built). Off by default. */
  show_recipes: boolean;
  /** The POS "Sent to kitchen" tab: checks fired, set aside and paid after service. */
  pay_later_checks?: boolean;
  /** Busy mode: when it was turned on; null when trading normally. */
  busy_since?: string | null;
  /** The branch this one returns surplus/expired/damaged stock to. Null = returns not routed from here. */
  return_branch_id: string | null;
  accepts_reservations: boolean;
  reservation_duration: number;
  is_active: boolean;
  display_order: number;
  deleted_at: string | null;
  created_at: string;
  updated_at: string;
}

/**
 * A whole day a branch does not trade.
 *
 * Exceptions only. The shop works seven days a week, so a weekend is a trading
 * day and the only thing that closes a branch is a row somebody wrote.
 *
 * Whole days by design — there are no hour fields and there will not be. A
 * branch that opens late is a trading-hours change; a holiday is the day being
 * gone. The delivery estimate reads these, so adding one moves what every
 * customer in this branch's zones is quoted.
 */
export interface BranchHoliday {
  id: string;
  branch_id: string;
  /** `YYYY-MM-DD`, on the shop's own calendar. */
  holiday_date: string;
  /** Optional label; the date alone closes the branch. */
  name: string | null;
  note: string | null;
  created_at: string;
  updated_at: string;
}

export type BranchHolidayWrite = Pick<BranchHoliday, 'holiday_date' | 'name'> & {
  note?: string | null;
};

/**
 * One open shift on one weekday. `weekday` is 0=Sunday…6=Saturday; times are
 * `HH:MM`. One shift per day — a weekday with no shift is closed.
 */
export interface WeeklyShift {
  weekday: number;
  opens: string;
  closes: string;
}

/**
 * A branch's weekly schedule — the single source of truth for when it trades.
 * Every reader (storefront, POS, delivery estimate) resolves its window from
 * this, and the marketplace hours are mirrored from it.
 */
export interface WeeklyHours {
  branch_id: string;
  shifts: WeeklyShift[];
}

export type WeeklyHoursWrite = { shifts: WeeklyShift[] };

export type ChannelClass = 'counter' | 'website' | 'aggregator';

/**
 * A trade licence, optionally VAT-registered, that orders are booked under.
 * Melting Moments trades under two: Fatema Cake Sweets (brand "Melting Moments
 * Cakes", registered) and Najm AlShamal Coffee Shop LLC (brand "Melting
 * Moments Cafe") at the Barsha counter. The receipt shows the brand + TRN + the
 * entity's logo; the legal name is for records / the VAT return.
 */
// From the generated contract (rule 8): the invoice fields (registered address,
// bank details, CC emails) arrived with custom orders and are only there.
export type LegalEntity = Schemas['LegalEntityResponse'];

export type LegalEntityWrite = Schemas['LegalEntityCreate'];
export type LegalEntityUpdate = Schemas['LegalEntityUpdate'];
/** One issue→expiry cycle of an entity's trade licence (the history is kept). */
export type TradeLicense = Schemas['TradeLicenseResponse'];
export type TradeLicenseWrite = Schemas['TradeLicenseCreate'];
export type TradeLicenseUpdate = Schemas['TradeLicenseUpdate'];
export type LegalEntityDocumentUrl = Schemas['LegalEntityDocumentUrl'];
export type Emirate = TradeLicenseWrite['emirate'];
/** The registration documents besides the licence and VAT certificate —
 *  establishment card, labour company card, chamber, premises permits… */
export type EntityDocumentTypeSpec = Schemas['LegalEntityDocumentTypeSpec'];
export type EntityDocument = Schemas['LegalEntityDocumentResponse'];
export type EntityDocumentCreate = Schemas['LegalEntityDocumentCreate'];
export type EntityDocumentUpdate = Schemas['LegalEntityDocumentUpdate'];
export type EntityDocType = EntityDocumentCreate['doc_type'];
export type EntityFile = Schemas['LegalEntityFileResponse'];
export type EntityFileCreate = Schemas['LegalEntityFileCreate'];
export type EntityFileUpdate = Schemas['LegalEntityFileUpdate'];
export type EntityPaperwork = Schemas['LegalEntityPaperwork'];
export type EntityPaperworkOverview = Schemas['LegalEntityPaperworkOverview'];

/**
 * Which legal entity a (branch, sales channel) trades under. A branch can trade
 * under more than one — Barsha's counter is Najm AlShamal (not VAT-registered)
 * while its website/aggregator sales are Fatema (registered).
 */
export interface BranchChannelTaxConfig {
  id: string;
  branch_id: string;
  channel_class: ChannelClass;
  legal_entity_id: string;
  tax_group_id: string | null;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface BranchChannelTaxConfigWrite {
  channel_class: ChannelClass;
  legal_entity_id: string;
  tax_group_id: string | null;
  is_active: boolean;
}

export type BranchChannelTaxConfigsWrite = {
  configs: BranchChannelTaxConfigWrite[];
};

export interface Tax {
  id: string;
  name: string;
  name_localized: string | null;
  rate: number;
  type: 'inclusive' | 'exclusive';
  is_active: boolean;
  deleted_at: string | null;
}

export interface TaxGroup {
  id: string;
  name: string;
  reference: string | null;
  is_active: boolean;
  is_default: boolean;
  taxes: Tax[];
  combined_rate: number;
  deleted_at: string | null;
}

export type PaymentMethodType = 'cash' | 'card' | 'online' | 'other';

export interface PaymentMethod {
  id: string;
  name: string;
  code: string;
  type: PaymentMethodType;
  auto_open_drawer: boolean;
  allows_tendering: boolean;
  allows_tips: boolean;
  allows_refund: boolean;
  is_active: boolean;
  display_order: number;
  deleted_at: string | null;
}

export interface Charge {
  id: string;
  name: string;
  reference: string | null;
  type: 'percentage' | 'fixed' | 'open';
  value: number;
  is_auto_applied: boolean;
  order_types: string[];
  tax_group_id: string | null;
  is_active: boolean;
  deleted_at: string | null;
}

export type ReasonType = 'void_return' | 'quantity_adjustment' | 'drawer_operation';

export interface Reason {
  id: string;
  name: string;
  type: ReasonType;
  is_active: boolean;
  deleted_at: string | null;
}


// ─── Staff ────────────────────────────────────────────────────────────────────

export interface PermissionEntry {
  slug: string;
  description: string;
}

export interface PermissionCatalogue {
  groups: Record<string, PermissionEntry[]>;
}

export interface Role {
  id: string;
  name: string;
  permissions: string[];
  is_super_admin: boolean;
  is_active: boolean;
  user_count: number;
  deleted_at: string | null;
}

export interface Staff {
  id: string;
  email: string;
  display_name: string | null;
  staff_number: string | null;
  phone: string | null;
  role_id: string | null;
  role_name: string | null;
  branch_ids: string[];
  is_active: boolean;
  is_admin: boolean;
  is_staff: boolean;
  is_driver: boolean;
  has_pin: boolean;
}

// ─── Devices ──────────────────────────────────────────────────────────────────

export type DeviceType = 'cashier' | 'sub_cashier' | 'display' | 'notifier';

export interface Device {
  id: string;
  name: string;
  reference: string;
  type: DeviceType;
  branch_id: string;
  status: 'available' | 'used' | 'disabled';
  pairing_code: string | null;
  pairing_code_expires_at: string | null;
  last_seen_at: string | null;
  /**
   * What the terminal is running, as of `last_seen_at`.
   *
   * Refreshed from the `X-App-*` headers on every request the device makes, so
   * unlike before it describes the build on the iPad now rather than the one it
   * was paired with. Null on a terminal whose build predates those headers.
   */
  app_version: string | null;
  build_number: string | null;
  platform: 'ios' | 'android' | null;
  model_identifier: string | null;
  /**
   * Takes those orders and prints them without anyone pressing Accept. For a
   * kitchen with nobody watching the iPad; a counter terminal leaves it off.
   */
  auto_accept_online_orders: boolean;
  deleted_at: string | null;
}

export interface Printer {
  id: string;
  name: string;
  branch_id: string;
  device_id: string | null;
  role: 'receipt' | 'kitchen' | 'label' | 'report';
  connection: 'lan' | 'bluetooth' | 'usb' | 'airprint' | 'cloud';
  ip_address: string | null;
  port: number;
  paper_width_mm: number;
  characters_per_line: number;
  codepage: string;
  supports_arabic: boolean;
  cut_after_print: boolean;
  has_cash_drawer: boolean;
  copies: number;
  kitchen_flow_id: string | null;
  is_default: boolean;
  is_active: boolean;
  deleted_at: string | null;
}

export interface KitchenFlow {
  id: string;
  branch_id: string;
  name: string;
  order_types: string[];
  category_ids: string[];
  is_default: boolean;
  auto_complete_seconds: number;
  display_order: number;
  is_active: boolean;
  deleted_at: string | null;
}

// ─── Tills ────────────────────────────────────────────────────────────────────

export interface Till {
  id: string;
  branch_id: string;
  device_id: string | null;
  user_id: string;
  business_date: string;
  status: 'open' | 'closed';
  opened_at: string;
  closed_at: string | null;
  opening_amount: number;
  closing_amount: number | null;
  estimated_cash: number;
  variance: number;
  totals: Record<string, unknown>;
}

export interface DrawerOperation {
  id: string;
  till_id: string;
  type: 'pay_in' | 'pay_out' | 'cash_drop' | 'open_drawer' | 'sales' | 'return';
  amount: number;
  notes: string | null;
  recorded_at: string;
}

// ─── Inventory ────────────────────────────────────────────────────────────────

export interface InventoryCategory {
  id: string;
  name: string;
  reference: string | null;
  parent_id: string | null;
  display_order: number;
  is_active: boolean;
  deleted_at: string | null;
}

export interface Warehouse {
  id: string;
  branch_id: string;
  name: string;
  reference: string | null;
  is_default: boolean;
  is_active: boolean;
}

export interface InventoryItem {
  id: string;
  sku: string;
  barcode: string | null;
  name: string;
  category_id: string | null;
  storage_unit: string;
  ingredient_unit: string;
  storage_to_ingredient_factor: number;
  minimum_level: number;
  maximum_level: number;
  par_level: number;
  // Cost is FIFO now: the item's current cost per storage unit, derived from its
  // cost layers (0 until first receipt/production). Not a stored column.
  average_cost: number;
  // The same FIFO cost per *ingredient* unit (average_cost ÷ the storage→ingredient
  // factor), computed server-side so the recipe console prices lines without
  // repeating the conversion.
  ingredient_unit_cost: number;
  yield_percentage: number;
  is_product: boolean;
  kind: 'raw_material' | 'packaging' | 'semi_finished' | 'produced_good' | 'resale_good';
  tracking_mode: 'stocked' | 'phantom';
  storage_zone: string | null;
  count_order: number;
  is_active: boolean;
  deleted_at: string | null;
  // Filled by the items list endpoint: the suppliers that can supply this item.
  suppliers?: ItemSupplierRef[];
}

export interface ItemSupplierRef {
  supplier_id: string;
  supplier_name: string;
}

export interface InventoryLevel {
  id: string;
  item_id: string;
  warehouse_id: string;
  quantity: number;
  average_cost: number;
  last_counted_at: string | null;
  projected_through_sequence: number | null;
  reconciled_at: string | null;
  item_name: string | null;
  item_sku: string | null;
  ingredient_unit: string | null;
  minimum_level: number | null;
  par_level: number | null;
  total_value: number | null;
  is_below_minimum: boolean;
  branch_id: string | null;
  branch_name: string | null;
  warehouse_name: string | null;
}

// Suppliers come from the generated contract (CLAUDE.md §8) — the API never
// returns a deleted supplier, so there is no `deleted_at` here.
export type SupplierContact = Schemas['SupplierContactResponse'];
export type SupplierContactInput = Schemas['SupplierContactInput'];
export type SupplierMappedItem = Schemas['SupplierMappedItem'];
export type Supplier = Schemas['SupplierResponse'];
export type TradeLicenseAuthorityOption = Schemas['TradeLicenseAuthorityOption'];
export type TradeLicenseAuthority = TradeLicenseAuthorityOption['code'];
export type SupplierDocumentUrl = Schemas['SupplierDocumentUrl'];
/** The two registration documents a supplier can carry. */
export type SupplierDocumentKind =
  paths['/api/v1/inventory/suppliers/{supplier_id}/documents/{kind}']['get']['parameters']['path']['kind'];

export interface SupplierItem {
  id: string;
  supplier_id: string;
  item_id: string;
  supplier_sku: string | null;
  lead_time_days: number;
  is_preferred: boolean;
  item_name: string | null;
  item_sku: string | null;
  storage_unit: string | null;
}

export type PurchaseOrderStatus =
  | 'draft' | 'pending' | 'approved' | 'declined' | 'partially_received' | 'closed' | 'voided';

export interface PurchaseOrderItem {
  id: string;
  item_id: string;
  quantity: number;
  received_quantity: number;
  outstanding_quantity: number;
  unit: string;
  entered_total: number;
  vat_amount: number;
  net_total: number;
  unit_cost: number;
  total_cost: number;
  // The receiver's short/excess note, set on receipt when received != ordered.
  variance_reason: string | null;
  item_name: string | null;
  item_sku: string | null;
}

export interface PurchaseOrderMiscItem {
  id: string;
  name: string;
  quantity: number;
  storage_unit: string;
  entered_total: number;
  vat_amount: number;
  net_total: number;
  unit_cost: number;
  category_id: string;
  category_name: string | null;
  // Rent, salary… — only ever present for holders of the restricted permission.
  category_admin_only: boolean;
  // The days the spend covers (inclusive, YYYY-MM-DD); the P&L spreads it over them.
  period_from: string;
  period_to: string;
}

export interface PurchaseOrder {
  id: string;
  reference: string;
  status: PurchaseOrderStatus;
  origin: string;
  supplier_id: string;
  supplier_name: string | null;
  branch_id: string;
  /** The buying entity, frozen from the branch's counter tax config. */
  legal_entity_id?: string | null;
  warehouse_id: string | null;
  business_date: string;
  invoice_date: string | null;
  supplier_reference: string | null;
  invoice_object_key: string | null;
  invoice_url: string | null;
  // Whether an invoice image is attached — set on list rows without signing a URL.
  has_invoice: boolean;
  additional_cost: number;
  subtotal_net: number;
  vat_total: number;
  total_gross: number;
  total_cost: number;
  notes: string | null;
  items: PurchaseOrderItem[];
  misc_items: PurchaseOrderMiscItem[];
  created_at: string;
}

export interface PurchaseOrderItemOption {
  id: string;
  name: string;
  sku: string | null;
}

export interface InventoryTransaction {
  id: string;
  reference: string;
  type: string;
  status: string;
  branch_id: string;
  business_date: string;
  total_cost: number;
  notes: string | null;
  posted_at: string | null;
  // Who posted the transaction, resolved server-side. Null when the poster is
  // unknown or the row predates the field (e.g. a system-generated posting).
  posted_by_name: string | null;
  posting_sequence: number | null;
  source_type: string | null;
  source_id: string | null;
  // Human reference for the source, resolved server-side: the shift report's
  // "name · date", the order number, the transfer/return reference, or
  // "Reversal of …". Null when there is nothing to name.
  source_reference: string | null;
  // Admin path the reference deep-links to (e.g. `/orders/123`,
  // `/inventory/reports/{id}`, `/inventory/transfers/{id}`); null when none.
  source_link: string | null;
  reverses_transaction_id: string | null;
  correction_group_id: string | null;
  created_at: string;
  // The wire shape, not a hand-typed subset: the money and quantity fields are
  // decimal STRINGS, and typing them `number` (as this did) invited the raw
  // `-1200.000000` render this list used to show. Every reader coerces through
  // `formatQuantity`/`Number` (F-ADM-14).
  items: Schemas['TransactionLineResponse'][];
}

// ─── Reports ──────────────────────────────────────────────────────────────────

export interface SalesSummary {
  orders_count: number;
  gross_sales: number;
  discounts: number;
  charges: number;
  returns: number;
  taxes: number;
  net_sales_excl_tax: number;
  rounding: number;
  tips: number;
  net_sales: number;
  average_order_value: number;
  voided_orders: number;
  voided_value: number;
}

export interface SalesBreakdownRow {
  key: string;
  label: string;
  orders?: number;
  quantity?: number;
  net_sales: number;
  discounts: number;
}

// From the generated contract (rule 8); the hand-written copy had drifted (it
// lacked the receipt-language and custom-order settings).
export type BusinessSettings = Schemas['BusinessSettingsResponse'];
export type BusinessSettingsUpdate = Schemas['BusinessSettingsUpdate'];

// ─── VAT ledger report ──────────────────────────────────────────────────────────
//
// The VAT report reads the derived `vat_ledger_entries` cache: per legal entity,
// output VAT collected (sales) versus input VAT recoverable (costs). Mirrors the
// API's `VatLedgerResponse` in `app/schemas/reports.py`.

export type VatDirection = 'output' | 'input';

/** One (legal entity, category, direction) total for the report window. */
export interface VatLedgerRow {
  legal_entity_id: string;
  legal_entity_name: string;
  vat_registered: boolean;
  category: string;
  direction: VatDirection;
  /** Who billed it, on a purchase (`raw_goods`) row — one row per supplier.
   * Null on every other category. */
  supplier_id: string | null;
  supplier_name: string | null;
  net_value: number;
  vat_amount: number;
  gross_value: number;
  // False on an input row whose entity is not VAT-registered — the cost is
  // visible but its VAT is not reclaimable.
  vat_recoverable: boolean;
  source_count: number;
}

/** Rolled-up VAT position for one legal entity over the window. */
export interface VatLedgerEntitySummary {
  legal_entity_id: string;
  legal_entity_name: string;
  vat_registered: boolean;
  output_vat: number;
  input_vat_recoverable: number;
  // output_vat − input_vat_recoverable: owed to the FTA (positive) or reclaimed
  // (negative).
  net_vat_position: number;
}

export interface VatLedgerResponse {
  date_from: string | null;
  date_to: string | null;
  rows: VatLedgerRow[];
  summary: VatLedgerEntitySummary[];
}

// ─── Production orders (transfer & production) ──────────────────────────────────
//
// An admin raises production lines at a source branch (alongside a transfer, or
// on their own). No stock moves at create; the source till produces each line
// later (posting its PRODUCTION movement) or cancels it with a note. The admin
// Production Report reads these back. Mirrors `app/schemas/production.py`.

export type ProductionLineStatus = 'pending' | 'produced' | 'cancelled';

export interface ProductionLine {
  id: string;
  item_id: string;
  item_name: string | null;
  item_sku: string | null;
  // Owner-unit truth (what the ledger and inventory reports show).
  planned_quantity: number;
  produced_quantity: number | null;
  // Recipe basis this line was raised in, and (for a batch line) owner units per
  // batch. The report shows the basis count with the unit conversion.
  basis: 'unit' | 'batch';
  batch_yield: number | null;
  planned_basis_quantity: number | null;
  produced_basis_quantity: number | null;
  unit: string;
  // The item's real unit for this line's basis (g, kg, piece …), resolved from
  // the abstract `unit` kind — shown instead of the literal word "storage".
  display_unit: string | null;
  status: ProductionLineStatus;
  cancel_note: string | null;
  production_transaction_id: string | null;
  // The posted PRODUCTION movement's reference, backfilled for the report.
  production_reference: string | null;
  produced_at: string | null;
  category_name: string | null;
  category_order: number | null;
  // Semi-finished items made just in time for this line and used up by it.
  intermediates?: Schemas['ProductionIntermediateResponse'][];
}

/** The full production order, with its lines — the detail view. */
export interface ProductionOrder {
  id: string;
  reference: string;
  status: string;
  source_branch_id: string;
  source_branch_name: string | null;
  transfer_order_id: string | null;
  business_date: string;
  notes: string | null;
  created_at: string;
  lines: ProductionLine[];
}

/** One row of the admin Production Report list. */
export interface ProductionOrderSummary {
  id: string;
  reference: string;
  status: string;
  source_branch_id: string;
  source_branch_name: string | null;
  business_date: string;
  created_at: string;
  line_count: number;
  produced_count: number;
  cancelled_count: number;
  pending_count: number;
}

export interface ProductionOrderItemInput {
  item_id: string;
  // In the item's recipe basis — batches for a batch recipe, units otherwise.
  quantity: number;
  unit: string;
}

/** One producible item's recipe basis, for the transfer-and-production grid. */
export interface ProducibleItemBasis {
  item_id: string;
  basis: 'unit' | 'batch';
  batch_yield: number | null;
}

/** Body for POST /inventory/production-orders (production-only). */
export interface ProductionOrderCreate {
  source_branch_id: string;
  notes?: string | null;
  client_request_id?: string | null;
  items: ProductionOrderItemInput[];
}
