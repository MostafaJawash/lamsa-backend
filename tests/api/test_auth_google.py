from datetime import timedelta

import pytest
from httpx import AsyncClient

from app.core import security
from app.integrations.google.auth import GoogleIdentity
from app.modules.auth.service import MAX_FAILED_PER_PHONE
from conftest import PASSWORD, bearer, error_code, login, phone, register, verification_token

pytestmark = pytest.mark.anyio

IDENTITY = GoogleIdentity(sub="google-sub-1", email="layla@example.com", name="Layla")


async def start(client: AsyncClient, token: str = "tok") -> dict:
    response = await client.post("/api/v1/auth/google", json={"id_token": token, "device_name": "iPhone"})
    assert response.status_code == 200, response.text
    return response.json()


async def complete(
    client: AsyncClient, signup_token: str, n: int, name: str = "ليلى", *, verified: bool = True
) -> object:
    """verified=False: no phone token (for tests that fail before the phone is looked at)."""
    token = await verification_token(client, phone(n), signup_token=signup_token) if verified else None
    return await client.post(
        "/api/v1/auth/google/complete",
        json={"signup_token": signup_token, "name": name, "phone": phone(n), "phone_verification_token": token},
    )


async def test_new_user_gets_signup_token_then_completes(client: AsyncClient, google: dict) -> None:
    google["tok"] = IDENTITY

    first = await start(client)
    assert first["registered"] is False
    assert first["tokens"] is None
    assert first["profile"] == {"email": "layla@example.com", "name": "Layla"}
    assert first["signup_token"]

    response = await complete(client, first["signup_token"], 40)
    assert response.status_code == 201, response.text
    user = response.json()["user"]
    assert user["auth_provider"] == "google"
    assert user["email"] == "layla@example.com"
    assert user["name"] == "ليلى"
    assert user["phone"] == phone(40)


async def test_existing_user_gets_tokens(client: AsyncClient, google: dict) -> None:
    google["tok"] = IDENTITY
    first = await start(client)
    created = (await complete(client, first["signup_token"], 41)).json()

    again = await start(client)
    assert again["registered"] is True
    assert again["signup_token"] is None
    tokens = again["tokens"]
    assert tokens["user"]["id"] == created["user"]["id"]
    me = await client.get("/api/v1/users/me", headers=bearer(tokens["access_token"]))
    assert me.status_code == 200


async def test_invalid_google_token(client: AsyncClient, google: dict) -> None:
    response = await client.post("/api/v1/auth/google", json={"id_token": "not-known"})
    assert response.status_code == 401
    assert error_code(response) == "GOOGLE_TOKEN_INVALID"


async def test_expired_signup_token(client: AsyncClient) -> None:
    expired = security.create_signup_token("sub-x", "x@example.com", "X", lifetime=timedelta(seconds=-5))
    response = await complete(client, expired, 42, verified=False)
    assert response.status_code == 401
    assert error_code(response) == "TOKEN_EXPIRED"


async def test_already_registered(client: AsyncClient, google: dict) -> None:
    google["tok"] = IDENTITY
    first = await start(client)
    second = await start(client)  # e.g. two devices started signup at the same time
    assert (await complete(client, first["signup_token"], 43)).status_code == 201

    response = await complete(client, second["signup_token"], 44)
    assert response.status_code == 409
    assert error_code(response) == "ALREADY_REGISTERED"


async def test_phone_taken_on_complete(client: AsyncClient, google: dict) -> None:
    await register(client, 45)
    google["tok"] = IDENTITY
    first = await start(client)
    response = await complete(client, first["signup_token"], 45, verified=False)
    assert response.status_code == 409
    assert error_code(response) == "PHONE_TAKEN"


async def test_access_token_rejected_as_signup_token(client: AsyncClient) -> None:
    data = await register(client, 46)
    response = await complete(client, data["access_token"], 47, verified=False)
    assert response.status_code == 401
    assert error_code(response) == "TOKEN_INVALID"


async def test_signup_token_rejected_as_access_token(client: AsyncClient, google: dict) -> None:
    google["tok"] = IDENTITY
    signup_token = (await start(client))["signup_token"]
    response = await client.get("/api/v1/users/me", headers=bearer(signup_token))
    assert response.status_code == 401
    assert error_code(response) == "TOKEN_INVALID"


