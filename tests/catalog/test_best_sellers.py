"""GET /products/best-sellers (pins, sales window, fallbacks, eligibility, caching, no sales figures)
and the admin pin endpoints (/admin/best-sellers)."""

import json
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.main import app
from app.modules.orders.enums import OrderStatus
from app.modules.orders.models import Order, OrderItem
from app.modules.products import best_sellers as pin_service
from app.modules.products.schemas import ProductCardOut
from catalog_helpers import ADMIN, PUBLIC, code_of, create_brand, create_category, create_product, ok, published_product
from conftest import bearer, bump_catalog, register

pytestmark = pytest.mark.anyio

BEST = f"{PUBLIC}/products/best-sellers"
PINS = f"{ADMIN}/best-sellers"
COUNTED = (OrderStatus.preparing, OrderStatus.shipped, OrderStatus.ready_for_pickup, OrderStatus.delivered)
NOT_COUNTED = (OrderStatus.pending, OrderStatus.cancelled)


class Shop:
    """Published products (a..e) in category `main`; f in the child category; g with a brand."""

    def __init__(self, client: AsyncClient, admin: dict[str, str], session: AsyncSession) -> None:
        self.client, self.admin, self.session = client, admin, session
        self.user_id = 0
        self.p: dict[str, dict[str, Any]] = {}

    async def build(self) -> "Shop":
        c, a = self.client, self.admin
        self.main = await create_category(c, a, "Main", slug="main")
        self.child = await create_category(c, a, "Child", slug="child", parent_id=self.main["id"])
        self.other = await create_category(c, a, "Other", slug="other")
        self.brand = await create_brand(c, a, "Brand", slug="brand")
        for name in "abcde":
            self.p[name] = await published_product(c, a, name=name, category_id=self.main["id"], stock=50)
        self.p["f"] = await published_product(c, a, name="f", category_id=self.child["id"], stock=50)
        self.p["o"] = await published_product(c, a, name="o", category_id=self.other["id"], stock=50)
        self.p["g"] = await published_product(c, a, name="g", category_id=self.main["id"], brand_id=self.brand["id"], stock=50)
        self.user_id = (await register(c, 90))["user"]["id"]
        return self

    def id(self, name: str) -> int:
        return int(self.p[name]["id"])

    async def sell(
        self, name: str, quantity: int, status: OrderStatus = OrderStatus.delivered, *, days_ago: float = 1,
        variant_id: int | None = None, product_id: int | None = None,
    ) -> None:
        order = Order(
            user_id=self.user_id, customer_name="Buyer", customer_phone="+963933123490",
            delivery_method_code="x", delivery_method_name="x", status=status,
            created_at=clock.utcnow() - timedelta(days=days_ago),
        )
        self.session.add(order)
        await self.session.flush()
        self.session.add(OrderItem(
            order_id=order.id, variant_id=variant_id,
            product_id=(None if product_id == 0 else product_id) if product_id is not None else self.id(name),
            product_name=name, currency="SYP", unit_price=Decimal("10"), quantity=quantity,
            line_total=Decimal(10 * quantity),
        ))
        await self.session.commit()

    async def best(self, **params: Any) -> list[dict[str, Any]]:
        response = await self.client.get(BEST, params=params)
        data: list[dict[str, Any]] = ok(response)
        return data

    async def names(self, **params: Any) -> list[str]:
        return [p["name"] for p in await self.best(**params)]

    async def pin(self, name: str, **body: Any) -> Any:
        return ok(await self.client.put(f"{PINS}/{self.id(name)}", json=body or None, headers=self.admin))


@pytest.fixture
async def shop(client: AsyncClient, admin_headers: dict[str, str], db_session: AsyncSession) -> Shop:
    return await Shop(client, admin_headers, db_session).build()


async def set_hide(client: AsyncClient, admin: dict[str, str], value: bool) -> None:
    ok(await client.patch(f"{ADMIN}/settings", json={"catalog_hide_out_of_stock": value}, headers=admin))


