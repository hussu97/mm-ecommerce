// API bindings for the POS domain — endpoint definitions and nothing else.
// The transport (cookie auth, single-flight 401 refresh-and-retry, structured
// error unwrapping, query-string building) lives in `./api` and is shared with
// the ecommerce bindings. This file used to carry a near-verbatim private copy
// of that machinery, whose error handling rendered an object `detail` as
// "[object Object]" and whose second refresh could race the first.

import { api, buildQs, request, requestBlob } from './api';
import type { Schemas } from '@mm/types';
import type {
  Branch, BranchHoliday, BranchHolidayWrite, BusinessSettings, BusinessSettingsUpdate, Charge, Device, DrawerOperation,
  BranchChannelTaxConfig, BranchChannelTaxConfigsWrite,
  LegalEntity, LegalEntityDocumentUrl, LegalEntityUpdate, LegalEntityWrite,
  EntityDocument, EntityDocumentCreate, EntityDocumentTypeSpec, EntityDocumentUpdate,
  EntityFile, EntityFileCreate, EntityFileUpdate, EntityPaperwork, EntityPaperworkOverview,
  TradeLicense, TradeLicenseUpdate, TradeLicenseWrite,
  InventoryCategory, InventoryItem, InventoryLevel, InventoryTransaction,
  KitchenFlow, PaymentMethod,
  PermissionCatalogue, Printer, ProducibleItemBasis, ProductionOrder, ProductionOrderCreate, ProductionOrderSummary,
  PurchaseOrder, PurchaseOrderItemOption,
  Reason, Role, SalesBreakdownRow, SalesSummary, Staff,
  Supplier, SupplierDocumentKind, SupplierDocumentUrl, SupplierItem, Tax, TradeLicenseAuthorityOption,
  TaxGroup, Till, VatLedgerResponse, Warehouse, WeeklyHours, WeeklyHoursWrite,
} from './pos-types';

export type VersionedRecipe = Schemas['VersionedRecipeResponse'];
export type RecipeVersion = Schemas['RecipeVersionResponse'];
export type RecipeDraft = Schemas['RecipeDraftRequest'];
export type RecipeExpansion = Schemas['RecipeExpansionResponse'];
export type RecipeOwnerRow = Schemas['RecipeOwnerRow'];
export type ResetCostFromRecipeResponse = Schemas['ResetCostFromRecipeResponse'];
export type ItemCostLayers = Schemas['ItemCostLayersResponse'];
export type ItemCostHistory = Schemas['ItemCostHistoryResponse'];
export type PurchaseOrderMiscCategory = Schemas['PurchaseOrderMiscCategoryResponse'];
export type PurchaseOrderMiscPeriod = Schemas['PurchaseOrderMiscPeriodResponse'];
export type PurchaseOrderMiscLineEdit = Schemas['PurchaseOrderMiscLineEdit'];
export type RecipeQuoteRequest = Schemas['RecipeQuoteRequest'];
export type RecipeQuote = Schemas['RecipeQuoteResponse'];
export type PaginatedRecipeOwners = Schemas['PaginatedRecipeOwners'];
export type ReportTemplate = Schemas['ReportTemplateResponse'];
export type ReportTemplateWrite = Schemas['ReportTemplateUpsert'];
export type ShiftInventoryReport = Schemas['ShiftReportResponse'];
export type ReportSave = Schemas['ReportSaveRequest'];
export type ProjectionDrift = Schemas['ProjectionDriftResponse'];
export type BranchInventorySettings = Schemas['BranchInventorySettingsResponse'];
export type StockAudit = Schemas['StockAuditRequest'];
export type StockAuditPreview = Schemas['StockAuditPreviewResponse'];
// The parent transfer order (admin-raised, fans out to many branches) and its
// per-branch child leg. `TransferOrder` no longer carries lines directly — it
// rolls up `total_by_item` across its `children`, each a `Transfer`.
export type TransferOrder = Schemas['TransferOrderResponse'];
export type Transfer = Schemas['TransferResponse'];
// A produced-good line raised alongside a transfer. The generated contract does
// not yet carry `production_items` (types are regenerated separately), so it is
// added here by intersection — a produced item, a positive quantity and the same
// transfer unit the row uses ("storage").
export type TransferOrderProductionItem = { item_id: string; quantity: number; unit: string };
export type TransferOrderCreate = Schemas['TransferOrderCreate'] & {
  production_items?: TransferOrderProductionItem[];
};
export type TransferOrderReport = Schemas['TransferOrderReport'];
// The replenishment forecast: guide quantities on the transfer & production form,
// its shadow history (forecast vs actual) and its settings. Read-only guide —
// nothing here creates an order.
export type ReplenishmentForecast = Schemas['ForecastResponse'];
export type ReplenishmentForecastItem = Schemas['ForecastItem'];
export type ReplenishmentForecastLine = Schemas['ForecastBranchLine'];
export type ReplenishmentHistory = Schemas['ForecastHistoryResponse'];
export type ReplenishmentHistoryRow = Schemas['ForecastHistoryRow'];
export type ReplenishmentAccuracy = Schemas['ForecastAccuracy'];
export type ReplenishmentSettings = Schemas['ReplenishmentSettingsResponse'];
export type ReplenishmentSettingsUpdate = Schemas['ReplenishmentSettingsUpdate'];

