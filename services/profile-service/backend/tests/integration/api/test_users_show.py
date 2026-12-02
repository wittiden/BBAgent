import pytest
from fastapi import status

from app.common.dtos.users.dtos import FullUserInfoDTO


class TestShowMeRouter:
    """Интеграционные тесты GET /api/v1/users/me."""

    @pytest.mark.integration
    @pytest.mark.asyncio
    async def test_show_me(self, client, user_headers):
        response = await client.get(
            "/api/v1/users/me",
            headers=user_headers,
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json().keys() == FullUserInfoDTO.model_fields.keys()
        assert response.json()["sub"] == "user-id"
        assert response.json()["preferred_username"] == "user"
        assert response.json()["phone"] == "+375291112233"

    @pytest.mark.integration
    @pytest.mark.asyncio
    async def test_show_me_without_token(self, client):
        response = await client.get("/api/v1/users/me")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    @pytest.mark.integration
    @pytest.mark.asyncio
    async def test_show_me_with_invalid_token(self, client):
        response = await client.get(
            "/api/v1/users/me",
            headers={"Authorization": "Bearer invalid-token"},
        )

        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert response.json()["title"] == "ShowUserError"
