# pokemart-api: products/urls.py — full replacement, v1.1.0
# v1.1.0: added the card-search route alongside card-lookup.

from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import PokemonProductViewSet, CategoryViewSet, PokemonTypeViewSet, SiteAnnouncementViewSet
from . import views
from . import custom_collections
from .views_lookup import card_lookup, card_search
from .views_trade import trade_search, trade_prices

router = DefaultRouter()
router.register(r"products", PokemonProductViewSet, basename="product")
router.register(r"categories", CategoryViewSet, basename="category")
router.register(r"pokemon-types", PokemonTypeViewSet, basename="pokemon-type")
# 2026-09-03: staff-only, feeds /staff/announcements -- see SiteAnnouncementViewSet.
router.register(r"admin/announcements", SiteAnnouncementViewSet, basename="site-announcement")

urlpatterns = [
    path("", include(router.urls)),
    path("stock/entry/", views.stock_entry, name="stock-entry"),
    path("stock/bundles/", views.bundle_stock_entry, name="bundle-stock-entry"),
    path("stock/update/", views.stock_update, name="stock-update"),
    path("stock/wipe/", views.stock_wipe, name="stock-wipe"),
    path("stock/print/", views.stock_print, name="stock-print"),
    path("stock/dividers/", views.stock_dividers, name="stock-dividers"),
    path("stock/played/", views.stock_add_played, name="stock-add-played"),
    path("stock/history/<int:product_id>/", views.stock_history, name="stock-history"),
    path("sets/", views.sets_list, name="sets-list"),
    path("eras/", views.eras_list, name="eras-list"),
    path('stock/delete/<int:product_id>/', views.delete_product, name='stock_delete'),
    path("checklists/stock-check/", views.checklist_stock, name="checklist-stock"),
    path("checklists/entries/", views.checklist_entries, name="checklist-entries"),
    path("checklists/price-check/", views.checklist_price_check, name="checklist-price-check"),
    path("checklists/admin/customer/<int:user_id>/", views.checklist_admin_customer, name="checklist-admin-customer"),
    path("checklists/toggle/", views.checklist_toggle, name="checklist-toggle"),
    path("checklists/quantities/", views.checklist_quantities, name="checklist-quantities"),
    path("checklists/quantity/", views.checklist_quantity, name="checklist-quantity"),
    path("sealed/facets/", custom_collections.sealed_shop_facets, name="sealed-facets"),
    path("collection-summary/", custom_collections.collection_summary, name="collection-summary"),
    path("custom-collections/", custom_collections.collections_list, name="custom-collections"),
    path("custom-collections/<int:pk>/", custom_collections.collection_detail, name="custom-collection-detail"),
    path("custom-collections/<int:pk>/items/", custom_collections.collection_add_item, name="custom-collection-add"),
    path("custom-collections/<int:pk>/items/<int:item_id>/", custom_collections.collection_item, name="custom-collection-item"),
    path("checklists/portfolio/", views.checklist_portfolio, name="checklist-portfolio"),
    path("checklists/entry-meta/", views.checklist_entry_meta, name="checklist-entry-meta"),
    path("checklists/clear-set/", views.checklist_clear_set, name="checklist-clear-set"),
    path("checklists/import/", views.checklist_import, name="checklist-import"),
    path("checklists/email-pull-list/", views.checklist_email_pull_list, name="checklist-email-pull-list"),
    path("checklists/progress/", views.checklist_progress, name="checklist-progress"),
    path("checklists/my-completions/", views.checklist_my_completions, name="checklist-my-completions"),
    path("checklists/leaderboard/", views.checklist_leaderboard, name="checklist-leaderboard"),
    path("checklists/wall-of-honour/", views.checklist_wall_of_honour, name="checklist-wall-of-honour"),
    # 2026-09-11: Bundle Opportunities -- stock-based tier-completion scanner,
    # feeds the new /staff/bundles page (JWT-authed, NOT Django admin/session
    # auth -- see products/views.py's Bundle Opportunities section).
    path("admin/bundle-opportunities/scan/", views.bundle_opportunities_scan, name="bundle-opportunities-scan"),
    path("admin/bundle-opportunities/accept/", views.bundle_opportunities_accept, name="bundle-opportunities-accept"),
    path("admin/bundle-opportunities/accepted/", views.bundle_opportunities_accepted, name="bundle-opportunities-accepted"),
    path("pokedex/toggle/", views.pokedex_toggle, name="pokedex-toggle"),
    path("pokedex/my-collection/", views.pokedex_my_collection, name="pokedex-my-collection"),
    path("pokedex/quantity/", views.pokedex_quantity, name="pokedex-quantity"),
    path("manage/", views.manage_set, name="manage-set"),
    path("cards/lookup/", card_lookup, name="card-lookup"),
    path("cards/search/", card_search, name="card-search"),
    # Poke-Trade phone app (2026-11-07): public, read-only.
    path("trade/search/", trade_search, name="trade-search"),
    path("trade/prices/", trade_prices, name="trade-prices"),
]
