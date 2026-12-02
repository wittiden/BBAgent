from dataclasses import dataclass

from fastapi import status
from keycloak import (
    KeycloakAdmin,
    KeycloakAuthenticationError,
    KeycloakError,
    KeycloakGetError,
    KeycloakOpenID,
)

from app.common.decorators.exception import kcerrorfunc
from app.common.dtos.users.dtos import AdminFullUserInfoDTO, FullUserInfoDTO
from app.common.exceptions.users.exceptions import ShowUserError
from app.modules.users.ports.show import (
    ShowActiveUsersCountPort,
    ShowActiveUsersPort,
    ShowCurrentPort,
    ShowRowUserPort,
    ShowRowUsersPort,
    ShowUserPort,
    ShowUsersCountPort,
    ShowUsersPort,
)


@dataclass(slots=True)
class ShowMeAdapter(ShowCurrentPort):
    """Адаптер по показу своего пользователя"""

    _keycloak_openid: KeycloakOpenID
    _keycloak_admin: KeycloakAdmin

    @kcerrorfunc
    async def execute(self, access_token: str) -> FullUserInfoDTO:
        try:
            result = await self._keycloak_openid.a_userinfo(access_token)

        except (KeycloakGetError, KeycloakAuthenticationError) as exc:
            raise ShowUserError(
                description="Invalid access token",
                status_code=status.HTTP_401_UNAUTHORIZED,
            ) from exc

        try:
            user = await self._keycloak_admin.a_get_user(str(result.get("sub") or ""))
        except KeycloakError:
            user = {}
        phone_values = (user.get("attributes") or {}).get("phone") or []
        if isinstance(phone_values, str):
            phone = phone_values.strip() or None
        else:
            phone = str(phone_values[0]).strip() if phone_values else None
        result["phone"] = phone

        return FullUserInfoDTO.model_validate(result)


@dataclass(slots=True)
class ShowUserAdapter(ShowUserPort):
    """Адаптер по показу пользователя"""

    _keycloak_admin: KeycloakAdmin

    @kcerrorfunc
    async def execute(self, user_id: str) -> AdminFullUserInfoDTO:
        try:
            result = await self._keycloak_admin.a_get_user(user_id)

        except KeycloakGetError as exc:
            raise ShowUserError(
                description="User not found",
                status_code=status.HTTP_404_NOT_FOUND,
            ) from exc

        return AdminFullUserInfoDTO.model_validate(result)


@dataclass(slots=True)
class ShowRowUserAdapter(ShowRowUserPort):
    """Адаптер по показу сырого пользователя"""

    _keycloak_admin: KeycloakAdmin

    @kcerrorfunc
    async def execute(self, user_id: str) -> dict:
        try:
            result = await self._keycloak_admin.a_get_user(user_id)

        except KeycloakGetError as exc:
            raise ShowUserError(
                description="User not found",
                status_code=status.HTTP_404_NOT_FOUND,
            ) from exc

        return result


async def _show_users(
    query: dict, keycloak_admin: KeycloakAdmin
) -> list[AdminFullUserInfoDTO]:
    try:
        users = await keycloak_admin.a_get_users(query)

    except KeycloakGetError as exc:
        raise ShowUserError(
            description="User not found",
            status_code=status.HTTP_404_NOT_FOUND,
        ) from exc

    return [AdminFullUserInfoDTO.model_validate(user) for user in users]


@dataclass(slots=True)
class ShowUsersAdapter(ShowUsersPort):
    """Адаптер показа всех пользователей"""

    _keycloak_admin: KeycloakAdmin

    @kcerrorfunc
    async def execute(self, query: dict) -> list[AdminFullUserInfoDTO]:
        return await _show_users(query, self._keycloak_admin)


@dataclass(slots=True)
class ShowRowUsersAdapter(ShowRowUsersPort):
    """Адаптер показа всех сырых пользователей"""

    _keycloak_admin: KeycloakAdmin

    @kcerrorfunc
    async def execute(self, query: dict) -> list[dict]:
        try:
            users = await self._keycloak_admin.a_get_users(query)

        except KeycloakGetError as exc:
            raise ShowUserError(
                description="User not found",
                status_code=status.HTTP_404_NOT_FOUND,
            ) from exc

        return users


@dataclass(slots=True)
class ShowActiveUsersAdapter(ShowActiveUsersPort):
    """Адаптер показа всех активных пользователей"""

    _keycloak_admin: KeycloakAdmin

    @kcerrorfunc
    async def execute(self, query: dict) -> list[AdminFullUserInfoDTO]:
        return await _show_users(query, self._keycloak_admin)


@dataclass(slots=True)
class ShowUsersCountAdapter(ShowUsersCountPort):
    """Адаптер показа количества пользователей"""

    _keycloak_admin: KeycloakAdmin

    @kcerrorfunc
    async def execute(self) -> int:
        return await self._keycloak_admin.a_users_count()


@dataclass(slots=True)
class ShowActiveUsersCountAdapter(ShowActiveUsersCountPort):
    """Адаптер показа количества активных пользователей"""

    _keycloak_admin: KeycloakAdmin

    @kcerrorfunc
    async def execute(self, query: dict) -> int:
        return await self._keycloak_admin.a_users_count(query)