# ------------------------------------------------------------------------------ ranking


async def test_ranks_by_total_quantity_and_ties_by_id(shop: Shop) -> None:
    await shop.sell("a", 2)
    await shop.sell("b", 5)
    await shop.sell("b", 1, OrderStatus.shipped)  # b: 6
    await shop.sell("c", 6)  # ties with b: lower id first
    await shop.sell("d", 1)
    names = await shop.names(limit=4)
    assert names == ["b", "c", "a", "d"]


async def test_variants_roll_up_and_a_bundle_counts_only_as_itself(shop: Shop) -> None:
    c, a = shop.client, shop.admin
    from catalog_helpers import add_variant_option, publish, upload_images, variant

    await add_variant_option(c, a, shop.main["id"], key="color", label="اللون", type="color")
    lip = await create_product(c, a, type="variable", name="lip", category_id=shop.main["id"],
                               variants=[variant("أحمر", price="12.00", stock=9), variant("أزرق", price="12.00", stock=9)])
    ok(await upload_images(c, a, lip["id"]), 201)
    await publish(c, a, lip["id"])
    red, blue = lip["variants"][0]["id"], lip["variants"][1]["id"]
    await shop.sell("lip", 2, variant_id=red, product_id=lip["id"])
    await shop.sell("lip", 2, variant_id=blue, product_id=lip["id"])  # 4 in total across variants
    await shop.sell("a", 3)
    box = await create_product(c, a, type="bundle", name="box", category_id=shop.main["id"], price="25.00",
                               bundle_items=[{"product_id": shop.id("e"), "quantity": 1}])
    ok(await upload_images(c, a, box["id"]), 201)
    await publish(c, a, box["id"])
    await shop.sell("box", 10, product_id=box["id"])
    assert (await shop.names(limit=3)) == ["box", "lip", "a"]  # variants summed (4); box counted as itself (10)
    # e is a component of the bundle: no credit, so it only appears via the newest fallback, after the sold ones
    names = await shop.names(limit=8)
    assert names[:3] == ["box", "lip", "a"] and names.index("e") > 2
    await shop.sell("d", 1)
    assert (await shop.names(limit=4))[3] == "d"  # e (component) did not outrank a product with one real sale


@pytest.mark.parametrize("status", COUNTED)
async def test_counted_statuses(shop: Shop, status: OrderStatus) -> None:
    await shop.sell("c", 1, status)
    assert (await shop.names(limit=1)) == ["c"]


@pytest.mark.parametrize("status", NOT_COUNTED)
async def test_pending_and_cancelled_do_not_count(shop: Shop, status: OrderStatus) -> None:
    await shop.sell("c", 100, status)
    await shop.sell("a", 1)
    assert (await shop.names(limit=1)) == ["a"]
    # c is not in the sales ranking: it only shows up through the newest fallback
    names = await shop.names(limit=8)
    assert names.index("a") == 0 and names.index("c") > 0


# ------------------------------------------------------------------ window and fallbacks


async def test_window_then_all_time_then_newest(shop: Shop) -> None:
    await shop.sell("a", 50, days_ago=40)  # outside the default 30 day window
    await shop.sell("b", 1, days_ago=29)
    await shop.sell("c", 1, days_ago=31)
    names = await shop.names(limit=5)
    assert names[:3] == ["b", "a", "c"]  # window first, then all-time by quantity
    assert names[3:] == ["g", "o"]  # then the newest products (g was created last)


async def test_days_parameter_widens_the_window(shop: Shop) -> None:
    await shop.sell("a", 50, days_ago=40)
    await shop.sell("b", 1, days_ago=2)
    assert (await shop.names(limit=2, days=30)) == ["b", "a"]  # a via the all-time fallback
    assert (await shop.names(limit=2, days=90)) == ["a", "b"]  # a inside the window now and larger
    assert (await shop.names(limit=2, days=1)) == ["a", "b"]  # empty window: all-time ranking takes over


