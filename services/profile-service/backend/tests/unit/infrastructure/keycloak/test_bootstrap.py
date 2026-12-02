from __future__ import annotations

from typing import Any

import pytest

from app.common.configs.keycloak import keycloak_config
from app.common.enums.roles import RolesEnum
from app.infrastructure.keycloak.bootstrap import (
    BANK_PROFILE_ATTRIBUTES,
    REALM_MANAGEMENT_ROLES,
    bootstrap_keycloak,
)


class FakeBootstrapKeycloakAdmin:
    def __init__(self) -> None:
        self.current_realm = "master"
        self.realms: dict[str, dict[str, Any]] = {"master": {"realm": "master"}}
        self.user_profiles: dict[str, dict[str, Any]] = {}
        self.realm_roles: dict[str, dict[str, dict[str, Any]]] = {}
        self.clients: dict[str, dict[str, dict[str, Any]]] = {}
        self.client_roles: dict[str, list[dict[str, Any]]] = {
            "realm-mgmt-uuid": [
                {"id": f"rm-{name}", "name": name} for name in REALM_MANAGEMENT_ROLES
            ]
        }
        self.service_account_roles: dict[str, list[str]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.user_realm_roles: dict[str, list[dict[str, Any]]] = {}
        self._counter = 0

    def change_current_realm(self, realm_name: str) -> None:
        self.current_realm = realm_name

    async def a_get_realms(self) -> list[dict[str, Any]]:
        return list(self.realms.values())

    async def a_create_realm(self, payload: dict[str, Any]) -> None:
        realm = payload["realm"]
        self.realms[realm] = payload
        self.user_profiles.setdefault(
            realm,
            {"attributes": [{"name": "username"}], "unmanagedAttributePolicy": "DISABLED"},
        )
        self.realm_roles.setdefault(realm, {})
        self.clients.setdefault(
            realm,
            {
                "realm-mgmt-uuid": {
                    "id": "realm-mgmt-uuid",
                    "clientId": "realm-management",
                }
            },
        )

    async def a_get_realm_users_profile(self) -> dict[str, Any]:
        return dict(self.user_profiles[self.current_realm])

    async def a_update_realm_users_profile(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.user_profiles[self.current_realm] = payload
        return payload

    async def a_get_realm_roles(self) -> list[dict[str, Any]]:
        return list(self.realm_roles[self.current_realm].values())

    async def a_create_realm_role(self, payload: dict[str, Any]) -> str:
        name = payload["name"]
        self.realm_roles[self.current_realm][name] = {"id": f"role-{name}", "name": name}
        return name

    async def a_get_clients(self, query: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        all_clients = list(self.clients[self.current_realm].values())
        if query and "clientId" in query:
            return [c for c in all_clients if c.get("clientId") == query["clientId"]]
        return all_clients

    async def a_create_client(self, payload: dict[str, Any]) -> str:
        self._counter += 1
        uid = f"client-{self._counter}"
        self.clients[self.current_realm][uid] = {"id": uid, **payload}
        return uid

    async def a_update_client(self, client_uuid: str, payload: dict[str, Any]) -> None:
        self.clients[self.current_realm][client_uuid] = {"id": client_uuid, **payload}

    async def a_get_client_id(self, client_id: str) -> str:
        for uid, item in self.clients[self.current_realm].items():
            if item.get("clientId") == client_id:
                return uid
        return ""

    async def a_get_client_service_account_user(self, client_uuid: str) -> dict[str, Any]:
        return {"id": f"sa-{client_uuid}", "username": f"service-account-{client_uuid}"}

    async def a_get_client_roles(self, client_uuid: str) -> list[dict[str, Any]]:
        return self.client_roles.get(client_uuid, [])

    async def a_assign_client_role(
        self, user_id: str, client_id: str, roles: list[dict[str, Any]]
    ) -> dict[str, Any]:
        del client_id
        existing = self.service_account_roles.setdefault(user_id, [])
        for role in roles:
            if role["name"] not in existing:
                existing.append(role["name"])
        return {}

    async def a_get_users(self, query: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        users = list(self.users.values())
        if query and "username" in query:
            users = [u for u in users if u.get("username") == query["username"]]
        return users

    async def a_create_user(self, payload: dict[str, Any]) -> str:
        self._counter += 1
        uid = f"user-{self._counter}"
        self.users[uid] = {"id": uid, **payload}
        self.user_realm_roles[uid] = []
        return uid

    async def a_update_user(self, user_id: str, payload: dict[str, Any]) -> None:
        self.users[user_id] = {**self.users[user_id], **payload}

    async def a_get_realm_roles_of_user(self, user_id: str) -> list[dict[str, Any]]:
        return list(self.user_realm_roles.get(user_id, []))

    async def a_assign_realm_roles(
        self, user_id: str, roles: list[dict[str, Any]]
    ) -> None:
        current = self.user_realm_roles.setdefault(user_id, [])
        current_names = {r["name"] for r in current}
        for role in roles:
            if role["name"] not in current_names:
                current.append(role)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_bootstrap_keycloak_provisions_realm_roles_clients_and_seed_users_idempotently() -> None:
    admin = FakeBootstrapKeycloakAdmin()

    await bootstrap_keycloak(admin, default_password="test-password-123")
    # Run a second time to verify idempotency.
    await bootstrap_keycloak(admin, default_password="test-password-123")

    realm = keycloak_config.KC_REALM
    assert realm in admin.realms

    profile = admin.user_profiles[realm]
    assert profile["unmanagedAttributePolicy"] == "ADMIN_EDIT"
    attr_names = {attr["name"] for attr in profile["attributes"]}
    assert set(BANK_PROFILE_ATTRIBUTES) <= attr_names

    assert set(admin.realm_roles[realm].keys()) == {r.value for r in RolesEnum}

    clients_by_id = {
        c["clientId"]: c for c in admin.clients[realm].values()
    }
    assert keycloak_config.KC_CLIENT_ID in clients_by_id
    assert clients_by_id[keycloak_config.KC_CLIENT_ID]["directAccessGrantsEnabled"] is True
    assert keycloak_config.KC_ADMIN_ID in clients_by_id
    assert clients_by_id[keycloak_config.KC_ADMIN_ID]["serviceAccountsEnabled"] is True

    sa_uid = f"sa-{clients_by_id[keycloak_config.KC_ADMIN_ID]['id']}"
    assert set(admin.service_account_roles[sa_uid]) == set(REALM_MANAGEMENT_ROLES)

    users_by_name = {u["username"]: u for u in admin.users.values()}
    assert set(users_by_name.keys()) == {"director", "accountant", "viewer", "bank_admin"}

    director = users_by_name["director"]
    assert director["attributes"]["phone"] == ["+375291112244"]
    assert director["attributes"]["bank_client_id"] == ["2000000020"]
    assert director["attributes"]["bank_user_id"] == ["30700048"]
    assert director["attributes"]["position_id"] == ["1100000026"]
    assert director["attributes"]["sign_limit"] == ["1000000.00"]
    assert {r["name"] for r in admin.user_realm_roles[director["id"]]} == {
        "CLIENT_ADMIN",
        "CLIENT_USER",
        "ultima",
    }

    accountant = users_by_name["accountant"]
    assert accountant["attributes"]["phone"] == ["+375291112233"]
    assert accountant["attributes"]["bank_client_id"] == ["2000000020"]
    assert accountant["attributes"]["bank_user_id"] == ["30700047"]
    assert accountant["attributes"]["position_id"] == ["1100000025"]
    assert accountant["attributes"]["sign_limit"] == ["5000.00"]
    assert {r["name"] for r in admin.user_realm_roles[accountant["id"]]} == {
        "CLIENT_ACCOUNTANT",
        "CLIENT_USER",
        "standard",
    }

    bank_admin = users_by_name["bank_admin"]
    assert {r["name"] for r in admin.user_realm_roles[bank_admin["id"]]} == {
        "BANK_ADMIN",
        "admin",
    }