// ─── Branches & floor plan ────────────────────────────────────────────────────

export const branchesApi = {
  list: (includeDeleted = false) => api.get<Branch[]>(`/branches${buildQs({ include_deleted: includeDeleted })}`),
  get: (id: string) => api.get<Branch>(`/branches/${id}`),
  create: (data: Partial<Branch>) => api.post<Branch>('/branches', data),
  update: (id: string, data: Partial<Branch>) => api.put<Branch>(`/branches/${id}`, data),
  remove: (id: string) => api.delete<void>(`/branches/${id}`),
  /** Busy mode: offline for website and delivery-app orders, with a chip per outlet. */
  busy: (id: string) => api.get<Schemas['BusyStatusResponse']>(`/branches/${id}/busy`),
  setBusy: (id: string, busy: boolean) =>
    api.put<Schemas['BusyStatusResponse']>(`/branches/${id}/busy`, { busy }),
  businessDays: (id: string, limit = 30) => api.get<unknown[]>(`/branches/${id}/business-days${buildQs({ limit })}`),
  closeBusinessDay: (id: string) => api.post<unknown>(`/branches/${id}/business-days/close`),
  sections: (id: string) => api.get<unknown[]>(`/branches/${id}/sections`),

  // ── Weekly hours ────────────────────────────────────────────────────────
  //
  // The branch's per-weekday schedule (one shift a day, no shift = closed) —
  // the source of truth for when it trades. The derived opening window, the
  // delivery estimate and the marketplace hours all follow from it.
  weeklyHours: (id: string) => api.get<WeeklyHours>(`/branches/${id}/weekly-hours`),
  setWeeklyHours: (id: string, data: WeeklyHoursWrite) =>
    api.put<WeeklyHours>(`/branches/${id}/weekly-hours`, data),
  // Derive `opening_from`/`opening_to` from the schedule now (and push to the
  // marketplaces) instead of waiting for the hourly loop.
  syncHours: (id: string) =>
    api.post<Record<string, unknown>>(`/branches/${id}/sync-hours`),

  // ── Per-channel VAT / trade-license configs ───────────────────────────────
  //
  // A branch's VAT treatment and printed identity per sales channel (counter /
  // website / aggregator). A channel with no row trades under the branch's own
  // identity and is VAT-registered — the default. Editing here applies to
  // orders created from the next request; historical orders keep the identity
  // already frozen onto them.
  channelTaxConfigs: (id: string) =>
    api.get<BranchChannelTaxConfig[]>(`/branches/${id}/channel-tax-configs`),
  setChannelTaxConfigs: (id: string, data: BranchChannelTaxConfigsWrite) =>
    api.put<BranchChannelTaxConfig[]>(`/branches/${id}/channel-tax-configs`, data),

  // ── Holidays ────────────────────────────────────────────────────────────
  //
  // Whole days this branch does not trade. Read by the delivery estimate, so
  // these are not decoration on a settings page: adding one moves what every
  // customer in this branch's zones is quoted from the next request onward.
  holidays: (id: string, includePast = false) =>
    api.get<BranchHoliday[]>(`/branches/${id}/holidays${buildQs({ include_past: includePast })}`),
  addHoliday: (id: string, data: BranchHolidayWrite) =>
    api.post<BranchHoliday>(`/branches/${id}/holidays`, data),
  updateHoliday: (holidayId: string, data: Partial<BranchHolidayWrite>) =>
    api.put<BranchHoliday>(`/branches/holidays/${holidayId}`, data),
  removeHoliday: (holidayId: string) =>
    api.delete<void>(`/branches/holidays/${holidayId}`),
};

// ─── Configuration ────────────────────────────────────────────────────────────

export const taxesApi = {
  list: () => api.get<Tax[]>('/taxes'),
  create: (d: Partial<Tax>) => api.post<Tax>('/taxes', d),
  update: (id: string, d: Partial<Tax>) => api.put<Tax>(`/taxes/${id}`, d),
  remove: (id: string) => api.delete<void>(`/taxes/${id}`),
};

