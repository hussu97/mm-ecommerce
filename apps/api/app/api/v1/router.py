from fastapi import APIRouter

from .addresses import router as addresses_router
from .aggregators import router as aggregators_router
from .analytics import router as analytics_router
from .audit_logs import router as audit_logs_router
from .auth import router as auth_router
from .blog import router as blog_router

# POS domain
from .branches import router as branches_router
from .bulk import router as bulk_router
from .business_settings import router as business_settings_router
from .cart import router as cart_router
from .catalog_sync import router as catalog_sync_router
from .categories import router as categories_router
from .cms import router as cms_router
from .compliance import router as compliance_router
from .custom_order_enquiries import (
    admin_router as custom_order_enquiries_admin_router,
)
from .custom_order_enquiries import (
    router as custom_order_enquiries_router,
)
from .custom_orders import router as custom_orders_admin_router
from .dashboard import router as home_dashboard_router
from .delivery import router as delivery_router
from .delivery_zones import router as delivery_zones_router
from .devices import printers_router
from .devices import router as devices_router
from .email_logs import router as email_logs_router
from .employees import router as employees_router
from .export_data import router as export_router
from .grubops import router as grubops_router
from .i18n import router as i18n_router
from .import_data import router as import_router
from .inventory import (
    categories_router as inventory_categories_router,
)
from .inventory import (
    counts_router as inventory_counts_router,
)
from .inventory import (
    items_router as inventory_items_router,
)
from .inventory import (
    levels_router as inventory_levels_router,
)
from .inventory import (
    purchase_orders_router,
    suppliers_router,
    warehouses_router,
)
from .inventory import (
    transactions_router as inventory_transactions_router,
)
from .inventory_v2 import (
    control_router as inventory_control_router,
)
from .inventory_v2 import (
    order_inventory_router,
    pos_inventory_router,
    pos_recipes_router,
)
from .item_mappings import router as item_mappings_router
from .legal_entity_documents import router as legal_entity_documents_router
from .loyalty import router as loyalty_router
from .marketing import (
    pos_promotions_router,
    promotion_usage_router,
    promotions_router,
)
from .mcp import router as mcp_router
from .menu_groups import router as menu_groups_router
from .menus import router as menus_router
from .modifiers import router as modifiers_router
from .operations import (
    dashboard_router,
    production_orders_router,
    production_router,
    transfer_orders_router,
)
from .orders import router as orders_router
from .payment_gateways import router as payment_gateways_router
from .payments import router as payments_router
from .po_misc import po_misc_categories_router, po_misc_periods_router
from .pos_busy import router as pos_busy_router
from .pos_config import (
    charges_router,
    kitchen_flows_router,
    legal_entities_router,
    payment_methods_router,
    reasons_router,
    tax_groups_router,
    taxes_router,
)
from .pos_counter import admin_router as pos_counter_admin_router
from .pos_counter import router as pos_counter_router
from .pos_orders import kitchen_router
from .pos_orders import router as pos_orders_router
from .pos_reports import router as pos_reports_router
from .products import router as products_router
from .profit_loss import router as profit_loss_router
from .promo_codes import router as promo_codes_router
from .redirects import router as redirects_router
from .replenishment import router as replenishment_router
from .staff import roles_router
from .staff import router as staff_router
from .tills import router as tills_router
from .uploads import router as uploads_router
from .users import router as users_router
from .webhook_logs import router as webhook_logs_router
from .webhooks import router as webhooks_router

api_router = APIRouter()

