from typing import Annotated

from fastapi import APIRouter, Depends

from app.modules.products.best_sellers import BestSellerPinService
from app.modules.products.schemas import BestSellerOrderIn, BestSellerPinIn, BestSellerPinOut
from app.shared.catalog_cache import catalog_write
from app.shared.dependencies.auth import AdminUser, DbSession

router = APIRouter(prefix="/admin/best-sellers", tags=["admin-catalog"], dependencies=[Depends(catalog_write)])


def get_service(session: DbSession, admin: AdminUser) -> BestSellerPinService:
    return BestSellerPinService(session)


Service = Annotated[BestSellerPinService, Depends(get_service)]


@router.get("", response_model=list[BestSellerPinOut])
async def list_pins(service: Service) -> list[BestSellerPinOut]:
    """Pinned products in display order. They are shown first in the public best-sellers list."""
    return await service.list_pins()


# Registered before /{product_id} so "order" is never read as an id.
@router.put("/order", response_model=list[BestSellerPinOut])
async def reorder_pins(body: BestSellerOrderIn, service: Service) -> list[BestSellerPinOut]:
    """Reorder: `product_ids` must be exactly the currently pinned products, each once."""
    return await service.reorder(body.product_ids)


@router.put("/{product_id}", response_model=list[BestSellerPinOut])
async def pin_product(product_id: int, service: Service, body: BestSellerPinIn | None = None) -> list[BestSellerPinOut]:
    """Pin a product (or move it when already pinned). Body optional: {"position": 1}."""
    return await service.pin(product_id, body.position if body else None)


@router.delete("/{product_id}", response_model=list[BestSellerPinOut])
async def unpin_product(product_id: int, service: Service) -> list[BestSellerPinOut]:
    return await service.unpin(product_id)
