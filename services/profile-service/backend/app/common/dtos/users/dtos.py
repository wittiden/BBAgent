from app.common.dtos.base import BaseDTO


class CreateUserInfoDTO(BaseDTO):
    """DTO передачи данных созданного пользователя"""

    user_id: str


class FullUserInfoDTO(BaseDTO):
    """DTO передачи полных данных пользователя"""

    sub: str
    email_verified: bool
    preferred_username: str
    email: str
    name: str | None = None
    given_name: str | None = None
    family_name: str | None = None
    phone: str | None = None


class AdminFullUserInfoDTO(BaseDTO):
    """DTO для передачи полных данных пользователя админу"""

    id: str
    username: str
    email: str | None = None
    emailVerified: bool
    enabled: bool
    firstName: str | None = None
    lastName: str | None = None
