from dishka import Provider, Scope, provide
from keycloak import KeycloakAdmin, KeycloakOpenID

from app.infrastructure.users.adapters.input.service.create import (
    AssignRealmRoleAdapter,
    CreateUserAdapter,
)
from app.infrastructure.users.adapters.input.service.delete import (
    DeleteUserAdapter,
    RemoveRealmRoleAdapter,
)
from app.infrastructure.users.adapters.input.service.show import (
    ShowActiveUsersAdapter,
    ShowActiveUsersCountAdapter,
    ShowMeAdapter,
    ShowRowUserAdapter,
    ShowRowUsersAdapter,
    ShowUserAdapter,
    ShowUsersAdapter,
    ShowUsersCountAdapter,
)
from app.infrastructure.users.adapters.input.service.update import (
    CloseMeAdapter,
    RestoreMeAdapter,
    UpdateMeAdapter,
)
from app.modules.users.ports.create import AssignUserRolePort, CreateUserPort
from app.modules.users.ports.delete import DeleteUserPort, RemoveRolePort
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
from app.modules.users.ports.update import (
    CloseCurrentPort,
    RestoreCurrentPort,
    UpdateCurrentPort,
)
from app.modules.users.service.cases.create import AssignRealmRoleCase, CreateUserCase
from app.modules.users.service.cases.delete import DeleteUserCase, RemoveRealmRoleCase
from app.modules.users.service.cases.show import (
    ShowActiveUsersCase,
    ShowActiveUsersCountCase,
    ShowInactiveUsersCase,
    ShowInactiveUsersCountCase,
    ShowMeCase,
    ShowUserCase,
    ShowUsersCase,
    ShowUsersCountCase,
)
from app.modules.users.service.cases.update import (
    CloseMeCase,
    RestoreMeCase,
    SetPasswordCase,
    UpdateMeCase,
)
from app.modules.users.service.facades import ShowUserFacade, ShowUsersCountFacade


class UserAdaptersProvider(Provider):
    """Провайдер по созданию адаптеров пользователя"""

    scope = Scope.REQUEST

    @provide(provides=DeleteUserPort)
    def delete_user_a(self, kc_admin: KeycloakAdmin) -> DeleteUserAdapter:
        return DeleteUserAdapter(kc_admin)

    @provide(provides=RemoveRolePort)
    def remove_realm_role_a(self, kc_admin: KeycloakAdmin) -> RemoveRealmRoleAdapter:
        return RemoveRealmRoleAdapter(kc_admin)

    @provide(provides=RestoreCurrentPort)
    def restore_me_a(
        self, kc_admin: KeycloakAdmin, kc_openid: KeycloakOpenID
    ) -> RestoreMeAdapter:
        return RestoreMeAdapter(_keycloak_admin=kc_admin, _keycloak_openid=kc_openid)

    @provide(provides=CloseCurrentPort)
    def close_me_a(self, kc_admin: KeycloakAdmin) -> CloseMeAdapter:
        return CloseMeAdapter(kc_admin)

    @provide(provides=UpdateCurrentPort)
    def update_me_a(self, kc_admin: KeycloakAdmin) -> UpdateMeAdapter:
        return UpdateMeAdapter(kc_admin)

    @provide(provides=CreateUserPort)
    def create_user_a(self, kc_admin: KeycloakAdmin) -> CreateUserAdapter:
        return CreateUserAdapter(kc_admin)

    @provide(provides=AssignUserRolePort)
    def assign_realm_role_a(self, kc_admin: KeycloakAdmin) -> AssignRealmRoleAdapter:
        return AssignRealmRoleAdapter(kc_admin)

    @provide(provides=ShowCurrentPort)
    def show_me_a(self, kc_openid: KeycloakOpenID, kc_admin: KeycloakAdmin) -> ShowMeAdapter:
        return ShowMeAdapter(_keycloak_openid=kc_openid, _keycloak_admin=kc_admin)

    @provide(provides=ShowUserPort)
    def show_user_a(self, kc_admin: KeycloakAdmin) -> ShowUserAdapter:
        return ShowUserAdapter(kc_admin)

    @provide(provides=ShowRowUserPort)
    def show_row_user_a(self, kc_admin: KeycloakAdmin) -> ShowRowUserAdapter:
        return ShowRowUserAdapter(kc_admin)

    @provide(provides=ShowUsersPort)
    def show_users_a(self, kc_admin: KeycloakAdmin) -> ShowUsersAdapter:
        return ShowUsersAdapter(kc_admin)

    @provide(provides=ShowRowUsersPort)
    def show_row_users_a(self, kc_admin: KeycloakAdmin) -> ShowRowUsersAdapter:
        return ShowRowUsersAdapter(kc_admin)

    @provide(provides=ShowActiveUsersPort)
    def show_active_users_a(self, kc_admin: KeycloakAdmin) -> ShowActiveUsersAdapter:
        return ShowActiveUsersAdapter(kc_admin)

    @provide(provides=ShowUsersCountPort)
    def show_users_count_a(self, kc_admin: KeycloakAdmin) -> ShowUsersCountAdapter:
        return ShowUsersCountAdapter(kc_admin)

    @provide(provides=ShowActiveUsersCountPort)
    def show_active_users_count_a(
        self, kc_admin: KeycloakAdmin
    ) -> ShowActiveUsersCountAdapter:
        return ShowActiveUsersCountAdapter(kc_admin)