api_router.include_router(auth_router, prefix="/auth", tags=["Authentication"])
api_router.include_router(
    catalog_sync_router, prefix="/catalog-sync", tags=["Catalog Sync"]
)
api_router.include_router(categories_router, prefix="/categories", tags=["Categories"])
api_router.include_router(redirects_router, prefix="/redirects", tags=["Redirects"])
api_router.include_router(menus_router, prefix="/menus", tags=["Menus"])
api_router.include_router(products_router, prefix="/products", tags=["Products"])
api_router.include_router(grubops_router, prefix="/grubops", tags=["GrubOps"])
api_router.include_router(
    item_mappings_router, prefix="/item-mappings", tags=["Item Mappings"]
)
api_router.include_router(
    aggregators_router, prefix="/aggregators", tags=["Aggregators"]
)
api_router.include_router(modifiers_router, prefix="/modifiers", tags=["Modifiers"])
api_router.include_router(import_router, prefix="/import", tags=["Import"])
api_router.include_router(cart_router, prefix="/cart", tags=["Cart"])
api_router.include_router(uploads_router, prefix="/uploads", tags=["Uploads"])
api_router.include_router(delivery_router, prefix="/delivery", tags=["Delivery"])
api_router.include_router(
    delivery_zones_router, prefix="/delivery-zones", tags=["Delivery Zones"]
)
api_router.include_router(
    promo_codes_router, prefix="/promo-codes", tags=["Promo Codes"]
)
api_router.include_router(loyalty_router, prefix="/loyalty", tags=["Loyalty"])
api_router.include_router(orders_router, prefix="/orders", tags=["Orders"])
api_router.include_router(
    order_inventory_router, prefix="/orders", tags=["Order Inventory"]
)
api_router.include_router(addresses_router, prefix="/addresses", tags=["Addresses"])
api_router.include_router(payments_router, prefix="/payments", tags=["Payments"])
api_router.include_router(
    payment_gateways_router, prefix="/payment-gateways", tags=["Payments"]
)
api_router.include_router(webhooks_router, prefix="/webhooks", tags=["Webhooks"])
api_router.include_router(analytics_router, prefix="/analytics", tags=["Analytics"])
api_router.include_router(
    home_dashboard_router, prefix="/dashboard", tags=["Dashboard"]
)
api_router.include_router(
    profit_loss_router, prefix="/profit-loss", tags=["Profit & Loss"]
)
api_router.include_router(users_router, prefix="/users", tags=["Users"])
api_router.include_router(bulk_router, prefix="/bulk", tags=["Bulk"])
api_router.include_router(export_router, prefix="/export", tags=["Export"])
api_router.include_router(i18n_router, prefix="/i18n", tags=["i18n"])
# The console's side of the MCP server: consent screen and connected apps. The
# MCP endpoint and the OAuth server are mounted at the root in `app.main`.
api_router.include_router(mcp_router, prefix="/mcp", tags=["MCP"])
api_router.include_router(cms_router, prefix="/cms", tags=["CMS"])
api_router.include_router(
    custom_order_enquiries_router, prefix="/custom-orders", tags=["Custom Orders"]
)
# Mounted before the custom-order admin router, whose `/{order_number}` would
# otherwise swallow `/enquiries`.
api_router.include_router(
    custom_order_enquiries_admin_router,
    prefix="/admin/custom-orders",
    tags=["Custom Orders"],
)
api_router.include_router(
    custom_orders_admin_router, prefix="/admin/custom-orders", tags=["Custom Orders"]
)
api_router.include_router(blog_router, prefix="/blog", tags=["Blog"])
api_router.include_router(email_logs_router, prefix="/email-logs", tags=["Email Logs"])
api_router.include_router(audit_logs_router, prefix="/audit-logs", tags=["Audit Logs"])
api_router.include_router(
    webhook_logs_router, prefix="/webhook-logs", tags=["Webhook Logs"]
)