async def test_window_is_exclusive_of_older_orders_when_enough_recent_results(shop: Shop) -> None:
    await shop.sell("a", 99, days_ago=60)
    await shop.sell("b", 1, days_ago=1)
    assert (await shop.names(limit=1)) == ["b"]


async def test_newest_fallback_with_no_sales(shop: Shop) -> None:
    names = await shop.names(limit=3)
    assert names == ["g", "o", "f"]  # newest first


async def test_empty_store_is_an_empty_list(client: AsyncClient) -> None:
    response = await client.get(BEST)
    assert response.status_code == 200 and response.json() == []


async def test_limit_and_days_validation(client: AsyncClient) -> None:
    for params in ({"limit": 0}, {"limit": 25}, {"days": 0}, {"days": 91}, {"limit": "x"}):
        assert (await client.get(BEST, params=params)).status_code == 422, params
    assert (await client.get(BEST, params={"limit": 24, "days": 90})).status_code == 200


async def test_limit_is_applied(shop: Shop) -> None:
    for name in "abc":
        await shop.sell(name, 1)
    assert len(await shop.best(limit=2)) == 2
    assert len(await shop.best()) == 8  # default limit 8 (there are 8 products)


# ------------------------------------------------------------------------- eligibility


async def test_hidden_products_are_excluded(shop: Shop) -> None:
    c, a = shop.client, shop.admin
    for name in "abcd":
        await shop.sell(name, 10)
    # inactive product
    ok(await c.patch(f"{ADMIN}/products/{shop.id('a')}", json={"is_active": False}, headers=a))
    # inactive brand
    ok(await c.patch(f"{ADMIN}/products/{shop.id('b')}", json={"brand_id": shop.brand["id"]}, headers=a))
    ok(await c.patch(f"{ADMIN}/brands/{shop.brand['id']}", json={"is_active": False}, headers=a))
    names = await shop.names(limit=8)
    assert "a" not in names and "b" not in names and "g" not in names
    assert names[:2] == ["c", "d"]
    # hidden category: everything under it disappears
    ok(await c.patch(f"{ADMIN}/categories/{shop.main['id']}", json={"is_active": False}, headers=a))
    names = await shop.names(limit=8)
    assert names == ["o"]


async def test_out_of_stock_follows_the_hide_setting(shop: Shop) -> None:
    c, a = shop.client, shop.admin
    await shop.sell("a", 10)
    await shop.sell("b", 5)
    ok(await c.post(f"{ADMIN}/products/{shop.id('a')}/stock-adjust", json={"delta": -50}, headers=a))  # sold out
    assert (await shop.names(limit=2))[0] == "b" and "a" not in await shop.names(limit=8)  # default: hidden
    await set_hide(c, a, False)
    assert (await shop.names(limit=2)) == ["a", "b"]  # shown again, still ranked by sales
    await set_hide(c, a, True)
    assert "a" not in await shop.names(limit=8)


async def test_deleted_products_are_skipped(shop: Shop) -> None:
    await shop.sell("a", 5)
    await shop.sell("b", 1)
    await shop.sell("zz", 99, product_id=0)  # an order line whose product is gone (product_id NULL)
    assert (await shop.names(limit=2)) == ["a", "b"]


async def test_category_filter_includes_children(shop: Shop) -> None:
    await shop.sell("f", 9)  # child category
    await shop.sell("a", 5)  # main
    await shop.sell("o", 50)  # other category
    assert (await shop.names(limit=2, category="main")) == ["f", "a"]
    assert (await shop.names(limit=1, category="child")) == ["f"]
    assert (await shop.names(limit=1, category="other")) == ["o"]
    unknown = await shop.client.get(BEST, params={"category": "nope"})
    assert unknown.status_code == 200 and unknown.json() == []


# ------------------------------------------------------------------------------- pins


