from uuid import uuid4

import factory
from factory import Faker, LazyFunction

from tests.fakes.keycloak import FakeKeycloak


class UserDictFactory(factory.Factory):
    """Фабрика пользователя в формате Keycloak Admin API."""

    class Meta:
        model = dict

    id = LazyFunction(uuid4)
    username = Faker("user_name")
    email = Faker("email")
    emailVerified = True
    enabled = True
    firstName = Faker("first_name")
    lastName = Faker("last_name")
    attributes = {}
    realmRoles = []


def build_fake_keycloak() -> FakeKeycloak:
    admin = UserDictFactory.build(
        id="admin-id",
        username="admin",
        email="admin@example.com",
        realmRoles=["admin", "free"],
    )
    user = UserDictFactory.build(
        id="user-id",
        username="user",
        email="user@example.com",
        attributes={"phone": ["+375291112233"]},
        realmRoles=["free"],
    )
    closed = UserDictFactory.build(
        id="closed-id",
        username="closed",
        email="closed@example.com",
        enabled=False,
        emailVerified=False,
        realmRoles=["free"],
    )

    fake = FakeKeycloak(
        users={
            admin["id"]: admin,
            user["id"]: user,
            closed["id"]: closed,
        },
        tokens={
            "admin-token": admin["id"],
            "user-token": user["id"],
            "closed-token": closed["id"],
        },
    )
    return fake
