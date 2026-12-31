import type {
  AdminLoginOptions, AdminPasskey, AdminUserSummary,
  AnalyticsOverview, AuditLog, Category, CmsPage, CustomerBreakdown, DashboardToday, ZoneSalesData,
  FunnelData, ImportResult, Language, Modifier, Order, OrdersPoint, PaginatedAuditLogs,
  CustomOrderEnquiry, PaginatedCustomOrderEnquiries, PaginatedEmailLogs, PaginatedLiveCarts, PaginatedOrders, Product, ProductListResponse,
  PromoCode, Promotion, PromoPerformance, RevenueBreakdown, RevenuePoint, TokenResponse, TopProduct,
  TrafficData, UploadResponse, User, DeliverySettings, SalesChannel,
  DeliveryMapVersion, DeliveryPricingMode, DeliveryZone, DeliveryZoneSummary, FulfilmentProvider, OrderDelivery, OrderEconomics, OrderRefundResponse,
  Courier, CourierWrite, DeliveryZoneMap, PolygonPage,
  PaginatedWebhookLogs, WebhookLogDetail, WebhookLogFacets,
  PaymentGateway, PaymentGatewayUpdate,
  LalamoveQuote, OrderStatusEvent,
  FulfilmentOptions, FulfilmentQuote,
  BranchProductAvailability, BranchModifierOptionAvailability, StockDuration,
  UrlRedirect,
  GrubOpsLocation,
  GrubOpsOrderList,
} from './types';
import type { Schemas, operations } from '@mm/types';
import type {
  PublicKeyCredentialCreationOptionsJSON,
  PublicKeyCredentialRequestOptionsJSON,
} from '@simplewebauthn/browser';
import { loginPathFor } from './auth-redirect';

// Aggregator reconciliation + branch-map shapes come straight from the generated
// contract (rule 8); these aliases keep the friendly names the code below uses.
type ReconList = Schemas['AggregatorReconciliationList'];
export type EmailTemplateOption = Schemas['EmailTemplateOption'];
type ReconSummary = Schemas['ReconSummaryOut'];
type PeriodCharges = Schemas['AggregatorPeriodChargesOut'];
export type OrderPnl = Schemas['OrderPnlResponse'];
export type PnlReport = Schemas['PnlReportResponse'];
export type PnlPurchaseOrders = Schemas['PnlPurchaseOrdersResponse'];
export type ProductCost = Schemas['ProductCostResponse'];
type SyncRunList = Schemas['AggregatorSyncRunList'];
type RunTriggerResult = Schemas['AggregatorRunTriggerOut'];
type RunTriggerInput = Schemas['AggregatorRunTriggerIn'];
type BranchMapRow = Schemas['AggregatorBranchMapOut'];
type BranchMapInput = Schemas['AggregatorBranchMapIn'];
type AggregatorAccount = Schemas['AggregatorAccountPublic'];
type AggregatorAccountInput = Schemas['AggregatorAccountPush'];
type StatementList = Schemas['AggregatorStatementList'];
type InvoiceUrl = Schemas['AggregatorInvoiceUrl'];
type FeesSummary = Schemas['AggregatorFeesSummaryOut'];
type OrderAdminDetails = Schemas['OrderAdminDetails'];
type OrderInventoryConsumption = Schemas['OrderInventoryConsumptionResponse'];
type InventoryTransactionResponse = Schemas['InventoryTransactionResponse'];
type PaginatedCustomers = Schemas['PaginatedCustomers'];
type PaginatedCustomerOrders = Schemas['PaginatedCustomerOrders'];
type CustomerDeliveryAreas = Schemas['CustomerDeliveryAreas'];

// The unified external-system item map (GrubOps + every aggregator) — one table,
// one generic API. Names straight from the generated contract (rule 8).
type ItemMappingList = Schemas['ItemMappingList'];
type ItemMappingResponse = Schemas['ItemMappingResponse'];
type ItemMappingUpdate = Schemas['ItemMappingUpdate'];
type ItemMappingSyncSummary = Schemas['ItemMappingSyncSummary'];

/**
 * Where the API lives, from the browser's point of view.
 *
 * Relative by default, so requests ride the same-origin rewrite in
 * `next.config.ts` (`/api/v1/:path*` → the backend) and the auth cookies stay
 * first-party — the same pattern the storefront uses. The old absolute
 * `http://localhost:8000` fallback went cross-origin in dev while the rewrite
 * sat unused. Production sets `NEXT_PUBLIC_API_URL` explicitly.
 */
export const API_BASE = process.env.NEXT_PUBLIC_API_URL || '/api/v1';

// ─── Error ────────────────────────────────────────────────────────────────────

