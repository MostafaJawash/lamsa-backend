from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import TypeAdapter

from app.modules.products.catalog_service import CatalogProductService, ListQuery
from app.modules.products.filters import invalid_filter
from app.modules.products.schemas import FacetsOut, ProductCardOut, ProductDetailOut, ProductSort
from app.shared.dependencies.auth import DbSession, OptionalUser
from app.shared.dependencies.pagination import DEFAULT_PAGE_SIZE, Page, PageParamsDep
from app.shared.http_cache import favorites_overlay, normalized_query, query_hash, serve_cached
from app.shared.enums import Currency

router = APIRouter(prefix="/products", tags=["catalog"])

FILTERS_DOC = (
    "Attribute filters: `attr.<key>=<value>` (repeat for OR, different keys are AND), "
    "`attr.<key>.min` / `attr.<key>.max` for number attributes, `attr.<key>=true|false` for booleans. "
    "Variant option filters: `opt.<key>=<value>` (repeatable, OR): products with an active variant "
    "having that value. Keys must be filterable definitions of the category."
)


def get_service(session: DbSession) -> CatalogProductService:
    return CatalogProductService(session)


Service = Annotated[CatalogProductService, Depends(get_service)]


def list_query(
    request: Request,
    category: Annotated[str | None, Query(description="Category slug (includes its children)")] = None,
    brand: Annotated[list[str], Query(description="Brand slug, repeatable (OR)")] = [],  # noqa: B006
    q: Annotated[str | None, Query(max_length=200, description="Search text (Arabic or English)")] = None,
    min_price: Annotated[Decimal | None, Query(description="On the shown price")] = None,
    max_price: Annotated[Decimal | None, Query()] = None,
    price_currency: Annotated[Currency, Query(description="Currency for min_price/max_price")] = Currency.syp,
    in_stock: Annotated[bool, Query()] = False,
    on_sale: Annotated[bool, Query()] = False,
    is_new: Annotated[bool, Query()] = False,
) -> ListQuery:
    return ListQuery(
        category=category, brands=brand, q=q, min_price=min_price, max_price=max_price,
        price_currency=price_currency, in_stock=in_stock,
        on_sale=on_sale, is_new=is_new, params=list(request.query_params.multi_items()),
    )


ListQueryDep = Annotated[ListQuery, Depends(list_query)]

MAX_IDS = 100
IDS_DOC = (
    "Comma-separated product ids (at most 100, positive integers), e.g. for favorites kept on a device. "
    "Returns the visible ones among them, out-of-stock products included, in the order given unless "
    "`sort` is set; `page` / `page_size` apply; every other filter is ignored."
)


def parse_ids(raw: str) -> list[int]:
    """"3,1,2" -> [3, 1, 2] (duplicates dropped, order kept); 422 INVALID_FILTER otherwise."""
    parts = [p.strip() for p in raw.split(",")]
    if not parts or any(not p.isdigit() or int(p) < 1 for p in parts):
        raise invalid_filter("ids", "positive integers separated by commas")
    ids = list(dict.fromkeys(int(p) for p in parts))
    if len(ids) > MAX_IDS:
        raise invalid_filter("ids", f"at most {MAX_IDS} ids")
    return ids


# Cached: the anonymous body (is_favorite overlaid per user), see app/shared/http_cache.py.
PAGE_ADAPTER: TypeAdapter[Page[ProductCardOut]] = TypeAdapter(Page[ProductCardOut])
FACETS_ADAPTER: TypeAdapter[FacetsOut] = TypeAdapter(FacetsOut)
DETAIL_ADAPTER: TypeAdapter[ProductDetailOut] = TypeAdapter(ProductDetailOut)
CARDS_ADAPTER: TypeAdapter[list[ProductCardOut]] = TypeAdapter(list[ProductCardOut])
BEST_SELLER_MAX_DAYS = 90
PAGING_DEFAULTS = {"page": "1", "page_size": str(DEFAULT_PAGE_SIZE)}


@router.get("", response_model=Page[ProductCardOut], description=FILTERS_DOC)
async def list_products(
    request: Request,
    query: ListQueryDep,
    params: PageParamsDep,
    service: Service,
    user: OptionalUser,
    sort: Annotated[ProductSort | None, Query(description="Default: relevance with q, else newest")] = None,
    ids: Annotated[str | None, Query(description=IDS_DOC)] = None,
) -> Response:
    overlay = favorites_overlay(service.session, user.id if user else None, "page")
    if ids is not None:
        product_ids = parse_ids(ids)
        part = f"{','.join(map(str, product_ids))}|{sort.value if sort else ''}|{params.page}|{params.page_size}"
        return await serve_cached(
            request, "products_ids", [query_hash(part)], PAGE_ADAPTER,
            lambda: service.by_ids(product_ids, sort, params), overlay=overlay,
        )
    key = query_hash(normalized_query(query.params, paging=True, defaults=PAGING_DEFAULTS))
    return await serve_cached(
        request, "products", [key], PAGE_ADAPTER, lambda: service.list(query, sort, params), overlay=overlay
    )


@router.get("/facets", response_model=FacetsOut, description=FILTERS_DOC)
async def product_facets(request: Request, query: ListQueryDep, service: Service) -> Response:
    """Counts for the filter UI. Each facet ignores its own filter. Attribute and option facets
    need a category."""
    key = query_hash(normalized_query(query.params, paging=False))
    return await serve_cached(request, "facets", [key], FACETS_ADAPTER, lambda: service.facets(query))


@router.get("/best-sellers", response_model=list[ProductCardOut])
async def best_sellers(
    request: Request,
    service: Service,
    user: OptionalUser,
    limit: Annotated[int, Query(ge=1, le=24)] = 8,
    days: Annotated[int, Query(ge=1, le=BEST_SELLER_MAX_DAYS, description="Sales window in days")] = 30,
    category: Annotated[str | None, Query(description="Category slug (includes its children)")] = None,
) -> Response:
    """Admin-pinned products first (in the admin's order), then the best sellers of the last `days`
    days, then all-time best sellers, then the newest products. Product cards only: no sales figures."""
    return await serve_cached(
        request, "best_sellers", [category or "", str(limit), str(days)], CARDS_ADAPTER,
        lambda: service.best_sellers(limit, days, category),
        overlay=favorites_overlay(service.session, user.id if user else None, "list"),
    )


@router.get("/{slug}", response_model=ProductDetailOut)
async def get_product(request: Request, slug: str, service: Service, user: OptionalUser) -> Response:
    return await serve_cached(
        request, "product", [slug], DETAIL_ADAPTER, lambda: service.detail(slug), product_slug=slug,
        overlay=favorites_overlay(service.session, user.id if user else None, "one"),
    )


@router.get("/{slug}/related", response_model=list[ProductCardOut])
async def related_products(
    request: Request, slug: str, service: Service, user: OptionalUser, limit: Annotated[int, Query(ge=1, le=12)] = 8
) -> Response:
    return await serve_cached(
        request, "related", [slug, str(limit)], CARDS_ADAPTER, lambda: service.related(slug, limit),
        overlay=favorites_overlay(service.session, user.id if user else None, "list"),
    )