async def test_disabled_google_user_cannot_sign_in(client: AsyncClient, google: dict, db_session) -> None:
    from app.modules.users.models import User

    google["tok"] = IDENTITY
    created = (await complete(client, (await start(client))["signup_token"], 48)).json()
    user = await db_session.get(User, created["user"]["id"])
    user.is_active = False
    await db_session.commit()

    response = await client.post("/api/v1/auth/google", json={"id_token": "tok"})
    assert response.status_code == 403
    assert error_code(response) == "ACCOUNT_DISABLED"


# ------------------------------------------------------------------ linking to a phone account


async def phone_user_with_email(client: AsyncClient, n: int, email: str = "layla@example.com") -> dict:
    data = await register(client, n)
    response = await client.patch("/api/v1/users/me", json={"email": email}, headers=bearer(data["access_token"]))
    assert response.status_code == 200, response.text
    return data


async def link(client: AsyncClient, link_token: str, password: str = PASSWORD) -> object:
    return await client.post(
        "/api/v1/auth/google/link", json={"link_token": link_token, "password": password, "device_name": "iPhone"}
    )


async def test_matching_email_asks_for_the_password_instead_of_creating_an_account(
    client: AsyncClient, google: dict
) -> None:
    await phone_user_with_email(client, 60)
    google["tok"] = GoogleIdentity(sub="google-sub-1", email="Layla@Example.com", name="Layla")

    first = await start(client)
    assert first["registered"] is False
    assert first["link_required"] is True
    assert first["link_token"]
    assert first["signup_token"] is None
    assert first["tokens"] is None
    assert first["profile"] == {"email": "Layla@Example.com", "name": "Layla"}


async def test_link_success_then_both_methods_work(client: AsyncClient, google: dict) -> None:
    created = await phone_user_with_email(client, 61)
    google["tok"] = IDENTITY

    response = await link(client, (await start(client))["link_token"])
    assert response.status_code == 200, response.text
    user = response.json()["user"]
    assert user["id"] == created["user"]["id"]
    assert user["auth_provider"] == "phone"  # unchanged: the password keeps working

    again = await start(client)  # Google now signs in straight away, to the same account
    assert again["registered"] is True
    assert again["link_required"] is False
    assert again["tokens"]["user"]["id"] == created["user"]["id"]

    by_password = await login(client, 61)
    assert by_password.status_code == 200
    assert by_password.json()["user"]["id"] == created["user"]["id"]


async def test_link_wrong_password_does_not_link(client: AsyncClient, google: dict) -> None:
    await phone_user_with_email(client, 62)
    google["tok"] = IDENTITY
    link_token = (await start(client))["link_token"]

    response = await link(client, link_token, password="Wrong-pass9")
    assert response.status_code == 401
    assert error_code(response) == "GOOGLE_LINK_PASSWORD_INCORRECT"

    again = await start(client)  # still not linked
    assert again["link_required"] is True


async def test_link_wrong_password_is_rate_limited_with_the_phone_login(client: AsyncClient, google: dict) -> None:
    await phone_user_with_email(client, 63)
    google["tok"] = IDENTITY
    link_token = (await start(client))["link_token"]

    for _ in range(MAX_FAILED_PER_PHONE):
        assert error_code(await link(client, link_token, "Wrong-pass9")) == "GOOGLE_LINK_PASSWORD_INCORRECT"
    blocked = await link(client, link_token)  # even the right password
    assert blocked.status_code == 429
    assert error_code(blocked) == "TOO_MANY_ATTEMPTS"


async def test_email_on_several_accounts_is_refused_without_linking(client: AsyncClient, google: dict) -> None:
    await phone_user_with_email(client, 64)
    await phone_user_with_email(client, 65)
    google["tok"] = IDENTITY

    response = await client.post("/api/v1/auth/google", json={"id_token": "tok"})
    assert response.status_code == 409
    assert error_code(response) == "GOOGLE_EMAIL_AMBIGUOUS"