# ─── POS ──────────────────────────────────────────────────────────────────────
api_router.include_router(branches_router, prefix="/branches", tags=["Branches"])
api_router.include_router(taxes_router, prefix="/taxes", tags=["Taxes"])
api_router.include_router(tax_groups_router, prefix="/tax-groups", tags=["Taxes"])
# The paperwork router first: its static paths (`/document-types`…) must match
# before the CRUD router's `/{id}`.
api_router.include_router(
    legal_entity_documents_router, prefix="/legal-entities", tags=["Legal Entities"]
)
api_router.include_router(
    legal_entities_router, prefix="/legal-entities", tags=["Legal Entities"]
)
# Super-admin only (staff identity documents + the expiring-paperwork warning).
api_router.include_router(employees_router, prefix="/employees", tags=["Employees"])
api_router.include_router(compliance_router, prefix="/compliance", tags=["Employees"])
api_router.include_router(
    payment_methods_router, prefix="/payment-methods", tags=["Payment Methods"]
)
api_router.include_router(charges_router, prefix="/charges", tags=["Charges"])
api_router.include_router(reasons_router, prefix="/reasons", tags=["Reasons"])
api_router.include_router(menu_groups_router, prefix="/menu-groups", tags=["Menu"])
api_router.include_router(
    kitchen_flows_router, prefix="/kitchen-flows", tags=["Kitchen Flows"]
)
api_router.include_router(devices_router, prefix="/devices", tags=["Devices"])
api_router.include_router(pos_busy_router, prefix="/pos/branch", tags=["Busy mode"])
api_router.include_router(printers_router, prefix="/printers", tags=["Printers"])
api_router.include_router(roles_router, prefix="/roles", tags=["Roles"])
api_router.include_router(staff_router, prefix="/staff", tags=["Staff"])
api_router.include_router(tills_router, prefix="/tills", tags=["Tills"])
api_router.include_router(
    business_settings_router, prefix="/business-settings", tags=["Business Settings"]
)
api_router.include_router(pos_orders_router, prefix="/pos/orders", tags=["POS Orders"])
api_router.include_router(
    pos_counter_router, prefix="/pos/counter", tags=["POS Counter"]
)
# The console's Counter sync page (mismatch / unverified / late / quarantine).
api_router.include_router(
    pos_counter_admin_router, prefix="/pos/counter-sync", tags=["POS Counter"]
)
api_router.include_router(kitchen_router, prefix="/pos/kitchen", tags=["Kitchen"])
api_router.include_router(
    pos_reports_router, prefix="/pos/reports", tags=["POS Reports"]
)

# ─── Inventory ────────────────────────────────────────────────────────────────
api_router.include_router(
    inventory_categories_router,
    prefix="/inventory/categories",
    tags=["Inventory"],
)
api_router.include_router(
    inventory_items_router, prefix="/inventory/items", tags=["Inventory"]
)
api_router.include_router(
    inventory_levels_router, prefix="/inventory/levels", tags=["Inventory"]
)
api_router.include_router(
    inventory_transactions_router,
    prefix="/inventory/transactions",
    tags=["Inventory"],
)
api_router.include_router(
    inventory_counts_router, prefix="/inventory/counts", tags=["Inventory"]
)
api_router.include_router(
    warehouses_router, prefix="/inventory/warehouses", tags=["Inventory"]
)
api_router.include_router(
    suppliers_router, prefix="/inventory/suppliers", tags=["Inventory"]
)
api_router.include_router(
    purchase_orders_router,
    prefix="/inventory/purchase-orders",
    tags=["Inventory"],
)
# Misc PO line categories and period presets (own prefixes: the PO router's
# UUID-typed `/{po_id}` would otherwise swallow them).
api_router.include_router(
    po_misc_categories_router,
    prefix="/inventory/po-misc-categories",
    tags=["Inventory"],
)
api_router.include_router(
    po_misc_periods_router, prefix="/inventory/po-misc-periods", tags=["Inventory"]
)
api_router.include_router(
    inventory_control_router, prefix="/inventory", tags=["Inventory Control"]
)
api_router.include_router(
    pos_inventory_router, prefix="/pos/inventory", tags=["POS Inventory"]
)
api_router.include_router(
    pos_recipes_router, prefix="/pos/recipes", tags=["POS Recipes"]
)

# ─── Marketing ────────────────────────────────────────────────────────────────
# Usage first: `/promotions/usage` must not fall through to `/promotions/{id}`.
api_router.include_router(
    promotion_usage_router, prefix="/promotions", tags=["Marketing"]
)
api_router.include_router(promotions_router, prefix="/promotions", tags=["Marketing"])
api_router.include_router(
    pos_promotions_router, prefix="/pos/promotions", tags=["POS Promotions"]
)

# ─── Operations ───────────────────────────────────────────────────────────────
api_router.include_router(
    transfer_orders_router, prefix="/inventory/transfer-orders", tags=["Inventory"]
)
api_router.include_router(
    replenishment_router, prefix="/inventory/replenishment", tags=["Inventory"]
)
api_router.include_router(
    production_router, prefix="/inventory/production", tags=["Inventory"]
)
api_router.include_router(
    production_orders_router,
    prefix="/inventory/production-orders",
    tags=["Inventory"],
)
api_router.include_router(
    dashboard_router, prefix="/pos/dashboard", tags=["POS Dashboard"]
)
