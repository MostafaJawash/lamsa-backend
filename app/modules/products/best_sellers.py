"""Admin curation of the best-sellers list: pinned products shown first, in a manual order.

Pins are purely additive (see CatalogProductService.best_sellers). Ranks are renumbered 1..n after
every change. Every write goes through `catalog_write` (admin router dependency), so the catalog
version is bumped after the commit and the cached public list is recomputed.
"""

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.products import repository as repo
from app.modules.products.models import BestSellerPin, Product
from app.modules.products.schemas import BEST_SELLER_PIN_LIMIT, BestSellerPinOut
from app.modules.settings.service import hide_out_of_stock
from app.shared.catalog import field_error
from app.shared.events import commit_and_publish
from app.shared.exceptions import Conflict, ErrorCode, NotFound


class BestSellerPinService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _locked_order(self) -> list[int]:
        """Pinned product ids in order, with the pin rows locked for this transaction."""
        rows = await self.session.scalars(
            select(BestSellerPin.product_id).order_by(BestSellerPin.rank, BestSellerPin.product_id).with_for_update()
        )
        return list(rows)

    async def _renumber(self, ids: list[int]) -> None:
        for rank, product_id in enumerate(ids, start=1):
            await self.session.execute(
                update(BestSellerPin).where(BestSellerPin.product_id == product_id).values(rank=rank)
                .execution_options(synchronize_session=False)
            )

    async def list_pins(self) -> list[BestSellerPinOut]:
        rows = (
            await self.session.execute(
                select(Product.id, Product.slug, Product.name, BestSellerPin.rank)
                .join(BestSellerPin, BestSellerPin.product_id == Product.id)
                .order_by(BestSellerPin.rank, Product.id)
            )
        ).all()
        visible = set(
            await self.session.scalars(
                select(Product.id).where(
                    Product.id.in_([r.id for r in rows]),
                    *repo.eligible_conditions(None, await hide_out_of_stock(self.session)),
                )
            )
        ) if rows else set()
        return [
            BestSellerPinOut(product_id=r.id, slug=r.slug, name=r.name, rank=r.rank, is_visible=r.id in visible)
            for r in rows
        ]

    async def pin(self, product_id: int, position: int | None) -> list[BestSellerPinOut]:
        """Pin a product, or move it when already pinned. Default position: the end."""
        if await self.session.scalar(select(Product.id).where(Product.id == product_id).with_for_update()) is None:
            raise NotFound(ErrorCode.PRODUCT_NOT_FOUND)
        ids = await self._locked_order()
        is_new = product_id not in ids
        if is_new and len(ids) >= BEST_SELLER_PIN_LIMIT:
            raise Conflict(ErrorCode.BEST_SELLER_PIN_LIMIT, details={"limit": BEST_SELLER_PIN_LIMIT})
        if not is_new:
            ids.remove(product_id)
        ids.insert(len(ids) if position is None else min(position - 1, len(ids)), product_id)
        if is_new:
            self.session.add(BestSellerPin(product_id=product_id, rank=len(ids)))
            await self.session.flush()
        await self._renumber(ids)
        await commit_and_publish(self.session)
        return await self.list_pins()

    async def unpin(self, product_id: int) -> list[BestSellerPinOut]:
        ids = await self._locked_order()
        if product_id not in ids:
            raise NotFound(ErrorCode.BEST_SELLER_PIN_NOT_FOUND)
        await self.session.delete(await self.session.get(BestSellerPin, product_id))
        await self.session.flush()
        ids.remove(product_id)
        await self._renumber(ids)
        await commit_and_publish(self.session)
        return await self.list_pins()

    async def reorder(self, product_ids: list[int]) -> list[BestSellerPinOut]:
        ids = await self._locked_order()
        if len(set(product_ids)) != len(product_ids) or set(product_ids) != set(ids):
            raise field_error("product_ids", "must list exactly the pinned products, each once")
        await self._renumber(product_ids)
        await commit_and_publish(self.session)
        return await self.list_pins()