export const taxGroupsApi = {
  list: () => api.get<TaxGroup[]>('/tax-groups'),
  create: (d: Record<string, unknown>) => api.post<TaxGroup>('/tax-groups', d),
  update: (id: string, d: Record<string, unknown>) => api.put<TaxGroup>(`/tax-groups/${id}`, d),
  remove: (id: string) => api.delete<void>(`/tax-groups/${id}`),
};

// The trade licences orders are booked under (Fatema / Najm AlShamal). Their
// VAT-registered flag, brand, TRN, invoice title and logo drive the receipt and
// the VAT-by-entity reporting.
export const legalEntitiesApi = {
  list: () => api.get<LegalEntity[]>('/legal-entities'),
  create: (d: LegalEntityWrite) => api.post<LegalEntity>('/legal-entities', d),
  update: (id: string, d: Partial<LegalEntityWrite>) =>
    api.put<LegalEntity>(`/legal-entities/${id}`, d),
  remove: (id: string) => api.delete<void>(`/legal-entities/${id}`),
  /** VAT / e-invoicing details only — a partial update of the entity. */
  updateVat: (id: string, d: LegalEntityUpdate) => api.put<LegalEntity>(`/legal-entities/${id}`, d),

  // Trade-licence history — every issue→expiry cycle, newest first.
  tradeLicenses: (id: string) => api.get<TradeLicense[]>(`/legal-entities/${id}/trade-licenses`),
  createTradeLicense: (id: string, d: TradeLicenseWrite) =>
    api.post<TradeLicense>(`/legal-entities/${id}/trade-licenses`, d),
  updateTradeLicense: (id: string, licenseId: string, d: TradeLicenseUpdate) =>
    api.patch<TradeLicense>(`/legal-entities/${id}/trade-licenses/${licenseId}`, d),
  removeTradeLicense: (id: string, licenseId: string) =>
    api.delete<void>(`/legal-entities/${id}/trade-licenses/${licenseId}`),
  /** Raw bytes to the private bucket; signed on view, never public. */
  uploadTradeLicenseDocument: (id: string, licenseId: string, file: File) =>
    request<TradeLicense>(`/legal-entities/${id}/trade-licenses/${licenseId}/document`, {
      method: 'POST',
      body: file,
      headers: { 'Content-Type': file.type },
    }),
  tradeLicenseDocumentUrl: (id: string, licenseId: string) =>
    api.get<LegalEntityDocumentUrl>(`/legal-entities/${id}/trade-licenses/${licenseId}/document`),
  removeTradeLicenseDocument: (id: string, licenseId: string) =>
    api.delete<TradeLicense>(`/legal-entities/${id}/trade-licenses/${licenseId}/document`),

  uploadVatCertificate: (id: string, file: File) =>
    request<LegalEntity>(`/legal-entities/${id}/vat-certificate`, {
      method: 'POST',
      body: file,
      headers: { 'Content-Type': file.type },
    }),
  vatCertificateUrl: (id: string) =>
    api.get<LegalEntityDocumentUrl>(`/legal-entities/${id}/vat-certificate`),
  removeVatCertificate: (id: string) => api.delete<LegalEntity>(`/legal-entities/${id}/vat-certificate`),

  // Other registration documents (establishment card, labour card, chamber,
  // per-premises permits) — every cycle kept — and free-form other files.
  documentTypes: () => api.get<EntityDocumentTypeSpec[]>('/legal-entities/document-types'),
  documentOverview: () => api.get<EntityPaperworkOverview[]>('/legal-entities/document-overview'),
  paperwork: (id: string) => api.get<EntityPaperwork>(`/legal-entities/${id}/paperwork`),
  createDocument: (id: string, d: EntityDocumentCreate) =>
    api.post<EntityDocument>(`/legal-entities/${id}/documents`, d),
  updateDocument: (id: string, docId: string, d: EntityDocumentUpdate) =>
    api.patch<EntityDocument>(`/legal-entities/${id}/documents/${docId}`, d),
  removeDocument: (id: string, docId: string) => api.delete<void>(`/legal-entities/${id}/documents/${docId}`),
  uploadDocumentFile: (id: string, docId: string, file: File) =>
    request<EntityDocument>(`/legal-entities/${id}/documents/${docId}/file`, {
      method: 'POST',
      body: file,
      headers: { 'Content-Type': file.type },
    }),
  documentFileUrl: (id: string, docId: string) =>
    api.get<LegalEntityDocumentUrl>(`/legal-entities/${id}/documents/${docId}/file`),
  fileCategories: () => api.get<string[]>('/legal-entities/file-categories'),
  createFile: (id: string, d: EntityFileCreate) => api.post<EntityFile>(`/legal-entities/${id}/files`, d),
  updateFile: (id: string, fileId: string, d: EntityFileUpdate) =>
    api.patch<EntityFile>(`/legal-entities/${id}/files/${fileId}`, d),
  removeFile: (id: string, fileId: string) => api.delete<void>(`/legal-entities/${id}/files/${fileId}`),
  uploadFile: (id: string, fileId: string, file: File) =>
    request<EntityFile>(`/legal-entities/${id}/files/${fileId}/file`, {
      method: 'POST',
      body: file,
      headers: { 'Content-Type': file.type },
    }),
  fileUrl: (id: string, fileId: string) =>
    api.get<LegalEntityDocumentUrl>(`/legal-entities/${id}/files/${fileId}/file`),
};