async def test_unverified_email_claim_is_rejected_by_the_verifier(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.integrations.google import auth as google_auth
    from app.shared.exceptions import AppError

    claims = {"sub": "s", "email": "layla@example.com", "email_verified": False}
    monkeypatch.setattr(google_auth.settings, "GOOGLE_CLIENT_IDS", ["web-id"])
    monkeypatch.setattr(google_auth, "_verify_with_google", lambda token: claims)
    with pytest.raises(AppError) as exc:
        await google_auth.verify_google_id_token("tok")
    assert exc.value.code == "GOOGLE_TOKEN_INVALID"


async def test_link_disabled_account(client: AsyncClient, google: dict, db_session) -> None:
    from app.modules.users.models import User

    created = await phone_user_with_email(client, 67)
    user = await db_session.get(User, created["user"]["id"])
    user.is_active = False
    await db_session.commit()
    google["tok"] = IDENTITY

    response = await client.post("/api/v1/auth/google", json={"id_token": "tok"})
    assert response.status_code == 403
    assert error_code(response) == "ACCOUNT_DISABLED"


async def test_link_token_for_an_account_disabled_after_the_token(
    client: AsyncClient, google: dict, db_session
) -> None:
    from app.modules.users.models import User
    from sqlalchemy import select

    created = await phone_user_with_email(client, 68)
    google["tok"] = IDENTITY
    link_token = (await start(client))["link_token"]
    user = await db_session.get(User, created["user"]["id"])
    user.is_active = False
    await db_session.commit()

    response = await link(client, link_token)
    assert response.status_code == 403
    assert error_code(response) == "ACCOUNT_DISABLED"
    fresh = await db_session.scalar(
        select(User).where(User.id == created["user"]["id"]).execution_options(populate_existing=True)
    )
    assert fresh.google_sub is None


async def test_link_token_is_stale_if_the_email_changed(client: AsyncClient, google: dict) -> None:
    created = await phone_user_with_email(client, 69)
    google["tok"] = IDENTITY
    link_token = (await start(client))["link_token"]
    await client.patch(
        "/api/v1/users/me", json={"email": "other@example.com"}, headers=bearer(created["access_token"])
    )

    response = await link(client, link_token)
    assert response.status_code == 401
    assert error_code(response) == "TOKEN_INVALID"


async def test_expired_or_wrong_type_link_token(client: AsyncClient, google: dict) -> None:
    created = await phone_user_with_email(client, 70)
    expired = security.create_link_token("s", "layla@example.com", created["user"]["id"], lifetime=timedelta(seconds=-5))
    response = await link(client, expired)
    assert response.status_code == 401
    assert error_code(response) == "TOKEN_EXPIRED"

    signup = security.create_signup_token("s", "layla@example.com", "L")
    assert error_code(await link(client, signup)) == "TOKEN_INVALID"
    assert error_code(await link(client, created["access_token"])) == "TOKEN_INVALID"

    google["tok"] = IDENTITY
    link_token = (await start(client))["link_token"]
    assert error_code(await complete(client, link_token, 71, verified=False)) == "TOKEN_INVALID"  # not a signup token
    me = await client.get("/api/v1/users/me", headers=bearer(link_token))
    assert error_code(me) == "TOKEN_INVALID"


async def test_google_sub_already_on_another_account_cannot_be_linked(client: AsyncClient, google: dict) -> None:
    google["tok"] = IDENTITY
    first = await start(client)  # no phone account with this email yet: normal signup
    assert (await complete(client, first["signup_token"], 72)).status_code == 201

    await phone_user_with_email(client, 73, email="layla@example.com")
    # The sub now belongs to the Google account: signing in goes to it, no link offered.
    again = await start(client)
    assert again["registered"] is True and again["link_required"] is False


async def test_email_of_a_linked_or_google_account_is_not_a_link_target(client: AsyncClient, google: dict) -> None:
    await phone_user_with_email(client, 74)
    google["tok"] = IDENTITY
    assert (await link(client, (await start(client))["link_token"])).status_code == 200

    # Another Google identity with the same email: the phone account already has a Google
    # login, so this one gets a normal signup instead of a second link.
    google["tok2"] = GoogleIdentity(sub="google-sub-2", email="layla@example.com", name="Layla 2")
    other = await start(client, "tok2")
    assert other["link_required"] is False
    assert other["signup_token"]