async def test_pinned_products_come_first_in_admin_order_without_duplicates(shop: Shop) -> None:
    await shop.sell("a", 100)
    await shop.sell("b", 50)
    await shop.sell("c", 10)
    await shop.pin("c")  # pinned products rank by the admin's order, not by sales
    await shop.pin("a")  # a is also the top seller: it must appear once, in its pinned slot
    await shop.pin("e", position=1)  # e has zero sales
    names = await shop.names(limit=5)
    assert names == ["e", "c", "a", "b"] + names[4:]
    assert len(names) == len(set(names)) == 5


async def test_pins_count_toward_the_limit_and_sales_ranking_still_works_on_its_own(shop: Shop) -> None:
    await shop.sell("a", 5)
    await shop.sell("b", 3)
    await shop.pin("d")
    await shop.pin("e")
    assert (await shop.names(limit=3)) == ["d", "e", "a"]
    assert (await shop.names(limit=1)) == ["d"]
    # unpinned: the automatic ranking is back, untouched
    for name in "de":
        ok(await shop.client.delete(f"{PINS}/{shop.id(name)}", headers=shop.admin))
    assert (await shop.names(limit=2)) == ["a", "b"]


async def test_hidden_pin_is_skipped_publicly_but_kept(shop: Shop) -> None:
    await shop.sell("a", 5)
    await shop.pin("d")
    ok(await shop.client.patch(f"{ADMIN}/products/{shop.id('d')}", json={"is_active": False}, headers=shop.admin))
    assert (await shop.names(limit=1)) == ["a"]
    pins = ok(await shop.client.get(PINS, headers=shop.admin))
    assert [(p["product_id"], p["is_visible"]) for p in pins] == [(shop.id("d"), False)]
    ok(await shop.client.patch(f"{ADMIN}/products/{shop.id('d')}", json={"is_active": True}, headers=shop.admin))
    assert (await shop.names(limit=1)) == ["d"]  # back where the admin put it


async def test_pins_respect_the_category_filter(shop: Shop) -> None:
    await shop.pin("o")
    await shop.pin("f")
    assert (await shop.names(limit=2, category="main"))[0] == "f"
    assert "o" not in await shop.names(limit=8, category="main")
    assert (await shop.names(limit=1, category="other")) == ["o"]


# ------------------------------------------------------------------------------ caching


async def test_cached_and_invalidated_by_catalog_version_and_pin_changes(shop: Shop, count_queries: Any) -> None:
    await shop.sell("a", 5)

    async def statements() -> int:
        with count_queries() as counter:
            ok(await shop.client.get(BEST, params={"limit": 3}))
        return int(counter.count)

    assert await statements() > 0
    assert await statements() == 0  # hit
    same = await shop.client.get(BEST, params={"days": 30, "limit": 3})
    assert same.status_code == 200
    with count_queries() as counter:
        ok(await shop.client.get(BEST, params={"days": 30, "limit": 3}))
    assert counter.count == 0  # equivalent spelling (explicit default days) shares the entry

    await bump_catalog()  # catalog version bump
    assert await statements() > 0
    assert await statements() == 0

    await shop.pin("e")  # an admin pin change is a catalog write
    assert await statements() > 0
    assert (await shop.names(limit=3))[0] == "e"
    ok(await shop.client.delete(f"{PINS}/{shop.id('e')}", headers=shop.admin))
    assert "e" not in (await shop.names(limit=1))


async def test_new_orders_do_not_invalidate_but_the_ttl_exists(shop: Shop, count_queries: Any) -> None:
    from app.shared.http_cache import TTL

    assert TTL["best_sellers"] == 300
    await shop.sell("a", 1)
    first = await shop.names(limit=1)
    await shop.sell("b", 50)
    assert (await shop.names(limit=1)) == first  # served from cache until the TTL / a catalog change
    await bump_catalog()
    assert (await shop.names(limit=1)) == ["b"]