export const paymentMethodsApi = {
  list: () => api.get<PaymentMethod[]>('/payment-methods'),
  create: (d: Partial<PaymentMethod>) => api.post<PaymentMethod>('/payment-methods', d),
  update: (id: string, d: Partial<PaymentMethod>) => api.put<PaymentMethod>(`/payment-methods/${id}`, d),
  remove: (id: string) => api.delete<void>(`/payment-methods/${id}`),
};

export const chargesApi = {
  list: () => api.get<Charge[]>('/charges'),
  create: (d: Partial<Charge>) => api.post<Charge>('/charges', d),
  update: (id: string, d: Partial<Charge>) => api.put<Charge>(`/charges/${id}`, d),
  remove: (id: string) => api.delete<void>(`/charges/${id}`),
};

export const reasonsApi = {
  list: (type?: string) => api.get<Reason[]>(`/reasons${buildQs({ type })}`),
  create: (d: Partial<Reason>) => api.post<Reason>('/reasons', d),
  update: (id: string, d: Partial<Reason>) => api.put<Reason>(`/reasons/${id}`, d),
  remove: (id: string) => api.delete<void>(`/reasons/${id}`),
};

export const kitchenFlowsApi = {
  list: (branchId?: string) => api.get<KitchenFlow[]>(`/kitchen-flows${buildQs({ branch_id: branchId })}`),
  create: (d: Record<string, unknown>) => api.post<KitchenFlow>('/kitchen-flows', d),
  update: (id: string, d: Record<string, unknown>) => api.put<KitchenFlow>(`/kitchen-flows/${id}`, d),
  remove: (id: string) => api.delete<void>(`/kitchen-flows/${id}`),
};

export const businessSettingsApi = {
  get: () => api.get<BusinessSettings>('/business-settings'),
  update: (d: BusinessSettingsUpdate) => api.put<BusinessSettings>('/business-settings', d),
};

// ─── Staff & roles ────────────────────────────────────────────────────────────

export const rolesApi = {
  list: () => api.get<Role[]>('/roles'),
  create: (d: Record<string, unknown>) => api.post<Role>('/roles', d),
  update: (id: string, d: Record<string, unknown>) => api.put<Role>(`/roles/${id}`, d),
  remove: (id: string) => api.delete<void>(`/roles/${id}`),
  permissions: () => api.get<PermissionCatalogue>('/staff/permissions'),
};

export const staffApi = {
  list: (branchId?: string) => api.get<Staff[]>(`/staff${buildQs({ branch_id: branchId })}`),
  get: (id: string) => api.get<Staff>(`/staff/${id}`),
  create: (d: Record<string, unknown>) => api.post<Staff>('/staff', d),
  update: (id: string, d: Record<string, unknown>) => api.put<Staff>(`/staff/${id}`, d),
  deactivate: (id: string) => api.delete<void>(`/staff/${id}`),
};

// ─── Devices & printers ───────────────────────────────────────────────────────

export const devicesApi = {
  list: (branchId?: string) => api.get<Device[]>(`/devices${buildQs({ branch_id: branchId })}`),
  create: (d: Record<string, unknown>) => api.post<Device>('/devices', d),
  update: (id: string, d: Record<string, unknown>) => api.put<Device>(`/devices/${id}`, d),
  remove: (id: string) => api.delete<void>(`/devices/${id}`),
  issuePairingCode: (id: string) => api.post<Device>(`/devices/${id}/pairing-code`),
  unpair: (id: string) => api.post<Device>(`/devices/${id}/unpair`),
};

export const printersApi = {
  list: (params?: { branch_id?: string; device_id?: string; role?: string }) =>
    api.get<Printer[]>(`/printers${buildQs(params)}`),
  create: (d: Record<string, unknown>) => api.post<Printer>('/printers', d),
  update: (id: string, d: Record<string, unknown>) => api.put<Printer>(`/printers/${id}`, d),
  remove: (id: string) => api.delete<void>(`/printers/${id}`),
};