class UserCasesProvider(Provider):
    """Провайдер по созданию кейсов пользователя"""

    scope = Scope.REQUEST

    @provide
    def delete_user_c(self, delete_user_p: DeleteUserPort) -> DeleteUserCase:
        return DeleteUserCase(delete_user_p)

    @provide
    def remove_realm_role_c(self, remove_role_p: RemoveRolePort) -> RemoveRealmRoleCase:
        return RemoveRealmRoleCase(remove_role_p)

    @provide
    def create_user_c(self, create_user_p: CreateUserPort) -> CreateUserCase:
        return CreateUserCase(create_user_p)

    @provide
    def assign_realm_role_c(
        self, assign_user_role_p: AssignUserRolePort
    ) -> AssignRealmRoleCase:
        return AssignRealmRoleCase(assign_user_role_p)

    @provide
    def close_me_c(
        self, show_row_user_p: ShowRowUserPort, close_current_p: CloseCurrentPort
    ) -> CloseMeCase:
        return CloseMeCase(show_row_user_p, close_current_p)

    @provide
    def restore_me_c(
        self,
        show_row_users_p: ShowRowUsersPort,
        update_current_p: UpdateCurrentPort,
        restore_current_p: RestoreCurrentPort,
    ) -> RestoreMeCase:
        return RestoreMeCase(
            _show_row_users_port=show_row_users_p,
            _update_current_port=update_current_p,
            _restore_current_port=restore_current_p,
        )

    @provide
    def update_me_c(
        self, show_row_user_p: ShowRowUserPort, update_current_p: UpdateCurrentPort
    ) -> UpdateMeCase:
        return UpdateMeCase(show_row_user_p, update_current_p)

    @provide
    def set_password_c(self, show_users_p: ShowUsersPort) -> SetPasswordCase:
        return SetPasswordCase(show_users_p)

    @provide
    def show_me_c(self, show_current_p: ShowCurrentPort) -> ShowMeCase:
        return ShowMeCase(show_current_p)

    @provide
    def show_user_c(self, show_user_p: ShowUserPort) -> ShowUserCase:
        return ShowUserCase(show_user_p)

    @provide
    def show_users_c(self, show_users_p: ShowUsersPort) -> ShowUsersCase:
        return ShowUsersCase(show_users_p)

    @provide
    def show_active_users_c(
        self, show_active_uses_p: ShowActiveUsersPort
    ) -> ShowActiveUsersCase:
        return ShowActiveUsersCase(show_active_uses_p)

    @provide
    def show_inactive_users_c(
        self, show_users_p: ShowUsersPort
    ) -> ShowInactiveUsersCase:
        return ShowInactiveUsersCase(show_users_p)

    @provide
    def show_users_count_c(
        self, show_users_count_p: ShowUsersCountPort
    ) -> ShowUsersCountCase:
        return ShowUsersCountCase(show_users_count_p)

    @provide
    def show_active_users_count_c(
        self, show_active_users_count_p: ShowActiveUsersCountPort
    ) -> ShowActiveUsersCountCase:
        return ShowActiveUsersCountCase(show_active_users_count_p)

    @provide
    def show_inactive_users_count_c(
        self,
        show_users_count_p: ShowUsersCountPort,
        show_active_users_count_p: ShowActiveUsersCountPort,
    ) -> ShowInactiveUsersCountCase:
        return ShowInactiveUsersCountCase(show_users_count_p, show_active_users_count_p)


class UserFacadesProvider(Provider):
    """Провайдер по созданию фасадов пользователя"""

    scope = Scope.REQUEST

    @provide
    def show_user_facade(
        self,
        show_u: ShowUserCase,
        show_us: ShowUsersCase,
        show_active_u: ShowActiveUsersCase,
        show_inactive_u: ShowInactiveUsersCase,
    ) -> ShowUserFacade:
        return ShowUserFacade(
            _show_users=show_us,
            _show_user=show_u,
            _show_active_users=show_active_u,
            _show_inactive_users=show_inactive_u,
        )

    @provide
    def show_users_count_facade(
        self,
        show_us_c: ShowUsersCountCase,
        show_active_us_c: ShowActiveUsersCountCase,
        show_inactive_us_c: ShowInactiveUsersCountCase,
    ) -> ShowUsersCountFacade:
        return ShowUsersCountFacade(
            _show_users_count=show_us_c,
            _show_active_users_count=show_active_us_c,
            _show_inactive_users_count=show_inactive_us_c,
        )
