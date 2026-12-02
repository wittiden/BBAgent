from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from keycloak import KeycloakAdmin, KeycloakConnectionError, KeycloakError
from loguru import logger

from app.common.configs.keycloak import keycloak_config
from app.common.enums.roles import RolesEnum

BANK_PROFILE_ATTRIBUTES = (
    "phone",
    "bank_client_id",
    "bank_user_id",
    "position_id",
    "sign_limit",
    "signature_level",
    "account_closed_at",
)

REALM_MANAGEMENT_ROLES = (
    "view-users",
    "query-users",
    "manage-users",
    "view-realm",
    "manage-realm",
)


@dataclass(frozen=True, slots=True)
class SeedUserSpec:
    """Specification for an idempotently provisioned Keycloak test user."""

    username: str
    email: str
    first_name: str
    last_name: str
    roles: tuple[str, ...]
    attributes: dict[str, list[str]]


SEED_USERS: tuple[SeedUserSpec, ...] = (
    SeedUserSpec(
        username="director",
        email="director@bbagent.local",
        first_name="Анатолий",
        last_name="Васин",
        roles=(
            RolesEnum.CLIENT_ADMIN.value,
            RolesEnum.CLIENT_USER.value,
            RolesEnum.ULTIMA.value,
        ),
        attributes={
            "phone": ["+375291112244"],
            "bank_client_id": ["2000000020"],
            "bank_user_id": ["30700048"],
            "position_id": ["1100000026"],
            "sign_limit": ["1000000.00"],
            "signature_level": ["FIRST"],
        },
    ),
    SeedUserSpec(
        username="accountant",
        email="accountant@bbagent.local",
        first_name="Александр",
        last_name="Васин",
        roles=(
            RolesEnum.CLIENT_ACCOUNTANT.value,
            RolesEnum.CLIENT_USER.value,
            RolesEnum.STANDARD.value,
        ),
        attributes={
            "phone": ["+375291112233"],
            "bank_client_id": ["2000000020"],
            "bank_user_id": ["30700047"],
            "position_id": ["1100000025"],
            "sign_limit": ["5000.00"],
            "signature_level": ["FIRST"],
        },
    ),
    SeedUserSpec(
        username="viewer",
        email="viewer@bbagent.local",
        first_name="Иван",
        last_name="Петров",
        roles=(
            RolesEnum.CLIENT_USER.value,
            RolesEnum.FREE.value,
        ),
        attributes={
            "phone": ["+375291112255"],
            "bank_client_id": ["2000000020"],
            "bank_user_id": ["30700049"],
            "position_id": ["1100000030"],
        },
    ),
    SeedUserSpec(
        username="bank_admin",
        email="bank-admin@bbagent.local",
        first_name="Bank",
        last_name="Admin",
        roles=(
            RolesEnum.BANK_ADMIN.value,
            RolesEnum.ADMIN.value,
        ),
        attributes={},
    ),
)


async def _ensure_realm(admin: KeycloakAdmin, realm_name: str) -> None:
    realms = await admin.a_get_realms()
    if not any(item.get("realm") == realm_name for item in realms):
        await admin.a_create_realm(
            {
                "realm": realm_name,
                "enabled": True,
                "displayName": "BBAgent Profile Service",
            }
        )
        logger.info("Created Keycloak realm '{}'", realm_name)
    admin.change_current_realm(realm_name)


async def _ensure_user_profile(admin: KeycloakAdmin) -> None:
    profile: dict[str, Any] = await admin.a_get_realm_users_profile()
    attributes = list(profile.get("attributes") or [])
    existing_names = {attr.get("name") for attr in attributes}

    changed = profile.get("unmanagedAttributePolicy") != "ADMIN_EDIT"
    profile["unmanagedAttributePolicy"] = "ADMIN_EDIT"

    for attr_name in BANK_PROFILE_ATTRIBUTES:
        if attr_name not in existing_names:
            attributes.append(
                {
                    "name": attr_name,
                    "displayName": attr_name,
                    "permissions": {
                        "view": ["admin"],
                        "edit": ["admin"],
                    },
                    "multivalued": False,
                }
            )
            changed = True

    if changed:
        profile["attributes"] = attributes
        await admin.a_update_realm_users_profile(profile)
        logger.info("Updated Keycloak User Profile schema for bank attributes")