async def test_http_cache_headers_and_etag(shop: Shop) -> None:
    first = await shop.client.get(BEST)
    assert first.headers["cache-control"].startswith("public, max-age=300")
    second = await shop.client.get(BEST, headers={"If-None-Match": first.headers["etag"]})
    assert second.status_code == 304


async def test_is_favorite_overlay_for_a_logged_in_user(shop: Shop, customer_headers: dict[str, str]) -> None:
    await shop.sell("a", 5)
    anonymous = ok(await shop.client.get(BEST, params={"limit": 1}))
    assert anonymous[0]["is_favorite"] is False
    assert (await shop.client.put(f"/api/v1/favorites/{shop.id('a')}", headers=customer_headers)).status_code in (200, 201, 204)
    authed = ok(await shop.client.get(BEST, params={"limit": 1}, headers=customer_headers))
    assert authed[0]["name"] == "a" and authed[0]["is_favorite"] is True
    assert ok(await shop.client.get(BEST, params={"limit": 1}))[0]["is_favorite"] is False  # cache stays anonymous


# ------------------------------------------------------------------- no sales figures


FORBIDDEN_WORDS = ("sold", "quantity", "qty", "sales", "order_count", "orders", "popularity", "rank")


async def test_public_response_is_plain_product_cards(shop: Shop, customer_headers: dict[str, str]) -> None:
    await shop.sell("a", 777)
    await shop.sell("b", 333)
    await shop.pin("c")
    for headers in ({}, customer_headers):
        response = await shop.client.get(BEST, params={"limit": 4}, headers=headers)
        cards = ok(response)
        expected = set(ProductCardOut.model_fields)
        assert cards and all(set(card) == expected for card in cards)
        raw = response.text.lower()
        assert "777" not in raw and "333" not in raw
        keys = {k.lower() for card in cards for k in card}
        for word in FORBIDDEN_WORDS:
            assert not any(word in key for key in keys), word
    # the same card shape as the regular listing
    listing = ok(await shop.client.get(f"{PUBLIC}/products"))["items"][0]
    assert set(listing) == set(cards[0])