// ─── Tills ────────────────────────────────────────────────────────────────────

export const tillsApi = {
  list: (params?: { branch_id?: string; business_date?: string; status?: string }) =>
    api.get<Till[]>(`/tills${buildQs(params)}`),
  get: (id: string) => api.get<Till>(`/tills/${id}`),
  report: (id: string) => api.get<Record<string, unknown>>(`/tills/${id}/report`),
  drawerOperations: (id: string) => api.get<DrawerOperation[]>(`/tills/${id}/drawer-operations`),
};

// ─── Inventory ────────────────────────────────────────────────────────────────

export const inventoryApi = {
  categories: () => api.get<InventoryCategory[]>('/inventory/categories'),
  createCategory: (d: Record<string, unknown>) => api.post<InventoryCategory>('/inventory/categories', d),
  updateCategory: (id: string, d: Record<string, unknown>) => api.put<InventoryCategory>(`/inventory/categories/${id}`, d),
  removeCategory: (id: string) => api.delete<void>(`/inventory/categories/${id}`),

  items: (params?: { search?: string; category_id?: string; include_inactive?: boolean }) =>
    api.get<InventoryItem[]>(`/inventory/items${buildQs(params)}`),
  createItem: (d: Record<string, unknown>) => api.post<InventoryItem>('/inventory/items', d),
  updateItem: (id: string, d: Record<string, unknown>) => api.put<InventoryItem>(`/inventory/items/${id}`, d),
  removeItem: (id: string) => api.delete<void>(`/inventory/items/${id}`),

  levels: (params?: {
    branch_id?: string;
    warehouse_id?: string;
    category_id?: string;
    search?: string;
    below_minimum_only?: boolean;
    limit?: number;
  }) => api.get<InventoryLevel[]>(`/inventory/levels${buildQs(params)}`),

  warehouses: (branchId?: string) => api.get<Warehouse[]>(`/inventory/warehouses${buildQs({ branch_id: branchId })}`),
  createWarehouse: (d: Record<string, unknown>) => api.post<Warehouse>('/inventory/warehouses', d),

  suppliers: (params?: { include_inactive?: boolean }) =>
    api.get<Supplier[]>(`/inventory/suppliers${buildQs(params)}`),
  createSupplier: (d: Record<string, unknown>) => api.post<Supplier>('/inventory/suppliers', d),
  updateSupplier: (id: string, d: Record<string, unknown>) => api.put<Supplier>(`/inventory/suppliers/${id}`, d),
  removeSupplier: (id: string) => api.delete<void>(`/inventory/suppliers/${id}`),
  deactivateSupplier: (id: string) => api.post<Supplier>(`/inventory/suppliers/${id}/deactivate`, {}),
  reactivateSupplier: (id: string) => api.post<Supplier>(`/inventory/suppliers/${id}/reactivate`, {}),
  tradeLicenseAuthorities: () =>
    api.get<TradeLicenseAuthorityOption[]>('/inventory/suppliers/trade-license-authorities'),
  /** Upload the VAT (TRN) certificate or the trade licence — raw bytes, private bucket. */
  uploadSupplierDocument: (id: string, kind: SupplierDocumentKind, file: File) =>
    request<Supplier>(`/inventory/suppliers/${id}/documents/${kind}`, {
      method: 'POST',
      body: file,
      headers: { 'Content-Type': file.type },
    }),
  /** A short-lived signed URL to view one supplier document. */
  supplierDocumentUrl: (id: string, kind: SupplierDocumentKind) =>
    api.get<SupplierDocumentUrl>(`/inventory/suppliers/${id}/documents/${kind}`),
  removeSupplierDocument: (id: string, kind: SupplierDocumentKind) =>
    api.delete<Supplier>(`/inventory/suppliers/${id}/documents/${kind}`),
  supplierItems: (id: string) => api.get<SupplierItem[]>(`/inventory/suppliers/${id}/items`),
  setSupplierItems: (id: string, items: unknown[]) =>
    api.put<SupplierItem[]>(`/inventory/suppliers/${id}/items`, items),
  itemCostLayers: (itemId: string, branchId?: string) =>
    api.get<ItemCostLayers>(`/inventory/items/${itemId}/cost-layers${buildQs({ branch_id: branchId })}`),
  itemCostHistory: (itemId: string, branchId: string, page: number, perPage: number, types?: string[]) =>
    api.get<ItemCostHistory>(
      `/inventory/items/${itemId}/cost-history${buildQs({ branch_id: branchId, page, per_page: perPage, type: types })}`,
    ),
  resetCostFromRecipe: (itemId: string) =>
    api.post<ResetCostFromRecipeResponse>(`/inventory/items/${itemId}/reset-cost-from-recipe`, {}),

  transactions: (params?: { branch_id?: string; type?: string; status?: string; business_date?: string; search?: string; limit?: number; offset?: number }) =>
    api.get<InventoryTransaction[]>(`/inventory/transactions${buildQs(params)}`),
  getTransaction: (id: string) =>
    api.get<InventoryTransaction>(`/inventory/transactions/${id}`),
  createTransaction: (d: Record<string, unknown>, post = true) =>
    api.post<InventoryTransaction>(`/inventory/transactions${buildQs({ post })}`, d),
  adjust: (d: Record<string, unknown>) => api.post<InventoryTransaction>('/inventory/transactions/adjust', d),

  purchaseOrders: (params?: {
    branch_id?: string;
    supplier_id?: string;
    status?: string;
    date_from?: string;
    date_to?: string;
    item_id?: string;
    misc_category_id?: string;
  }) => api.get<PurchaseOrder[]>(`/inventory/purchase-orders${buildQs(params)}`),
  purchaseOrderItemOptions: (params?: { branch_id?: string }) =>
    api.get<PurchaseOrderItemOption[]>(
      `/inventory/purchase-orders/item-options${buildQs(params)}`,
    ),
  // Returns the filtered workbook as a Blob; the caller triggers the download.
  exportPurchaseOrders: (params?: {
    branch_id?: string;
    supplier_id?: string;
    status?: string;
    date_from?: string;
    date_to?: string;
    item_id?: string;
    misc_category_id?: string;
  }): Promise<Blob> =>
    requestBlob(`/inventory/purchase-orders/export${buildQs(params)}`),
  purchaseOrder: (id: string) => api.get<PurchaseOrder>(`/inventory/purchase-orders/${id}`),
  createPurchaseOrder: (d: Record<string, unknown>) => api.post<PurchaseOrder>('/inventory/purchase-orders', d),
  // Draft lines priced against each item's latest received purchase and its
  // current average cost — the new-PO form's comparison. Writes nothing.
  checkPurchaseLineCosts: (lines: Schemas['PurchaseLineCostCheckLine'][]) =>
    api.post<Schemas['PurchaseLineCostCheck'][]>('/inventory/purchase-orders/line-cost-check', { lines }),
  updatePurchaseOrder: (id: string, d: Record<string, unknown>) =>
    api.put<PurchaseOrder>(`/inventory/purchase-orders/${id}`, d),
  submitPurchaseOrder: (id: string) => api.post<PurchaseOrder>(`/inventory/purchase-orders/${id}/submit`),
  approvePurchaseOrder: (id: string) => api.post<PurchaseOrder>(`/inventory/purchase-orders/${id}/approve`),
  declinePurchaseOrder: (id: string) => api.post<PurchaseOrder>(`/inventory/purchase-orders/${id}/decline`),
  voidPurchaseOrder: (id: string, reason: string) =>
    api.post<PurchaseOrder>(`/inventory/purchase-orders/${id}/void`, { reason }),
  receivePurchaseOrder: (
    id: string,
    lines: Array<{ purchase_order_item_id: string; quantity: number; variance_reason?: string | null }>,
  ) => api.post<InventoryTransaction | null>(`/inventory/purchase-orders/${id}/receive`, { lines }),
  editPurchaseOrderMiscLine: (id: string, lineId: string, d: PurchaseOrderMiscLineEdit) =>
    api.patch<PurchaseOrder>(`/inventory/purchase-orders/${id}/misc-items/${lineId}`, d),

  // Misc-line categories and period presets (Purchase Orders → Misc tabs).
  miscCategories: (params?: { include_deleted?: boolean }) =>
    api.get<PurchaseOrderMiscCategory[]>(`/inventory/po-misc-categories${buildQs(params)}`),
  createMiscCategory: (d: Record<string, unknown>) =>
    api.post<PurchaseOrderMiscCategory>('/inventory/po-misc-categories', d),
  updateMiscCategory: (id: string, d: Record<string, unknown>) =>
    api.put<PurchaseOrderMiscCategory>(`/inventory/po-misc-categories/${id}`, d),
  removeMiscCategory: (id: string) => api.delete<void>(`/inventory/po-misc-categories/${id}`),
  restoreMiscCategory: (id: string) =>
    api.post<PurchaseOrderMiscCategory>(`/inventory/po-misc-categories/${id}/restore`, {}),
  miscPeriods: () => api.get<PurchaseOrderMiscPeriod[]>('/inventory/po-misc-periods'),
  createMiscPeriod: (d: Record<string, unknown>) =>
    api.post<PurchaseOrderMiscPeriod>('/inventory/po-misc-periods', d),
  updateMiscPeriod: (id: string, d: Record<string, unknown>) =>
    api.put<PurchaseOrderMiscPeriod>(`/inventory/po-misc-periods/${id}`, d),
  removeMiscPeriod: (id: string) => api.delete<void>(`/inventory/po-misc-periods/${id}`),

  uploadPurchaseOrderInvoice: (id: string, file: File) =>
    request<PurchaseOrder>(`/inventory/purchase-orders/${id}/invoice`, {
      method: 'POST',
      body: file,
      headers: { 'Content-Type': file.type },
    }),

  recipeOwners: (
    ownerKind: string,
    params: { search?: string; active?: string; recipe?: string; sort?: string; sort_dir?: string; branch_id?: string },
    page: number,
    perPage: number,
  ) =>
    api.get<PaginatedRecipeOwners>(
      `/inventory/recipe-owners/${ownerKind}${buildQs({ ...params, page, per_page: perPage })}`,
    ),

  recipeQuote: (data: RecipeQuoteRequest) => api.post<RecipeQuote>('/inventory/recipes-v2/quote', data),
  versionedRecipe: (ownerKind: string, ownerId: string) =>
    api.get<VersionedRecipe>(`/inventory/recipes-v2/${ownerKind}/${ownerId}`),
  saveRecipeDraft: (ownerKind: string, ownerId: string, data: RecipeDraft) =>
    api.put<RecipeVersion>(`/inventory/recipes-v2/${ownerKind}/${ownerId}/draft`, data),
  activateRecipe: (versionId: string) =>
    api.post<RecipeVersion>(`/inventory/recipes-v2/versions/${versionId}/activate`),
  expandRecipe: (ownerKind: string, ownerId: string, multiplier = '1') =>
    api.post<RecipeExpansion>(`/inventory/recipes-v2/${ownerKind}/${ownerId}/expand`, { multiplier }),
  previewRecipeVersion: (versionId: string, multiplier = '1') =>
    api.post<RecipeExpansion>(`/inventory/recipes-v2/versions/${versionId}/preview`, { multiplier }),
  projectionDrift: (branchId: string) =>
    api.get<ProjectionDrift[]>(`/inventory/projection-drift${buildQs({ branch_id: branchId })}`),
  rebuildProjection: (branchId: string) =>
    api.post<ProjectionDrift[]>(`/inventory/projection-rebuild${buildQs({ branch_id: branchId })}`),
  previewStockAudit: (data: StockAudit) =>
    api.post<StockAuditPreview>('/inventory/stock-audits/preview', data),
  previewStockAuditFile: (branchId: string, file: File) => {
    const body = new FormData();
    body.append('file', file);
    return api.upload<StockAuditPreview>(
      `/inventory/stock-audits/file-preview${buildQs({ branch_id: branchId })}`,
      body,
    );
  },
  applyStockAudit: (data: StockAudit) =>
    api.post<StockAuditPreview>('/inventory/stock-audits/apply', data),
  reportTemplates: (branchId?: string) =>
    api.get<ReportTemplate[]>(`/inventory/report-templates${buildQs({ branch_id: branchId })}`),
  createReportTemplate: (data: ReportTemplateWrite) =>
    api.post<ReportTemplate>('/inventory/report-templates', data),
  updateReportTemplate: (id: string, data: ReportTemplateWrite) =>
    api.put<ReportTemplate>(`/inventory/report-templates/${id}`, data),
  deactivateReportTemplate: (id: string) =>
    api.post<ReportTemplate>(`/inventory/report-templates/${id}/deactivate`, {}),
  shiftReports: (params?: { branch_id?: string; status?: string }) =>
    api.get<ShiftInventoryReport[]>(`/inventory/shift-reports${buildQs(params)}`),
  shiftReport: (id: string) =>
    api.get<ShiftInventoryReport>(`/inventory/shift-reports/${id}`),
  editReport: (id: string, data: ReportSave) =>
    api.put<ShiftInventoryReport>(`/inventory/reports/${id}`, data),
  approveReport: (id: string) =>
    api.post<ShiftInventoryReport>(`/inventory/reports/${id}/approve`, {}),
  rejectReport: (id: string, reason: string) =>
    api.post<ShiftInventoryReport>(`/inventory/reports/${id}/reject`, { reason }),
  addReportComment: (id: string, body: string) =>
    api.post<ShiftInventoryReport>(`/inventory/shift-reports/${id}/comments`, { body }),
  branchSettings: (branchId: string) =>
    api.get<BranchInventorySettings>(`/inventory/branch-settings/${branchId}`),
  updateBranchSettings: (branchId: string, data: Partial<BranchInventorySettings>) =>
    api.patch<BranchInventorySettings>(`/inventory/branch-settings/${branchId}`, data),

  // ── Inter-branch stock transfers ──────────────────────────────────────────
  // Transfer ORDERS are the admin-raised parents: one source branch fanning out
  // to many destinations. Creating one moves no stock (status `pending`); the
  // source's POS marks each child sent and the destinations receive. The log
  // and detail pages read these; creation is admin-only from the console.
  transferOrders: (params?: { source_branch_id?: string; status?: string; limit?: number }) =>
    api.get<TransferOrder[]>(`/inventory/transfer-orders${buildQs(params)}`),
  transferOrder: (id: string) =>
    api.get<TransferOrder>(`/inventory/transfer-orders/${id}`),
  createTransferOrder: (body: TransferOrderCreate) =>
    api.post<TransferOrder>('/inventory/transfer-orders', body),
  // Voids every leg not yet sent; sent/received legs are kept. Moves no stock
  // beyond reversing a create-time shortfall top-up that will now never ship.
  cancelTransferOrder: (id: string) =>
    api.post<TransferOrder>(`/inventory/transfer-orders/${id}/cancel`, {}),
  transferOrderReport: (id: string) =>
    api.get<TransferOrderReport>(`/inventory/transfer-orders/${id}/report`),

  // Every inventory item that produces something (has a recipe). The transfer-
  // and-production grid gates its "qty to produce" input on this set.
  producibleItemIds: () => api.get<string[]>('/inventory/producible-item-ids'),

  // The recipe basis (unit/batch + batch_yield) of every producible item, so the
  // grid can key production in batches and show the live "= N units" conversion.
  producibleItemBases: () =>
    api.get<ProducibleItemBasis[]>('/inventory/producible-item-bases'),

  // Production ORDERS: produced-good work raised at a source branch, either
  // alongside a transfer (on the transfer order) or on their own (here). Creating
  // one moves no stock; the source's till produces or cancels each line. The
  // admin Production Report reads these back.
  createProductionOrder: (body: ProductionOrderCreate) =>
    api.post<ProductionOrder>('/inventory/production-orders', body),
  productionOrders: (params?: { source_branch_id?: string; status?: string; date_from?: string; date_to?: string }) =>
    api.get<ProductionOrderSummary[]>(`/inventory/production-orders${buildQs(params)}`),
  productionOrder: (id: string) =>
    api.get<ProductionOrder>(`/inventory/production-orders/${id}`),
};