async def _ensure_realm_roles(admin: KeycloakAdmin) -> dict[str, dict[str, Any]]:
    existing_roles = await admin.a_get_realm_roles()
    existing_names = {role["name"] for role in existing_roles}

    for role in RolesEnum:
        if role.value not in existing_names:
            await admin.a_create_realm_role({"name": role.value})
            logger.info("Created Keycloak realm role '{}'", role.value)

    all_roles = await admin.a_get_realm_roles()
    return {role["name"]: role for role in all_roles}


async def _upsert_client(
    admin: KeycloakAdmin,
    client_id: str,
    payload: dict[str, Any],
) -> str:
    clients = await admin.a_get_clients()
    matched = [item for item in clients if item.get("clientId") == client_id]
    if not matched:
        await admin.a_create_client(payload)
        logger.info("Created Keycloak client '{}'", client_id)
        return await admin.a_get_client_id(client_id)

    client_uuid = str(matched[0]["id"])
    await admin.a_update_client(client_uuid, payload)
    return client_uuid


async def _ensure_clients(admin: KeycloakAdmin) -> None:
    app_client_payload: dict[str, Any] = {
        "clientId": keycloak_config.KC_CLIENT_ID,
        "enabled": True,
        "protocol": "openid-connect",
        "publicClient": False,
        "standardFlowEnabled": True,
        "directAccessGrantsEnabled": True,
        "serviceAccountsEnabled": False,
        "redirectUris": [
            "http://localhost:8001/docs/oauth2-redirect",
            "http://localhost:8001/*",
            "http://localhost:3000/*",
            "http://localhost:5173/*",
            "http://localhost:8000/*",
            "http://localhost:8080/*",
        ],
        "webOrigins": [
            "http://localhost:8001",
            "http://localhost:3000",
            "http://localhost:5173",
            "http://localhost:8000",
            "http://localhost:8080",
        ],
        "protocolMappers": [
            {
                "name": attr,
                "protocol": "openid-connect",
                "protocolMapper": "oidc-usermodel-attribute-mapper",
                "consentRequired": False,
                "config": {
                    "userinfo.token.claim": "true",
                    "user.attribute": attr,
                    "id.token.claim": "true",
                    "access.token.claim": "true",
                    "claim.name": attr,
                    "jsonType.label": "String",
                },
            }
            for attr in (
                "bank_client_id",
                "bank_user_id",
                "position_id",
                "sign_limit",
                "signature_level",
            )
        ],
    }
    if keycloak_config.KC_APP_REDIRECT_URI:
        app_client_payload.update(
            directAccessGrantsEnabled=False,
            redirectUris=[keycloak_config.KC_APP_REDIRECT_URI],
            webOrigins=[],
            attributes={"pkce.code.challenge.method": "S256"},
        )
    if keycloak_config.KC_CLIENT_SECRET:
        app_client_payload["secret"] = keycloak_config.KC_CLIENT_SECRET

    await _upsert_client(admin, keycloak_config.KC_CLIENT_ID, app_client_payload)

    admin_client_payload: dict[str, Any] = {
        "clientId": keycloak_config.KC_ADMIN_ID,
        "enabled": True,
        "protocol": "openid-connect",
        "publicClient": False,
        "standardFlowEnabled": False,
        "directAccessGrantsEnabled": False,
        "serviceAccountsEnabled": True,
        "redirectUris": [
            "http://localhost:8001/*",
            "http://localhost:3000/*",
            "http://localhost:5173/*",
        ],
    }
    if keycloak_config.KC_ADMIN_SECRET:
        admin_client_payload["secret"] = keycloak_config.KC_ADMIN_SECRET

    admin_client_uuid = await _upsert_client(
        admin, keycloak_config.KC_ADMIN_ID, admin_client_payload
    )

    service_account_user = await admin.a_get_client_service_account_user(
        admin_client_uuid
    )
    realm_mgmt_uuid = await admin.a_get_client_id("realm-management")
    if realm_mgmt_uuid:
        realm_mgmt_roles = await admin.a_get_client_roles(realm_mgmt_uuid)
        desired_roles = [
            role
            for role in realm_mgmt_roles
            if role.get("name") in REALM_MANAGEMENT_ROLES
        ]
        if desired_roles:
            await admin.a_assign_client_role(
                service_account_user["id"],
                realm_mgmt_uuid,
                desired_roles,
            )


