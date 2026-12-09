"""Carrier-shipped (province) orders: recipient name/phone and the carrier name."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.delivery.models import DeliveryMethod
from app.modules.orders.models import Order
from cart_fixtures import CART, add, build_shop
from catalog_helpers import code_of, ok
from order_helpers import ADMIN_ORDERS, ORDERS, address, place

pytestmark = pytest.mark.anyio

ADMIN_METHODS = "/api/v1/admin/delivery-methods"
NAME = "محمد أحمد خالد"


@pytest.fixture
async def shop(client: AsyncClient, admin_headers: dict[str, str], db_session: AsyncSession) -> dict[str, Any]:
    return await build_shop(client, admin_headers, db_session)


async def province_method_id(db_session: AsyncSession) -> int:
    return int(await db_session.scalar(select(DeliveryMethod.id).where(DeliveryMethod.code == "province_shipping")))


async def ready(client: AsyncClient, headers: dict[str, str], shop: dict[str, Any], governorate: str) -> int:
    ok(await add(client, headers, shop["simple"]["id"]), 201)
    area = "الجميلية" if governorate == "aleppo" else "المزة"
    return int((await address(client, headers, governorate=governorate, area=area))["id"])


async def test_province_order_needs_recipient_name_and_phone(
    client: AsyncClient, customer_headers: dict[str, str], shop: dict[str, Any]
) -> None:
    aleppo = await ready(client, customer_headers, shop, "aleppo")
    base = {"method": "province_shipping", "address_id": aleppo}

    missing = await place(client, customer_headers, **base)
    assert missing.status_code == 422
    assert missing.json()["error"]["details"][0]["field"] == "recipient_name"

    one_word = await place(client, customer_headers, recipient_name="محمد", recipient_phone="0944000111", **base)
    assert one_word.status_code == 422
    assert one_word.json()["error"]["details"][0]["field"] == "recipient_name"

    no_phone = await place(client, customer_headers, recipient_name=NAME, **base)
    assert no_phone.status_code == 422
    assert no_phone.json()["error"]["details"][0]["field"] == "recipient_phone"

    bad_phone = await place(client, customer_headers, recipient_name=NAME, recipient_phone="12", **base)
    assert bad_phone.status_code == 422 and code_of(bad_phone) == "INVALID_PHONE"


async def test_province_order_saves_recipient_and_carrier_snapshot(
    client: AsyncClient,
    admin_headers: dict[str, str],
    customer_headers: dict[str, str],
    shop: dict[str, Any],
    db_session: AsyncSession,
) -> None:
    method_id = await province_method_id(db_session)
    patched = await client.patch(
        f"{ADMIN_METHODS}/{method_id}", json={"carrier_name": "  القدموس "}, headers=admin_headers
    )
    assert patched.status_code == 200 and patched.json()["carrier_name"] == "القدموس"

    aleppo = await ready(client, customer_headers, shop, "aleppo")
    quotes = (await client.get(CART, headers=customer_headers)).json()["delivery_quotes"]
    assert {q["code"]: q["carrier_name"] for q in quotes}["province_shipping"] == "القدموس"

    created = await place(
        client, customer_headers, method="province_shipping", address_id=aleppo,
        recipient_name=f"  {NAME}  ", recipient_phone="0944 000 111",
    )
    assert created.status_code == 201, created.text
    order_id = created.json()["id"]
    body = created.json()
    assert body["recipient"] == {"name": NAME, "phone": "+963944000111"}
    assert body["delivery"]["carrier_name"] == "القدموس"

    # The order keeps the carrier of the moment: changing the method later does not rewrite it.
    await client.patch(f"{ADMIN_METHODS}/{method_id}", json={"carrier_name": "شركة أخرى"}, headers=admin_headers)
    mine = ok(await client.get(f"{ORDERS}/{order_id}", headers=customer_headers))
    assert mine["delivery"]["carrier_name"] == "القدموس"
    admin = ok(await client.get(f"{ADMIN_ORDERS}/{order_id}", headers=admin_headers))
    assert admin["recipient"] == {"name": NAME, "phone": "+963944000111"}
    assert admin["customer"]["name"] != NAME  # the account owner stays the account owner
    row = await db_session.scalar(select(Order).where(Order.id == order_id).execution_options(populate_existing=True))
    assert (row.recipient_name, row.recipient_phone) == (NAME, "+963944000111")


async def test_damascus_order_refuses_a_recipient_and_has_none(
    client: AsyncClient, admin_headers: dict[str, str], customer_headers: dict[str, str], shop: dict[str, Any]
) -> None:
    damascus = await ready(client, customer_headers, shop, "damascus")
    refused = await place(
        client, customer_headers, method="damascus_courier", address_id=damascus,
        recipient_name=NAME, recipient_phone="0944000111",
    )
    assert refused.status_code == 422
    assert refused.json()["error"]["details"][0]["field"] == "recipient_name"

    created = await place(client, customer_headers, method="damascus_courier", address_id=damascus)
    assert created.status_code == 201, created.text
    assert created.json()["recipient"] is None
    assert created.json()["delivery"]["carrier_name"] is None
    admin = ok(await client.get(f"{ADMIN_ORDERS}/{created.json()['id']}", headers=admin_headers))
    assert admin["recipient"] is None


async def test_blank_carrier_name_clears_it(
    client: AsyncClient, admin_headers: dict[str, str], db_session: AsyncSession, shop: dict[str, Any]
) -> None:
    method_id = await province_method_id(db_session)
    await client.patch(f"{ADMIN_METHODS}/{method_id}", json={"carrier_name": "القدموس"}, headers=admin_headers)
    cleared = await client.patch(f"{ADMIN_METHODS}/{method_id}", json={"carrier_name": "  "}, headers=admin_headers)
    assert cleared.status_code == 200 and cleared.json()["carrier_name"] is None
    too_long = await client.patch(f"{ADMIN_METHODS}/{method_id}", json={"carrier_name": "x" * 101}, headers=admin_headers)
    assert too_long.status_code == 422