def test_openapi_declares_only_product_cards() -> None:
    schema = app.openapi()
    ref = schema["paths"]["/api/v1/products/best-sellers"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert ref == {"type": "array", "items": {"$ref": "#/components/schemas/ProductCardOut"}, "title": ref["title"]}
    text = json.dumps(schema["components"]["schemas"]["ProductCardOut"]).lower()
    for word in ("sold", "quantity", "qty", "sales"):
        assert word not in text


async def test_admin_pin_list_has_no_sales_figures(shop: Shop) -> None:
    await shop.sell("a", 321)
    await shop.pin("a")
    response = await shop.client.get(PINS, headers=shop.admin)
    assert set(response.json()[0]) == {"product_id", "slug", "name", "rank", "is_visible"}
    assert "321" not in response.text


# ------------------------------------------------------------------------- admin pins


async def pins(shop: Shop) -> list[tuple[str, int]]:
    data = ok(await shop.client.get(PINS, headers=shop.admin))
    return [(p["name"], p["rank"]) for p in data]


async def test_pin_unpin_move_and_reorder(shop: Shop) -> None:
    assert await pins(shop) == []
    result = await shop.pin("a")
    assert [(p["name"], p["rank"], p["is_visible"]) for p in result] == [("a", 1, True)]
    await shop.pin("b")
    await shop.pin("c")
    assert await pins(shop) == [("a", 1), ("b", 2), ("c", 3)]
    await shop.pin("d", position=2)  # insert in the middle
    assert await pins(shop) == [("a", 1), ("d", 2), ("b", 3), ("c", 4)]
    await shop.pin("c", position=1)  # pinning again moves it
    assert await pins(shop) == [("c", 1), ("a", 2), ("d", 3), ("b", 4)]
    await shop.pin("c", position=99)  # beyond the end: the end
    assert await pins(shop) == [("a", 1), ("d", 2), ("b", 3), ("c", 4)]
    await shop.pin("a")  # no body: moves to the end
    assert await pins(shop) == [("d", 1), ("b", 2), ("c", 3), ("a", 4)]
    removed = ok(await shop.client.delete(f"{PINS}/{shop.id('b')}", headers=shop.admin))
    assert [(p["name"], p["rank"]) for p in removed] == [("d", 1), ("c", 2), ("a", 3)]  # renumbered
    order = [shop.id(n) for n in ("a", "c", "d")]
    reordered = ok(await shop.client.put(f"{PINS}/order", json={"product_ids": order}, headers=shop.admin))
    assert [(p["name"], p["rank"]) for p in reordered] == [("a", 1), ("c", 2), ("d", 3)]
    assert await pins(shop) == [("a", 1), ("c", 2), ("d", 3)]


async def test_reorder_must_be_exactly_the_pinned_set(shop: Shop) -> None:
    await shop.pin("a")
    await shop.pin("b")
    a, b, c = shop.id("a"), shop.id("b"), shop.id("c")
    for body in ({"product_ids": [a]}, {"product_ids": [a, b, c]}, {"product_ids": [a, a]}, {"product_ids": [a, c]},
                 {"product_ids": []}):
        response = await shop.client.put(f"{PINS}/order", json=body, headers=shop.admin)
        assert response.status_code == 422 and code_of(response) == "VALIDATION_ERROR", body
    assert await pins(shop) == [("a", 1), ("b", 2)]  # unchanged
    assert (await shop.client.put(f"{PINS}/order", json={"product_ids": list(range(1, 30))}, headers=shop.admin)).status_code == 422


async def test_pin_errors(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = await shop.client.put(f"{PINS}/999999", headers=shop.admin)
    assert missing.status_code == 404 and code_of(missing) == "PRODUCT_NOT_FOUND"
    not_pinned = await shop.client.delete(f"{PINS}/{shop.id('a')}", headers=shop.admin)
    assert not_pinned.status_code == 404 and code_of(not_pinned) == "BEST_SELLER_PIN_NOT_FOUND"
    for body in ({"position": 0}, {"position": -1}, {"position": "x"}, {"extra": 1}):
        response = await shop.client.put(f"{PINS}/{shop.id('a')}", json=body, headers=shop.admin)
        assert response.status_code == 422, body
    monkeypatch.setattr(pin_service, "BEST_SELLER_PIN_LIMIT", 2)
    await shop.pin("a")
    await shop.pin("b")
    full = await shop.client.put(f"{PINS}/{shop.id('c')}", headers=shop.admin)
    assert full.status_code == 409 and code_of(full) == "BEST_SELLER_PIN_LIMIT"
    await shop.pin("a", position=2)  # moving an existing pin is fine at the limit
    assert await pins(shop) == [("b", 1), ("a", 2)]


async def test_admin_only(shop: Shop, customer_headers: dict[str, str]) -> None:
    pid = shop.id("a")
    requests = [("GET", PINS, None), ("PUT", f"{PINS}/{pid}", None), ("DELETE", f"{PINS}/{pid}", None),
                ("PUT", f"{PINS}/order", {"product_ids": []})]
    for method, path, body in requests:
        anonymous = await shop.client.request(method, path, json=body)
        assert anonymous.status_code == 401, (method, path)
        customer = await shop.client.request(method, path, json=body, headers=customer_headers)
        assert customer.status_code == 403 and code_of(customer) == "ADMIN_ONLY", (method, path)
    assert await pins(shop) == []


async def test_deleting_a_product_removes_its_pin(shop: Shop) -> None:
    await shop.pin("a")
    await shop.pin("b")
    ok(await shop.client.delete(f"{ADMIN}/products/{shop.id('a')}", headers=shop.admin), 204)
    assert await pins(shop) == [("b", 2)]  # cascade; ranks are renumbered on the next change
    await shop.pin("c")
    assert await pins(shop) == [("b", 1), ("c", 2)]