async def _ensure_seed_users(
    admin: KeycloakAdmin,
    role_map: dict[str, dict[str, Any]],
    default_password: str,
) -> None:
    for spec in SEED_USERS:
        attributes = dict(spec.attributes)
        if spec.username == "accountant" and keycloak_config.KC_BOOTSTRAP_ACCOUNTANT_PHONE:
            attributes["phone"] = [keycloak_config.KC_BOOTSTRAP_ACCOUNTANT_PHONE]
        existing = await admin.a_get_users({"username": spec.username, "exact": "true"})
        matched = [u for u in existing if u.get("username") == spec.username]

        if not matched:
            payload: dict[str, Any] = {
                "username": spec.username,
                "email": spec.email,
                "firstName": spec.first_name,
                "lastName": spec.last_name,
                "enabled": True,
                "emailVerified": True,
                "attributes": attributes,
                "credentials": [
                    {
                        "type": "password",
                        "value": default_password,
                        "temporary": False,
                    }
                ],
            }
            user_id = await admin.a_create_user(payload)
            logger.info("Created Keycloak seed user '{}'", spec.username)
        else:
            user = matched[0]
            user_id = str(user["id"])
            merged_attributes = dict(user.get("attributes") or {})
            merged_attributes.update(attributes)
            await admin.a_update_user(
                user_id,
                {
                    "username": spec.username,
                    "email": spec.email,
                    "firstName": spec.first_name,
                    "lastName": spec.last_name,
                    "enabled": True,
                    "emailVerified": True,
                    "attributes": merged_attributes,
                },
            )

        current_roles = {
            r["name"] for r in await admin.a_get_realm_roles_of_user(user_id)
        }
        missing_roles = [
            role_map[role_name]
            for role_name in spec.roles
            if role_name in role_map and role_name not in current_roles
        ]
        if missing_roles:
            await admin.a_assign_realm_roles(user_id, missing_roles)


async def bootstrap_keycloak(
    admin: KeycloakAdmin | None = None,
    *,
    default_password: str | None = None,
) -> None:
    """Idempotently provision Keycloak realm, user profile, roles, clients, and seed users."""
    password = default_password or keycloak_config.KC_BOOTSTRAP_USER_PASSWORD
    if admin is None:
        if not keycloak_config.KC_ADMIN_PASSWORD:
            logger.warning(
                "Skipping Keycloak bootstrap: KC_ADMIN_PASSWORD is not configured"
            )
            return
        admin = KeycloakAdmin(
            server_url=keycloak_config.KC_URL,
            username=keycloak_config.KC_ADMIN_USERNAME,
            password=keycloak_config.KC_ADMIN_PASSWORD,
            realm_name="master",
            user_realm_name="master",
            verify=keycloak_config.KC_VERIFY_SSL,
            timeout=10,
            max_retries=3,
        )

    await _ensure_realm(admin, keycloak_config.KC_REALM)
    await _ensure_user_profile(admin)
    role_map = await _ensure_realm_roles(admin)
    await _ensure_clients(admin)
    await _ensure_seed_users(admin, role_map, password)
    logger.info("Keycloak bootstrap completed for realm '{}'", keycloak_config.KC_REALM)


async def bootstrap_keycloak_with_retry(
    *,
    attempts: int = 15,
    delay_seconds: float = 2.0,
) -> None:
    """Retry Keycloak bootstrap while Keycloak finishes starting up."""
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            await bootstrap_keycloak()
            return
        except (KeycloakConnectionError, KeycloakError, OSError) as exc:
            last_error = exc
            logger.warning(
                "Keycloak bootstrap attempt {}/{} failed ({}); retrying in {}s",
                attempt,
                attempts,
                type(exc).__name__,
                delay_seconds,
            )
            await asyncio.sleep(delay_seconds)

    if last_error is not None:
        raise last_error


def main() -> None:
    asyncio.run(bootstrap_keycloak_with_retry())


if __name__ == "__main__":
    main()
