from app.common.configs.base import BaseConfig


class KeycloakConfig(BaseConfig):
    """Схема конфигурации keycloak"""

    KC_URL: str = "http://keycloak:8080"
    KC_COMPUTER_URL: str = "http://localhost:8080"
    KC_REALM: str = "realm"
    KC_CLIENT_ID: str = "client"
    KC_ADMIN_ID: str = "admin"
    KC_CLIENT_SECRET: str = ""
    KC_ADMIN_SECRET: str = ""
    KC_ADMIN_USERNAME: str = "admin"
    KC_ADMIN_PASSWORD: str = ""
    KC_VERIFY_SSL: bool = False
    KC_BOOTSTRAP_ON_STARTUP: bool = True
    KC_BOOTSTRAP_USER_PASSWORD: str = "bbagent-demo-123"
    KC_BOOTSTRAP_ACCOUNTANT_PHONE: str = ""
    KC_APP_REDIRECT_URI: str = ""


keycloak_config = KeycloakConfig()