// ─── Reports ──────────────────────────────────────────────────────────────────

type Window = { branch_id?: string; date_from?: string; date_to?: string };

export type DailySalesEmailResult = {
  subject: string;
  rows: number;
  sent: { recipient: string; status: string; error: string | null }[];
};

export const posReportsApi = {
  salesSummary: (w: Window) => api.get<SalesSummary>(`/pos/reports/sales/summary${buildQs(w)}`),
  salesBy: (dimension: string, w: Window, limit = 100) =>
    api.get<SalesBreakdownRow[]>(`/pos/reports/sales/by${buildQs({ dimension, limit, ...w })}`),
  sendDailyEmail: (body: { date_from: string; date_to: string; recipients: string[] }) =>
    api.post<DailySalesEmailResult>('/pos/reports/sales/daily-email', body),
  vatLedger: (params: {
    date_from?: string;
    date_to?: string;
    legal_entity_id?: string;
    legal_entity_ids?: string[];
  }) =>
    api.get<VatLedgerResponse>(`/pos/reports/vat-ledger${buildQs(params)}`),
  voidsReturns: (w: Window) => api.get<Record<string, unknown>[]>(`/pos/reports/voids-returns${buildQs(w)}`),
  tills: (w: Window) => api.get<Record<string, unknown>[]>(`/pos/reports/tills${buildQs(w)}`),
  drawerOperations: (w: Window) => api.get<Record<string, unknown>[]>(`/pos/reports/drawer-operations${buildQs(w)}`),
};

// ─── Replenishment forecast ───────────────────────────────────────────────────

export const replenishmentApi = {
  forecast: (params: { source_branch_id?: string }) =>
    api.get<ReplenishmentForecast>(`/inventory/replenishment/forecast${buildQs(params)}`),
  history: (params: { date_from?: string; date_to?: string; branch_id?: string; item_id?: string; kind?: string; mode?: string }) =>
    api.get<ReplenishmentHistory>(`/inventory/replenishment/history${buildQs(params)}`),
  settings: () => api.get<ReplenishmentSettings>('/inventory/replenishment/settings'),
  updateSettings: (body: ReplenishmentSettingsUpdate) =>
    api.put<ReplenishmentSettings>('/inventory/replenishment/settings', body),
};