export class ApiError extends Error {
  /**
   * FastAPI's `detail`, verbatim, when it is not a plain string.
   *
   * Most endpoints raise `HTTPException(400, "some sentence")` and `message` is
   * the whole answer. A few carry structure — an expired Lalamove quotation
   * comes back as `{message, quote}` so the dialog can show the new price
   * instead of asking again blind — and `super(message)` would stringify that
   * to `[object Object]`.
   */
  constructor(
    public status: number,
    message: string,
    public detail?: unknown,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

// ─── Refresh access token ─────────────────────────────────────────────────────

/**
 * One refresh at a time, shared by every caller.
 *
 * When a page fires several requests and the access token has just expired,
 * all of them 401 together. Each used to start its own refresh — the POS
 * bindings even kept a second private copy of this function — and two racing
 * refreshes can rotate the cookie out from under each other, logging the
 * admin out for no reason. Concurrent 401s now await the same in-flight call.
 */
let refreshInFlight: Promise<boolean> | null = null;

function refreshAccessToken(): Promise<boolean> {
  refreshInFlight ??= fetch(`${API_BASE}/auth/refresh`, {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: JSON.stringify({}),
  })
    .then(res => res.ok)
    .finally(() => {
      refreshInFlight = null;
    });
  return refreshInFlight;
}

/**
 * Sign-in calls whose 401 is the answer, not an expired session. A wrong
 * password or passkey comes back 401 "Invalid email or password"; treating it
 * like any other 401 ran a refresh (which also 401s on a signed-out browser)
 * and replaced that message with "Session expired. Please log in again." That is
 * how a mistyped password in Muse's in-app browser read as a broken session
 * (2026-12-15).
 */
const SIGN_IN_PATHS = new Set(['/auth/login', '/auth/admin/passkeys/login/verify']);

export function isSignInPath(path: string): boolean {
  return SIGN_IN_PATHS.has(path.split('?')[0]);
}

// ─── Core fetch ───────────────────────────────────────────────────────────────

/**
 * The one fetch wrapper for the whole console — the ecommerce bindings below
 * and the POS bindings in `pos-api.ts` all go through it. Cookie auth, one
 * 401 refresh-and-retry, and error unwrapping that keeps a structured
 * `detail` intact (an object stringified into a message reads as
 * "[object Object]", which is what the POS side's private copy used to show).
 */
export async function request<T>(path: string, options: RequestInit = {}, _retry = true): Promise<T> {
  const isFormData = options.body instanceof FormData;

  const headers: Record<string, string> = {
    ...(isFormData ? {} : { 'Content-Type': 'application/json' }),
    ...(options.headers as Record<string, string>),
  };

  const res = await fetch(`${API_BASE}${path}`, { ...options, headers, credentials: 'include' });

  if (res.status === 401 && _retry && !isSignInPath(path)) {
    const refreshed = await refreshAccessToken();
    if (refreshed) {
      return request<T>(path, options, false);
    }
    // The session is truly gone (refresh failed). Send the operator to login
    // centrally — carrying where they were so they land back after signing in —
    // rather than leaving each panel to render a dead-end "Session expired" that
    // never recovers (F-ADM). Guarded against SSR and against bouncing the login
    // page off itself; `refreshAccessToken` uses `fetch` directly, so this does
    // not recurse.
    if (
      typeof window !== 'undefined' &&
      !window.location.pathname.startsWith('/login')
    ) {
      window.location.assign(
        loginPathFor(window.location.pathname, window.location.search),
      );
    }
    throw new ApiError(401, 'Session expired. Please log in again.');
  }

  if (!res.ok) {
    const body = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
    const detail = body.detail;
    const message =
      typeof detail === 'string'
        ? detail
        : (detail?.message as string) || `HTTP ${res.status}`;
    throw new ApiError(res.status, message, detail);
  }

  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

/**
 * A binary GET that goes through the same cookie auth and one-shot 401 refresh
 * as `request()`, but returns the raw `Blob` (a file download) rather than JSON.
 * Kept here so a download never re-implements `fetch` in a screen — the drift
 * convention 9 exists to stop (a CSV download that threw on an expired session
 * instead of refreshing).
 */
export async function requestBlob(
  path: string,
  options: RequestInit = {},
  _retry = true,
): Promise<Blob> {
  const res = await fetch(`${API_BASE}${path}`, { ...options, credentials: 'include' });
  if (res.status === 401 && _retry) {
    const refreshed = await refreshAccessToken();
    if (refreshed) return requestBlob(path, options, false);
    if (
      typeof window !== 'undefined' &&
      !window.location.pathname.startsWith('/login')
    ) {
      window.location.assign(
        loginPathFor(window.location.pathname, window.location.search),
      );
    }
    throw new ApiError(401, 'Session expired. Please log in again.');
  }
  if (!res.ok) {
    const body = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
    const detail = (body as { detail?: unknown }).detail;
    const message =
      typeof detail === 'string' ? detail : `HTTP ${res.status}`;
    throw new ApiError(res.status, message, detail);
  }
  return res.blob();
}

// A missing payload is sent as `{}` rather than as no body at all: some POS
// endpoints declare a body model whose fields are all optional, and those
// accept an empty object where they would reject an absent body.
export const api = {
  get:    <T>(path: string)                         => request<T>(path),
  post:   <T>(path: string, data?: unknown)         => request<T>(path, { method: 'POST', body: JSON.stringify(data ?? {}) }),
  put:    <T>(path: string, data?: unknown)         => request<T>(path, { method: 'PUT', body: JSON.stringify(data ?? {}) }),
  patch:  <T>(path: string, data?: unknown)         => request<T>(path, { method: 'PATCH', body: JSON.stringify(data ?? {}) }),
  delete: <T>(path: string)                         => request<T>(path, { method: 'DELETE' }),
  upload: <T>(path: string, formData: FormData)     => request<T>(path, { method: 'POST', body: formData }),
};

// ─── Query strings ────────────────────────────────────────────────────────────

/**
 * The one query-string builder, shared with `pos-api.ts`.
 *
 * `undefined`, `null` and `''` all mean "don't send the filter" — an empty
 * string in a select is "All", not a value the API should see. Strings are
 * trimmed first, so what somebody typed into a search box reaches the API
 * without stray spaces, and a box holding only spaces sends nothing. `false` IS
 * sent: `is_active=false` is the Inactive tab, not the absence of a filter.
 * Arrays repeat the key (`category=a&category=b`), which is how FastAPI reads
 * a multi-value query param.
 */
export function buildQs(
  params?: Record<string, string | number | boolean | string[] | undefined | null>,
): string {
  if (!params) return '';
  const search = new URLSearchParams();
  for (const [k, raw] of Object.entries(params)) {
    const v = typeof raw === 'string' ? raw.trim() : raw;
    if (v === undefined || v === null || v === '') continue;
    if (Array.isArray(v)) v.forEach(item => search.append(k, String(item)));
    else search.set(k, String(v));
  }
  const out = search.toString();
  return out ? `?${out}` : '';
}

// ─── Auth ─────────────────────────────────────────────────────────────────────

export const authApi = {
  login: (email: string, password: string) =>
    api.post<TokenResponse>('/auth/login', { email, password }),
  adminLoginOptions: (email: string) =>
    api.post<AdminLoginOptions>('/auth/admin/login-options', { email }),
  passkeyRegistrationOptions: () =>
    api.post<{ options: PublicKeyCredentialCreationOptionsJSON }>('/auth/admin/passkeys/register/options', {}),
  passkeyRegistrationVerify: (credential: unknown, name?: string) =>
    api.post<AdminPasskey>('/auth/admin/passkeys/register/verify', { credential, name }),
  // `email: null` starts a usernameless sign-in: the browser offers any
  // passkey it holds for this site and the credential names the account.
  passkeyLoginOptions: (email: string | null) =>
    api.post<{ options: PublicKeyCredentialRequestOptionsJSON }>('/auth/admin/passkeys/login/options', { email }),
  passkeyLoginVerify: (email: string | null, credential: unknown) =>
    api.post<TokenResponse>('/auth/admin/passkeys/login/verify', { email, credential }),
  passkeys: () => api.get<AdminPasskey[]>('/auth/admin/passkeys'),
  deletePasskey: (id: string) => api.delete<void>(`/auth/admin/passkeys/${id}`),
  logout: () => api.post<void>('/auth/logout', {}).catch(() => {}),
  me: () => api.get<User>('/auth/me'),
};

// ─── Claude (MCP) connections ────────────────────────────────────────────────
//
// The consent screen of the API's OAuth server and the list of apps acting as
// this user. The authorization request travels as the query string Claude
// sent; the API re-validates every field on both calls.

// The query string is declared as FastAPI query parameters, so it lives on the
// operation rather than among the named schemas.
export type McpAuthorizationParams =
  operations['preview_authorization_api_v1_mcp_authorize_get']['parameters']['query'];
export type McpAuthorizationPreview = Schemas['McpAuthorizationPreview'];
export type McpConnection = Schemas['McpConnectionResponse'];

export const mcpApi = {
  // Not buildQs: it trims and drops empty values, and the preview must judge
  // exactly the request that decide() will send.
  preview: (params: McpAuthorizationParams) =>
    api.get<McpAuthorizationPreview>(
      `/mcp/authorize?${new URLSearchParams(params as Record<string, string>).toString()}`,
    ),
  decide: (params: McpAuthorizationParams, approve: boolean, allowWrite: boolean) =>
    api.post<Schemas['McpAuthorizationRedirect']>('/mcp/authorize', {
      ...params,
      approve,
      allow_write: allowWrite,
    }),
  connections: () => api.get<McpConnection[]>('/mcp/connections'),
  disconnect: (id: string) => api.delete<void>(`/mcp/connections/${id}`),
};

// ─── Categories ───────────────────────────────────────────────────────────────

export const categoriesApi = {
  list: (includeInactive = true) =>
    api.get<Category[]>(`/categories?include_inactive=${includeInactive}`),
  create: (data: Partial<Category>) => api.post<Category>('/categories', data),
  update: (slug: string, data: Partial<Category>) => api.put<Category>(`/categories/${slug}`, data),
  delete: (slug: string) => api.delete<void>(`/categories/${slug}`),
};

// ─── Catalog & hours sync ─────────────────────────────────────────────────────
// Read-only drift report + the per-item sync toggle. Refresh (live read) and
// push (write) are gated server-side and 503 when off; the UI reflects that.
export const catalogSyncApi = {
  status: () => api.get<Schemas['CatalogSyncStatus']>('/catalog-sync/status'),
  drift: (branchId: string, targets?: string) =>
    api.get<Schemas['BranchDriftReport']>(
      `/catalog-sync/drift${buildQs({ branch_id: branchId, targets })}`,
    ),
  refresh: (branchId: string, targets?: string) =>
    api.post<Record<string, unknown>>(
      `/catalog-sync/refresh${buildQs({ branch_id: branchId, targets })}`,
    ),
  push: (target: string, branchId?: string, kind: 'menu' | 'hours' = 'menu') =>
    api.post<Schemas['PushPlan']>(
      `/catalog-sync/push${buildQs({ target, branch_id: branchId, kind })}`,
    ),
  resolveMappings: (target: string) =>
    api.post<Schemas['MappingResolveResult']>(
      `/catalog-sync/mappings/resolve${buildQs({ target })}`,
    ),
  createItem: (data: Schemas['CreateItemRequest']) =>
    api.post<Record<string, unknown>>('/catalog-sync/items', data),
  // The per-product/-category "sync to aggregators" flag was retired — what goes
  // to the marketplaces is membership of the integrator menu (see menuGroupsApi).
  // Weekly hours moved to `branchesApi.weeklyHours` / `.setWeeklyHours`
  // (`/branches/{id}/weekly-hours`) — they are a branch setting, edited in the
  // Branches tab. This surface keeps only the read-only per-channel hours drift.
};

// ─── Menu groups ──────────────────────────────────────────────────────────────

/**
 * What a root is for. A `branch` root is one shop's menu (its terminals render
 * it); the single `integrator` root is the menu pushed to the marketplaces.
 */
export type MenuRootKind = 'branch' | 'integrator';

/** A node of a menu tree, with its descendants nested inside. */
export interface MenuGroupNode {
  id: string;
  name: string;
  name_localized?: string | null;
  reference?: string | null;
  image_url?: string | null;
  root_kind: MenuRootKind;
  branch_id?: string | null;
  root_id?: string | null;
  parent_id?: string | null;
  display_order: number;
  is_active: boolean;
  product_ids: string[];
  /** Members kept on the register but left off the printable menu PDF. */
  pdf_excluded_product_ids?: string[];
  /**
   * Integrator categories only: the branches whose marketplace listings carry
   * this category. Null = every branch.
   */
  marketplace_branch_ids?: string[] | null;
  product_count: number;
  children: MenuGroupNode[];
}

export interface MenuGroupInput {
  name: string;
  name_localized?: string | null;
  /** Only read when creating a root; a child inherits from its parent. */
  root_kind?: MenuRootKind;
  branch_id?: string | null;
  reference?: string | null;
  image_url?: string | null;
  parent_id?: string | null;
  display_order?: number;
  is_active?: boolean;
  product_ids?: string[];
  /** Subset of product_ids to keep off the printable menu PDF. */
  pdf_excluded_product_ids?: string[];
  /**
   * Integrator categories only. Null = sold at every branch (on PATCH, null
   * clears it); a non-empty list limits the category to those branches.
   */
  marketplace_branch_ids?: string[] | null;
}

export const menuGroupsApi = {
  tree: (opts: { includeInactive?: boolean; branchId?: string; rootKind?: MenuRootKind } = {}) => {
    const q = new URLSearchParams();
    q.set('include_inactive', String(opts.includeInactive ?? true));
    if (opts.branchId) q.set('branch_id', opts.branchId);
    if (opts.rootKind) q.set('root_kind', opts.rootKind);
    return api.get<MenuGroupNode[]>(`/menu-groups/tree?${q.toString()}`);
  },
  create: (data: MenuGroupInput) => api.post<MenuGroupNode>('/menu-groups', data),
  update: (id: string, data: Partial<MenuGroupInput>) =>
    api.patch<MenuGroupNode>(`/menu-groups/${id}`, data),
  // Open a new shop's menu as a copy of an existing branch root.
  clone: (id: string, data: { branch_id: string; name?: string }) =>
    api.post<MenuGroupNode>(`/menu-groups/${id}/clone`, data),
  // Takes every group nested underneath it with it.
  delete: (id: string) => api.delete<void>(`/menu-groups/${id}`),
  // The parent's direct children in their new order — every one, exactly once.
  // On the integrator root the API also pushes the category order to Foodics.
  reorder: (parentId: string, groupIds: string[]) =>
    api.post<Schemas['MenuGroupReorderResult']>(`/menu-groups/${parentId}/reorder`, {
      group_ids: groupIds,
    }),
  // Download a print-ready PDF of the group's menu (built live, en|ar).
  downloadPdf: (id: string, lang: 'en' | 'ar', filename: string) =>
    downloadBlob(`/menu-groups/${id}/pdf?lang=${lang}`, filename),
};

// ─── Products ─────────────────────────────────────────────────────────────────

export const productsApi = {
  /**
   * The console manages every product, so these default to `channel: 'all'`.
   *
   * The API defaults to `web` — deliberately, so a forgotten parameter cannot
   * put counter items on a cake website. That default is wrong here in the
   * opposite direction: without this the console could only see the 39
   * web-visible products and had no way to reach the 92 sold only at the till.
   */
  list: (params?: { search?: string; category?: string[]; page?: number; per_page?: number; include_inactive?: boolean; is_active?: boolean; sort?: string; channel?: 'web' | 'pos' | 'all' }) =>
    api.get<ProductListResponse>(`/products${buildQs({ ...params, channel: params?.channel ?? 'all' })}`),
  get: (slug: string) => api.get<Product>(`/products/${slug}`),
  /** Recipe cost vs price for these products (admin-only; never on the public list). */
  costs: (ids: string[]) => api.get<ProductCost[]>(`/products/costs${buildQs({ ids })}`),
  create: (data: object) => api.post<Product>('/products', data),
  update: (slug: string, data: object) => api.put<Product>(`/products/${slug}`, data),
  delete: (slug: string) => api.delete<void>(`/products/${slug}`),
  linkModifier: (slug: string, data: object) => api.post<Product>(`/products/${slug}/modifiers`, data),
  updateModifierLink: (slug: string, modifierId: string, data: Schemas['ProductModifierLinkUpdate']) =>
    api.put<Product>(`/products/${slug}/modifiers/${modifierId}`, data),
  unlinkModifier: (slug: string, modifierId: string) => api.delete<Product>(`/products/${slug}/modifiers/${modifierId}`),

  /**
   * Every branch override in the estate, in one call.
   *
   * The tables are exception-only, so this is a few dozen rows however large
   * the catalogue gets — which is what lets the product list draw a per-branch
   * column without a request per row.
   */
  branchAvailability: () =>
    api.get<BranchProductAvailability[]>('/products/availability'),

  /**
   * Mark a product in or out of stock at one branch, or set its branch price.
   *
   * `duration` only means anything on the way out. Putting something back
   * clears the countdown with the flag, which the API enforces.
   */
  setBranchAvailability: (
    productId: string,
    data: {
      branch_id: string;
      is_in_stock?: boolean;
      is_active?: boolean;
      price?: number;
      duration?: StockDuration;
    },
  ) =>
    api.put<BranchProductAvailability>(`/products/${productId}/availability`, data),

  /**
   * Every modifier-option branch override in the estate, in one call.
   *
   * The option-level twin of `branchAvailability` — exception-only, so a few
   * dozen rows however large the menu — which is what lets the product list say
   * "5 of 8 fillings in stock here" and the edit screen draw its option×branch
   * grid without a request per option.
   */
  modifierAvailability: () =>
    api.get<BranchModifierOptionAvailability[]>('/products/modifier-availability'),

  /**
   * Mark one modifier option in or out of stock at one branch. `duration` only
   * means anything on the way out; putting it back clears the countdown.
   */
  setModifierAvailability: (
    optionId: string,
    data: { branch_id: string; is_in_stock: boolean; duration?: StockDuration },
  ) =>
    api.put<BranchModifierOptionAvailability>(
      `/products/modifier-options/${optionId}/availability`,
      data,
    ),
};

// ─── Modifiers ────────────────────────────────────────────────────────────────

export const modifiersApi = {
  list: (includeInactive = false) => api.get<Modifier[]>(`/modifiers?include_inactive=${includeInactive}`),
  get: (id: string) => api.get<Modifier>(`/modifiers/${id}`),
  create: (data: object) => api.post<Modifier>('/modifiers', data),
  update: (id: string, data: object) => api.put<Modifier>(`/modifiers/${id}`, data),
  delete: (id: string) => api.delete<void>(`/modifiers/${id}`),
  addOption: (modifierId: string, data: object) => api.post<Modifier>(`/modifiers/${modifierId}/options`, data),
  updateOption: (modifierId: string, optionId: string, data: object) => api.put<Modifier>(`/modifiers/${modifierId}/options/${optionId}`, data),
  deleteOption: (modifierId: string, optionId: string) => api.delete<Modifier>(`/modifiers/${modifierId}/options/${optionId}`),
};

// ─── Import ───────────────────────────────────────────────────────────────────

async function uploadCsv(path: string, file: File): Promise<ImportResult> {
  const fd = new FormData();
  fd.append('file', file);
  return api.upload<ImportResult>(path, fd);
}

export const importApi = {
  categories: (file: File) => uploadCsv('/import/categories', file),
  products: (file: File) => uploadCsv('/import/products', file),
  modifiers: (file: File) => uploadCsv('/import/modifiers', file),
  modifierOptions: (file: File) => uploadCsv('/import/modifier-options', file),
  productModifiers: (file: File) => uploadCsv('/import/product-modifiers', file),
  inventoryItems: (file: File) => uploadCsv('/import/inventory-items', file),
  recipes: (file: File) => uploadCsv('/import/recipes', file),
};

// ─── Orders ───────────────────────────────────────────────────────────────────

export const ordersApi = {
  listAll: (params?: {
    status?: string;
    /** Multi-select order statuses (the OR of them). */
    statuses?: string[];
    search?: string;
    /** `online` storefront, `counter` till, `aggregator` marketplace, `custom` custom order. Omit for all. */
    channel?: string;
    /** One carrier by code — a marketplace (`talabat`…) or a courier (`lalamove`…). */
    courier?: string;
    /** Multi-select carrier codes (`counter`, `website_pickup`, `custom`, marketplaces, dispatch couriers). */
    couriers?: string[];
    /** Inclusive day range in the shop's timezone — the dashboard's window. */
    date_from?: string;
    date_to?: string;
    branch_id?: string;
    /** Multi-select fulfilling branches (the OR of them). */
    branch_ids?: string[];
    /** Multi-select legal entities the order was billed under. */
    legal_entity_ids?: string[];
    /** Multi-select product categories; orders holding a line in any of them. */
    category_ids?: string[];
    /** Only the orders that took a loyalty reward. */
    loyalty_reward?: boolean;
    page?: number;
    per_page?: number;
  }) => api.get<PaginatedOrders>(`/orders/admin/all${buildQs(params)}`),
  get: (orderNumber: string) => api.get<Order>(`/orders/${orderNumber}`),
  updateStatus: (orderNumber: string, status: string, admin_notes?: string) =>
    api.put<Order>(`/orders/${orderNumber}/status`, { status, admin_notes }),
  /**
   * Refund a delivered website order, in part or in full. `amount` is in the
   * order currency and is capped server-side at the remaining refundable amount
   * (an over-cap amount is refused, not clamped). When the refund makes the
   * order fully refunded the server moves it delivered → cancelled, and the
   * response's `order`/`fully_refunded` reflect that.
   */
  refund: (orderNumber: string, amount: number, admin_notes?: string) =>
    api.post<OrderRefundResponse>(`/orders/${orderNumber}/refund`, {
      amount,
      admin_notes,
    }),
  /** Fulfilment detail. 404s for pickup orders and anything placed before this existed. */
  getDelivery: (orderNumber: string) =>
    api.get<OrderDelivery>(`/orders/${orderNumber}/delivery`),
  /** The refund cap (`refundable_remaining`) and the order's fee inputs. */
  getEconomics: (orderNumber: string) =>
    api.get<OrderEconomics>(`/orders/${orderNumber}/economics`),
  /** The order's P&L, GMV down to PC3, net of VAT — null when it is not in the
   *  P&L (still in flight, or cancelled without a charge). */
  pnl: (orderNumber: string) => api.get<OrderPnl | null>(`/orders/${orderNumber}/pnl`),
  /** Admin-only enrichment for the details page: the fulfilling branch, the
   *  marketplace payment type, and one unified status timeline (MM lifecycle +
   *  the marketplace's own trace). Empty sections come back null/[] so the page
   *  renders every order type and shows only what exists. */
  details: (orderNumber: string) =>
    api.get<OrderAdminDetails>(`/orders/${orderNumber}/details`),
  /** Immutable stock movements plus the separately labelled analytical recipe tree. */
  inventoryConsumption: (orderId: string) =>
    api.get<OrderInventoryConsumption>(`/orders/${orderId}/inventory-consumption`),
  inventoryReturn: (
    orderId: string,
    disposition: 'restock' | 'waste' | 'no_inventory_effect',
    proportion = '1',
    idempotencyKey = `admin-order-return:${crypto.randomUUID()}`,
  ) => api.post<InventoryTransactionResponse[]>(`/orders/${orderId}/inventory-return`, {
    disposition,
    proportion,
    idempotency_key: idempotencyKey,
  }),
  /** Book the courier again after a failed or abandoned dispatch. */
  dispatchDelivery: (orderNumber: string) =>
    api.post<OrderDelivery>(`/orders/${orderNumber}/delivery/dispatch`),
  /**
   * Ask the courier where this order actually is.
   *
   * For when a status push never arrived. noon Send does not retry a failed
   * webhook and there is nothing to replay, so without this a rider could
   * deliver an order and the shop would still be looking at "assigned"
   * tomorrow. It pulls the live status, the rider's name and number, and walks
   * the order forward exactly as the push would have.
   */
  refreshDelivery: (orderNumber: string) =>
    api.post<OrderDelivery>(`/orders/${orderNumber}/delivery/refresh`),
  /** What a third-party courier charged for a delivered order — the P&L's
   *  courier cost. `cost: null` clears it; VAT inclusive unless told otherwise. */
  setCourierCost: (orderNumber: string, cost: number | null, vat_inclusive: boolean) =>
    api.put<OrderDelivery>(`/orders/${orderNumber}/delivery/courier-cost`, {
      cost,
      vat_inclusive,
    }),

  /**
   * What Lalamove would charge to carry this packed third-party order.
   *
   * Reads nothing and books nothing — it exists so a human sees the number
   * before any money moves. Valid five minutes; `assignLalamove` books at this
   * exact quotation or refuses.
   */
  quoteLalamove: (orderNumber: string) =>
    api.post<LalamoveQuote>(`/orders/${orderNumber}/delivery/lalamove/quote`),

  /**
   * Hand the order to Lalamove at the price just quoted.
   *
   * A 409 means the quote lapsed; its `detail.quote` carries the current price
   * to re-confirm against.
   */
  assignLalamove: (orderNumber: string, quotationId: string) =>
    api.post<OrderDelivery>(`/orders/${orderNumber}/delivery/lalamove/assign`, {
      quotation_id: quotationId,
    }),

  /**
   * Which couriers this order may be moved to, and why the others are refused.
   *
   * Every refusal comes back as a sentence rather than a missing option: a
   * greyed-out button that will not say why is how somebody ends up ringing a
   * courier to ask a question the screen already knew the answer to.
   */
  fulfilmentOptions: (orderNumber: string) =>
    api.get<FulfilmentOptions>(`/orders/${orderNumber}/delivery/fulfilment-options`),

  /**
   * What moving this order to one courier would cost us. Spends nothing.
   *
   * A Lalamove quote carries an id and expires in five minutes; a noon Send one
   * is a rate card and carries no id, which is not an error.
   */
  quoteFulfilment: (orderNumber: string, provider: FulfilmentProvider) =>
    api.post<FulfilmentQuote>(`/orders/${orderNumber}/delivery/fulfilment-quote`, {
      provider,
    }),

  /**
   * Move the order to a different courier.
   *
   * A 409 means the Lalamove quote lapsed; its `detail.quote` carries the
   * current price to re-confirm against.
   */
  reassignFulfilment: (
    orderNumber: string,
    provider: FulfilmentProvider,
    quotationId?: string | null,
  ) =>
    api.post<OrderDelivery>(`/orders/${orderNumber}/delivery/reassign`, {
      provider,
      quotation_id: quotationId ?? null,
    }),

  /**
   * Give up on the courier holding this order, without replacing them.
   *
   * `acknowledged` has to be true when the exposure says a fee is likely — the
   * API refuses otherwise, so that "somebody was told" is a fact rather than a
   * thing the dialog claims.
   */
  abandonBooking: (orderNumber: string, acknowledged: boolean) =>
    api.post<OrderDelivery>(`/orders/${orderNumber}/delivery/abandon-booking`, {
      acknowledged_charge: acknowledged,
    }),

  /** Every status this order has been through, and who moved it. */
  statusEvents: (orderNumber: string) =>
    api.get<OrderStatusEvent[]>(`/orders/${orderNumber}/status-events`),
};

// ─── Delivery zones ───────────────────────────────────────────────────────────

export const deliveryZonesApi = {
  listVersions: () => api.get<DeliveryMapVersion[]>('/delivery-zones/versions'),
  /**
   * One paged, searched, sorted, filtered slice of a version's zones — the
   * ~97-row map is far too long to hand over whole. Defaults to the active
   * version when `version_id` is omitted. Carries no geometry: this is the
   * pricing table, not the map. `updateZone` edits a row in place.
   */
  listPolygons: (params: {
    version_id?: string;
    page?: number;
    per_page?: number;
    search?: string;
    provider?: string;
    branch_id?: string;
    sort?: string;
    direction?: 'asc' | 'desc';
  }) => api.get<PolygonPage>(`/delivery-zones/polygons${buildQs(params)}`),
  summary: () => api.get<DeliveryZoneSummary>('/delivery-zones/summary'),
  /** The three numbers that apply in every zone. */
  getSettings: () => api.get<DeliverySettings>('/delivery-zones/settings'),
  updateSettings: (data: Partial<Pick<DeliverySettings, 'free_delivery_threshold' | 'pickup_fee' | 'default_delivery_fee'>>) =>
    api.put<DeliverySettings>('/delivery-zones/settings', data),
  /** Copy a map into an editable draft. Defaults to copying the live one. */
  createVersion: (data: { name: string; notes?: string; source_version_id?: string }) =>
    api.post<DeliveryMapVersion>('/delivery-zones/versions', data),
  /**
   * Edit a zone's attributes (fee, threshold, courier, alternates, branch,
   * precedence) in place — allowed on the live map too, since a new version is
   * for a change of *geometry*, not for correcting a fee. Older, superseded
   * versions stay read-only.
   */
  updateZone: (
    zoneId: string,
    data: {
      delivery_fee?: number;
      pricing_mode?: DeliveryPricingMode;
      free_delivery_eligible?: boolean;
      fulfilment_provider?: FulfilmentProvider;
      /**
       * Where this zone's orders may be moved when the preferred courier will
       * not carry them. Replaces the list wholesale — the API rejects a courier
       * that is already the zone's own.
       */
      alternate_providers?: FulfilmentProvider[];
      /** Null hands the zone back to the default pickup branch. */
      branch_id?: string | null;
      display_order?: number;
    },
  ) => api.put<DeliveryZone>(`/delivery-zones/polygons/${zoneId}`, data),
  publish: (versionId: string) =>
    api.post<DeliveryMapVersion>(`/delivery-zones/versions/${versionId}/activate`),
  deleteVersion: (versionId: string) =>
    api.delete<void>(`/delivery-zones/versions/${versionId}`),
  geometry: (zoneId: string) =>
    api.get<{ name: string; delivery_fee: number; fulfilment_provider: FulfilmentProvider; geometry: unknown }>(
      `/delivery-zones/polygons/${zoneId}/geometry`,
    ),
  /** Every zone's outline in one call, simplified for drawing. */
  map: (versionId?: string) =>
    api.get<DeliveryZoneMap>(`/delivery-zones/map${versionId ? `?version_id=${versionId}` : ''}`),

  // ── Courier promises ────────────────────────────────────────────────────
  //
  // What each zone is quoted — every noon Send zone, every third-party one, and
  // every Lalamove one. Addressed by courier code, which is the same key the
  // polygons already hold.
  listCouriers: () => api.get<Courier[]>('/delivery-zones/couriers'),
  updateCourier: (code: string, data: CourierWrite) =>
    api.put<Courier>(`/delivery-zones/couriers/${code}`, data),
};

// ─── Analytics ────────────────────────────────────────────────────────────────

type DateParams = { start_date?: string; end_date?: string; group_by?: string };

// ─── Dashboard (home) ─────────────────────────────────────────────────────────

export const profitLossApi = {
  /** GMV → PC1 → PC2 → PC3 per sales channel over an inclusive shop-day window. */
  report: (params: {
    date_from: string;
    date_to: string;
    /** `counter`, `website_delivery`, `website_pickup`, `custom`, or a marketplace code. */
    channels?: string[];
    branch_ids?: string[];
    legal_entity_ids?: string[];
  }) => api.get<PnlReport>(`/profit-loss${buildQs(params)}`),
  /**
   * The window's closed POs' stock (misc lines excluded), less what the P&L's
   * orders have drawn of it to date. No channel filter: stock isn't bought per
   * channel.
   */
  purchaseOrders: (params: {
    date_from: string;
    date_to: string;
    branch_ids?: string[];
    legal_entity_ids?: string[];
  }) => api.get<PnlPurchaseOrders>(`/profit-loss/purchase-orders${buildQs(params)}`),
};

export const dashboardApi = {
  /**
   * The trading day — or any date range — at a glance, every order across every
   * channel, aggregated and rounded server-side. No params: the live current day.
   * A `date_from`/`date_to` pair: that range. An optional `statuses` list narrows
   * every figure and the mix to those order statuses.
   */
  today: (params?: {
    date_from?: string;
    date_to?: string;
    statuses?: string[];
    couriers?: string[];
    branch_ids?: string[];
    legal_entity_ids?: string[];
    /** Multi-select product categories; orders holding a line in any of them. */
    category_ids?: string[];
  }) => api.get<DashboardToday>(`/dashboard/today${buildQs(params)}`),
};

export const analyticsApi = {
  overview: (params?: { start_date?: string; end_date?: string }) =>
    api.get<AnalyticsOverview>(`/analytics/overview${buildQs(params)}`),
  revenue: (params?: DateParams) =>
    api.get<RevenuePoint[]>(`/analytics/revenue${buildQs(params)}`),
  ordersChart: (params?: DateParams) =>
    api.get<OrdersPoint[]>(`/analytics/orders-chart${buildQs(params)}`),
  topProducts: (params?: { start_date?: string; end_date?: string; limit?: number }) =>
    api.get<TopProduct[]>(`/analytics/top-products${buildQs(params)}`),
  funnel: (params?: { start_date?: string; end_date?: string }) =>
    api.get<FunnelData>(`/analytics/funnel${buildQs(params)}`),
  traffic: (params?: { start_date?: string; end_date?: string }) =>
    api.get<TrafficData>(`/analytics/traffic${buildQs(params)}`),
  customers: (params?: { start_date?: string; end_date?: string }) =>
    api.get<CustomerBreakdown>(`/analytics/customers${buildQs(params)}`),
  revenueBreakdown: (params?: { start_date?: string; end_date?: string }) =>
    api.get<RevenueBreakdown>(`/analytics/revenue-breakdown${buildQs(params)}`),
  zones: (params?: { start_date?: string; end_date?: string }) =>
    api.get<ZoneSalesData[]>(`/analytics/zones${buildQs(params)}`),
  promos: (params?: { start_date?: string; end_date?: string }) =>
    api.get<PromoPerformance[]>(`/analytics/promos${buildQs(params)}`),
  /**
   * The baskets people are holding right now.
   *
   * No date range: everything else on the analytics screen answers a question
   * about a period, and this one answers "what is in people's hands", which a
   * start and end date can only get wrong.
   */
  liveCarts: (params?: {
    page?: number;
    per_page?: number;
    search?: string;
    has_email?: boolean;
    min_value?: number;
    idle_minutes_min?: number;
    idle_days_max?: number;
  }) => api.get<PaginatedLiveCarts>(`/analytics/live-carts${buildQs(params)}`),
};

// ─── Customers ────────────────────────────────────────────────────────────────

export const customersApi = {
  list: (params?: {
    search?: string;
    date_from?: string;
    date_to?: string;
    sort_by?: 'order_count' | 'earliest_order_at' | 'latest_order_at' | 'total_revenue' | 'aov';
    sort_direction?: 'asc' | 'desc';
    page?: number;
    per_page?: number;
  }) =>
    api.get<PaginatedCustomers>(`/users/admin/all${buildQs(params)}`),
  orders: (customerId: string, params?: { page?: number; per_page?: number }) =>
    api.get<PaginatedCustomerOrders>(`/users/admin/${customerId}/orders${buildQs(params)}`),
  deliveryAreas: (params?: { search?: string; date_from?: string; date_to?: string }) =>
    api.get<CustomerDeliveryAreas>(`/users/admin/delivery-areas${buildQs(params)}`),
};

// ─── Custom-order enquiries (storefront leads) ──────────────────────────────────

export const customOrderEnquiriesApi = {
  list: (params?: { page?: number; per_page?: number }) =>
    api.get<PaginatedCustomOrderEnquiries>(
      `/admin/custom-orders/enquiries${buildQs(params)}`,
    ),
  /** One enquiry, its photos as short-lived signed links minted for this read. */
  get: (id: string) =>
    api.get<CustomOrderEnquiry>(`/admin/custom-orders/enquiries/${encodeURIComponent(id)}`),
};

// ─── Custom orders (bespoke cakes, `source = 'custom'`) ─────────────────────────
//
// Shapes straight from the generated contract (rule 8). The API prices every
// order and decides which actions are open (`actions`); the screens render both.

export type CustomOrder = Schemas['CustomOrderResponse'];
export type CustomOrderListItem = Schemas['CustomOrderListItem'];
export type CustomOrderCreate = Schemas['CustomOrderCreate'];
export type CustomOrderUpdate = Schemas['CustomOrderUpdate'];
export type CustomOrderContactUpdate = Schemas['CustomOrderContactUpdate'];
export type CustomOrderRecipeLineIn = Schemas['CustomOrderRecipeLineIn'];
export type CustomOrderDeliveryChoice = Schemas['CustomOrderDeliveryChoice'];
export type CustomOrderDeliveryQuotes = Schemas['CustomOrderDeliveryQuotes'];
export type CustomCakeItem = Schemas['CustomCakeItem'];
export type CustomOrdersStatus = Schemas['CustomOrdersStatus'];
export type CustomOrderStatusGroup = 'pending' | 'packed' | 'on_the_way' | 'delivered' | 'cancelled';

const co = (orderNumber: string) => `/admin/custom-orders/${encodeURIComponent(orderNumber)}`;

export const customOrdersApi = {
  /** Whether the channel is configured (branch, product, category). */
  status: () => api.get<CustomOrdersStatus>('/admin/custom-orders/status'),
  /** The items a recipe may use, with the kitchen's on-hand in ingredient units. */
  items: () => api.get<CustomCakeItem[]>('/admin/custom-orders/items'),
  list: (params: {
    status_group?: CustomOrderStatusGroup;
    /** Inclusive delivery-date range, `YYYY-MM-DD`. */
    date_from?: string;
    date_to?: string;
    q?: string;
    page?: number;
    per_page?: number;
  }) =>
    api.get<Schemas['PaginatedCustomOrders']>(`/admin/custom-orders${buildQs(params)}`),
  create: (data: CustomOrderCreate) => api.post<CustomOrder>('/admin/custom-orders', data),
  get: (orderNumber: string) => api.get<CustomOrder>(co(orderNumber)),
  update: (orderNumber: string, data: CustomOrderUpdate) =>
    api.put<CustomOrder>(co(orderNumber), data),
  updateContact: (orderNumber: string, data: CustomOrderContactUpdate) =>
    api.put<CustomOrder>(`${co(orderNumber)}/contact`, data),
  updateRecipe: (orderNumber: string, recipe: CustomOrderRecipeLineIn[]) =>
    api.put<CustomOrder>(`${co(orderNumber)}/recipe`, { recipe }),
  pack: (orderNumber: string) => api.post<CustomOrder>(`${co(orderNumber)}/pack`),
  collected: (orderNumber: string) => api.post<CustomOrder>(`${co(orderNumber)}/collected`),
  cancel: (orderNumber: string) => api.post<CustomOrder>(`${co(orderNumber)}/cancel`),
  deliveryQuotes: (orderNumber: string) =>
    api.get<CustomOrderDeliveryQuotes>(`${co(orderNumber)}/delivery-quotes`),
  chooseDelivery: (orderNumber: string, data: CustomOrderDeliveryChoice) =>
    api.post<CustomOrder>(`${co(orderNumber)}/delivery`, data),
  /** The tax invoice PDF, fetched with the session so it can open as an object URL. */
  invoicePdf: (orderNumber: string) => requestBlob(`${co(orderNumber)}/invoice.pdf`),
  /** Email the invoice to the customer; the legal entity's owners are CC'd. */
  sendInvoice: (orderNumber: string) =>
    api.post<CustomOrder>(`${co(orderNumber)}/invoice/send`),
};

export const adminUsersApi = {
  list: () => api.get<AdminUserSummary[]>('/users/admin/admin-users'),
};

// ─── Promo Codes ──────────────────────────────────────────────────────────────

export const promoApi = {
  list: (includeInactive = false) => api.get<PromoCode[]>(`/promo-codes?include_inactive=${includeInactive}`),
  create: (data: object) => api.post<PromoCode>('/promo-codes', data),
  update: (code: string, data: object) => api.put<PromoCode>(`/promo-codes/${code}`, data),
  delete: (code: string) => api.delete<void>(`/promo-codes/${code}`),
};

// ─── Loyalty programme (website) ──────────────────────────────────────────────

export const loyaltyApi = {
  settings: () => api.get<Schemas['LoyaltySettingsResponse']>('/loyalty/settings'),
  update: (data: Schemas['LoyaltySettingsUpdate']) =>
    api.put<Schemas['LoyaltySettingsResponse']>('/loyalty/settings', data),
};

// ─── Promotions (auto-applied offers, e.g. the standing counter discount) ──────

export const promotionsApi = {
  list: () => api.get<Promotion[]>('/promotions'),
  create: (data: object) => api.post<Promotion>('/promotions', data),
  update: (id: string, data: object) => api.put<Promotion>(`/promotions/${id}`, data),
  /** Completed orders that carried each promotion, against its usage limit. */
  usage: () => api.get<Schemas['PromotionUsageResponse'][]>('/promotions/usage'),
};

// ─── Counter sync (local-first counter checkout) ──────────────────────────────

export const counterSyncApi = {
  /** Synced counter sales needing a look, quarantined sales, and every
   *  terminal's unsynced counts. */
  overview: (params: { branch_id?: string; include_resolved?: boolean } = {}) => {
    const qs = new URLSearchParams();
    if (params.branch_id) qs.set('branch_id', params.branch_id);
    if (params.include_resolved) qs.set('include_resolved', 'true');
    const q = qs.toString();
    return api.get<Schemas['CounterSyncOverview']>(`/pos/counter-sync${q ? `?${q}` : ''}`);
  },
  resolve: (saleId: string, note: string) =>
    api.post<Schemas['CounterQuarantineRow']>(
      `/pos/counter-sync/quarantine/${saleId}/resolve`,
      { note },
    ),
};

// ─── URL Redirects ────────────────────────────────────────────────────────────

export const redirectApi = {
  list: () => api.get<UrlRedirect[]>('/redirects'),
  create: (data: object) => api.post<UrlRedirect>('/redirects', data),
  update: (id: string, data: object) => api.put<UrlRedirect>(`/redirects/${id}`, data),
  delete: (id: string) => api.delete<void>(`/redirects/${id}`),
};

// ─── GrubOps (aggregator out-of-stock sync) ───────────────────────────────────

export const grubopsApi = {
  /** Every branch GrubOps knows, and whether its stock is being mirrored. */
  locations: () => api.get<GrubOpsLocation[]>('/grubops/locations'),
  /** The per-branch switch. Off for a branch whose register is not live yet. */
  updateLocation: (id: string, data: { is_active?: boolean; grubops_location_id?: string }) =>
    api.put<GrubOpsLocation>(`/grubops/locations/${id}`, data),
  /** The ingest log: aggregator orders that came in, and anything that failed. */
  orders: (params: {
    channel?: string;
    errors_only?: boolean;
    unmapped_only?: boolean;
    /** Match on the external id, channel, GrubOps id or status. */
    search?: string;
    /** `recent` (newest first) or `channel` (alphabetical). */
    sort?: 'recent' | 'channel';
    page?: number;
    page_size?: number;
  }) => api.get<GrubOpsOrderList>(`/grubops/orders${buildQs(params)}`),
};

// ─── Item mappings (unified external-system item map) ─────────────────────────

/**
 * The one review queue for every external-system item map — GrubOps and each
 * aggregator, one table behind one generic API. Replaces the old
 * GrubOps-specific `/grubops/mappings` endpoints.
 *
 * `sync` is a GrubOps-only re-read of their menu (`system=grubops`); it only
 * ever adds suggestions and never overwrites an approved or hand-corrected row,
 * only refreshes its display name.
 */
export const itemMappingsApi = {
  list: (params: {
    /** One external system (`grubops`, `keeta`, `deliveroo`, `talabat`, `noon`, `careem`) or omit for all. */
    system?: string;
    approved?: boolean;
    kind?: string;
    /** Match on our name, the external name, or an external id. */
    search?: string;
    /** `queue` (needs-decision first) or `name` (alphabetical by our name). */
    sort?: 'queue' | 'name';
    page?: number;
    page_size?: number;
  }) => api.get<ItemMappingList>(`/item-mappings${buildQs(params)}`),
  update: (id: string, data: ItemMappingUpdate) =>
    api.put<ItemMappingResponse>(`/item-mappings/${id}`, data),
  sync: (system: string) =>
    api.post<ItemMappingSyncSummary>(`/item-mappings/sync${buildQs({ system })}`, {}),
};

// ─── Aggregator reconciliation ────────────────────────────────────────────────

/**
 * The aggregator↔MM order match: what each marketplace says an order was worth
 * against what our books recorded, and where the two disagree.
 *
 * Paginated by `limit`/`offset` rather than `page`/`per_page` — the endpoint
 * answers with `{ items, total }` and the page turns that into pages itself.
 */
export const reconciliationApi = {
  list: (params: {
    channel?: string;
    branch_id?: string;
    match_status?: string;
    /** Only rows the pass flagged — an item, refund, commission or amount discrepancy. */
    flagged?: boolean;
    limit?: number;
    offset?: number;
  }) => api.get<ReconList>(`/aggregators/reconciliation${buildQs(params)}`),
  /** Per-channel roll-up and a grand total, for the stat cards. */
  summary: (params?: { channel?: string; branch_id?: string }) =>
    api.get<ReconSummary>(`/aggregators/reconciliation/summary${buildQs(params)}`),
  /** Non-order charges (a monthly platform/admin fee, a credit, its VAT) — the
   *  cost of being on the platform that per-order recon cannot see. */
  periodCharges: (params?: { channel?: string; date_from?: string; date_to?: string }) =>
    api.get<PeriodCharges>(`/aggregators/reconciliation/period-charges${buildQs(params)}`),
};

// ─── Aggregator settlement invoices + fees/VAT ────────────────────────────────
export const aggregatorInvoicesApi = {
  /** The settlement statements for the Invoices screen — newest period first,
   *  filtered by channel, period-end date range, and whether a document exists. */
  list: (params: {
    channel?: string;
    date_from?: string;
    date_to?: string;
    has_invoice?: boolean;
    limit?: number;
    offset?: number;
  }) => api.get<StatementList>(`/aggregators/statements${buildQs(params)}`),
  /** A short-lived signed URL to download one statement's archived invoice. The
   *  caller opens `url` in a new tab; it expires in an hour. */
  invoiceUrl: (statementId: string) =>
    api.get<InvoiceUrl>(`/aggregators/statements/${statementId}/invoice`),
};

// ─── Aggregator fees & VAT roll-up ────────────────────────────────────────────
export const aggregatorFeesApi = {
  /** Per-channel commission / VAT / gross / net over a date range, with a
   *  combined total — the high-level financial view. */
  summary: (params?: { channel?: string; date_from?: string; date_to?: string }) =>
    api.get<FeesSummary>(`/aggregators/fees/summary${buildQs(params)}`),
};

// ─── Aggregator ingest runs (the Runs table) ──────────────────────────────────
export const aggregatorRunsApi = {
  /** The ingest run trail, newest first, with the total for the filter. */
  list: (params: {
    channel?: string;
    mode?: string;
    status?: string;
    limit?: number;
    offset?: number;
  }) => api.get<SyncRunList>(`/aggregators/runs${buildQs(params)}`),
  /** Kick off an aggregator pass now (the "Run now" button). With no dates it runs
   *  the recent daily pass; with both it backfills that Dubai business-date range
   *  (e.g. to re-pull and correct past days). Returns as soon as it starts; the run
   *  rows land in the list as each channel finishes. */
  trigger: (body?: RunTriggerInput) =>
    api.post<RunTriggerResult>('/aggregators/runs/trigger', body),
};

/** The working-hours fan-out trail (MM → each integrator), newest first — one
 *  row per (branch, channel) push, its dry-run plan or live result, and, on a
 *  failure, why. Read-only; the sync itself runs on the VM (hourly for the
 *  aggregators + Foodics, nightly for Keeta). */
export const hoursRunsApi = {
  list: (
    params: {
      branch_id?: string;
      channel?: string;
      status?: string;
      limit?: number;
      offset?: number;
    } = {},
  ) =>
    api.get<Schemas['BranchHoursSyncRunList']>(
      `/aggregators/hours-runs${buildQs(params)}`,
    ),
};

// ─── Aggregator outlet↔branch mappings ────────────────────────────────────────

/**
 * The outlet↔branch map every aggregator integration reads: which of our
 * branches a marketplace's outlet/brand/company ids point at.
 *
 * `upsert` writes on the pair (`channel`, `branch_id`) — POSTing the same pair
 * again edits that row rather than adding a second, so the console never has to
 * decide between create and update itself. `remove` deletes by row id.
 */
export const branchMapApi = {
  list: (params?: { channel?: string }) =>
    api.get<BranchMapRow[]>(`/aggregators/branch-map${buildQs(params)}`),
  upsert: (data: BranchMapInput) => api.post<BranchMapRow>('/aggregators/branch-map', data),
  remove: (id: string) => api.delete<void>(`/aggregators/branch-map/${id}`),
};

// ─── Aggregator login recipes ─────────────────────────────────────────────────

/**
 * How we sign in to each marketplace: login method (OTP vs not), portal
 * email/password, and the OTP mailbox (per-channel Microsoft Graph app, or
 * IMAP). Secrets are write-only — the GET never returns them. Omit
 * `password` / `mailbox.password` / `mailbox.client_secret` on a later save
 * to keep the stored secret.
 */
export const aggregatorAccountsApi = {
  list: () => api.get<AggregatorAccount[]>('/aggregators/accounts'),
  upsert: (data: AggregatorAccountInput) =>
    api.post<AggregatorAccount>('/aggregators/accounts', data),
};

// ─── Bulk Actions ─────────────────────────────────────────────────────────────

export const bulkApi = {
  updateStatus: (entity: string, ids: string[], is_active: boolean) =>
    api.post<{ updated: number }>(`/bulk/${entity}/status`, { ids, is_active }),
  /**
   * Add or remove one sales channel across a selection.
   *
   * One channel per call: a request carrying the whole list would overwrite
   * the other channel for every product selected, so putting the coffee menu
   * on the register would silently decide whether it belongs on the website.
   */
  updateVisibility: (ids: string[], channel: SalesChannel, enabled: boolean) =>
    api.post<{ updated: number }>('/bulk/products/visibility', { ids, channel, enabled }),
};

// ─── Export ───────────────────────────────────────────────────────────────────

const EXPORT_FILENAMES: Record<string, string> = {
  categories: 'categories.csv',
  products: 'products.csv',
  modifiers: 'modifiers.csv',
  'modifier-options': 'modifier_options.csv',
  'product-modifiers': 'product_modifiers.csv',
  'inventory-items': 'inventory_items.csv',
  recipes: 'recipes.xlsx',
};

/**
 * Fetch a file and hand it to the browser as a download.
 *
 * Goes through the 401 refresh-and-retry that `request()` owns, which the two
 * copies of this block did not: an export started on an expired session threw
 * "Export failed: HTTP 401" instead of refreshing and succeeding, and the
 * admin's only clue was that pressing the button again worked.
 *
 * `request()` itself cannot be used, because it parses the body as JSON and
 * this one is a CSV. So the refresh is shared rather than the whole function.
 */
async function downloadBlob(path: string, filename: string): Promise<void> {
  let res = await fetch(`${API_BASE}${path}`, { credentials: 'include' });

  if (res.status === 401 && (await refreshAccessToken())) {
    res = await fetch(`${API_BASE}${path}`, { credentials: 'include' });
  }
  if (!res.ok) throw new ApiError(res.status, `Export failed: HTTP ${res.status}`);

  const url = URL.createObjectURL(await res.blob());
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

export const exportApi = {
  download: (entity: string) =>
    downloadBlob(`/export/${entity}`, EXPORT_FILENAMES[entity] ?? `${entity}.csv`),
  exportOrders: (params?: { start_date?: string; end_date?: string; status?: string }) =>
    downloadBlob(`/export/orders${buildQs(params)}`, 'orders.csv'),
  /** Every active product's recipe cost vs price + the recipes behind it (xlsx). */
  productCosts: () =>
    downloadBlob('/export/product-costs', `product-costs-${new Date().toISOString().slice(0, 10)}.xlsx`),
};

// ─── Uploads ──────────────────────────────────────────────────────────────────

export const uploadsApi = {
  uploadImage: (file: File, folder = 'products') => {
    const fd = new FormData();
    fd.append('file', file);
    return api.upload<UploadResponse>(`/uploads/image?folder=${folder}`, fd);
  },
  deleteImage: (key: string) => api.delete<void>(`/uploads/image?key=${encodeURIComponent(key)}`),
  /** A signed link that saves a public image (a logo) as `<name>.<ext>`. */
  imageDownloadLink: (url: string, name: string) =>
    api.get<Schemas['ImageDownloadLink']>(
      `/uploads/image/download?url=${encodeURIComponent(url)}&name=${encodeURIComponent(name)}`,
    ),
};

// ─── Languages ─────────────────────────────────────────────────────────────

export const languagesApi = {
  list: () => api.get<Language[]>('/i18n/languages'),
  listAll: () => api.get<Language[]>('/i18n/languages/all'),
  create: (data: Partial<Language>) => api.post<Language>('/i18n/languages', data),
  update: (code: string, data: Partial<Language>) => api.put<Language>(`/i18n/languages/${code}`, data),
  delete: (code: string) => api.delete<void>(`/i18n/languages/${code}`),
};

// ─── CMS ──────────────────────────────────────────────────────────────────────

export const cmsApi = {
  list: () => api.get<CmsPage[]>('/cms/pages'),
  get: (slug: string) => api.get<CmsPage>(`/cms/pages/${slug}`),
  update: (slug: string, content: Record<string, unknown>) =>
    api.put<CmsPage>(`/cms/pages/${slug}`, { content }),
  updateLocale: (slug: string, locale: string, content: Record<string, unknown>) =>
    api.put<CmsPage>(`/cms/pages/${slug}/${locale}`, { content }),
};

// ─── Email Logs ───────────────────────────────────────────────────────────────

export const emailLogsApi = {
  list: (params?: {
    status?: string;
    template?: string;
    recipient?: string;
    order_number?: string;
    date_from?: string;
    date_to?: string;
    page?: number;
    per_page?: number;
  }) => api.get<PaginatedEmailLogs>(`/email-logs/admin/all${buildQs(params)}`),
  /** Every template the backend registers (plus retired keys still in the
   *  table), each with the name to show — the filter's options and the
   *  Template column's labels. */
  templates: () => api.get<EmailTemplateOption[]>('/email-logs/admin/templates'),
};

// ─── Webhook Logs ─────────────────────────────────────────────────────────────

export const webhookLogsApi = {
  list: (params?: {
    provider?: string;
    endpoint?: string;
    event_type?: string;
    order_number?: string;
    external_id?: string;
    // Strings rather than booleans: `buildQs` serialises string | number, and
    // FastAPI parses 'true'/'false' into a bool at the other end.
    matched?: 'true' | 'false';
    errors_only?: 'true';
    date_from?: string;
    date_to?: string;
    page?: number;
    per_page?: number;
  }) => api.get<PaginatedWebhookLogs>(`/webhook-logs${buildQs(params)}`),
  /** The bodies, which the list deliberately does not carry. */
  get: (id: string) => api.get<WebhookLogDetail>(`/webhook-logs/${id}`),
  /** The values actually present, so the filters offer real options. */
  facets: () => api.get<WebhookLogFacets>('/webhook-logs/providers'),
};

// ─── Payment Gateways ─────────────────────────────────────────────────────────

/**
 * The switch that decides which processor takes a card.
 *
 * Changes take effect on the very next checkout — the router re-reads these
 * rows on every request rather than caching them, because the whole point is
 * that an incident is answered now and not on the next deploy.
 */
export const paymentGatewaysApi = {
  list: () => api.get<PaymentGateway[]>('/payment-gateways'),
  update: (code: string, data: PaymentGatewayUpdate) =>
    api.patch<PaymentGateway>(`/payment-gateways/${code}`, data),
};

// ─── Audit Logs ───────────────────────────────────────────────────────────────

export const auditLogsApi = {
  list: (params?: {
    action?: string;
    entity_type?: string;
    admin_id?: string;
    search?: string;
    date_from?: string;
    date_to?: string;
    page?: number;
    per_page?: number;
  }) => api.get<PaginatedAuditLogs>(`/audit-logs${buildQs(params)}`),
  get: (id: string) => api.get<AuditLog>(`/audit-logs/${id}`),
};

// ─── Translations ──────────────────────────────────────────────────────────

export const translationsApi = {
  get: (locale: string) => api.get<Record<string, string>>(`/i18n/translations/${locale}`),
  bulkUpsert: (locale: string, namespace: string, translations: Array<{ key: string; value: string }>) =>
    api.put<{ updated: number }>(`/i18n/translations/${locale}`, { namespace, translations }),
};
