# ruff: noqa: E402

from .config import Settings

_config = Settings.get_config(
    strict=False
)  # before any library module reads its own config

from openg2p_fastapi_common.app import Initializer as BaseInitializer

from .controllers.auth import AuthController
from .controllers.catalogue import CatalogueController
from .controllers.groups import GroupsController
from .controllers.users import UsersController
from .envelope import RbacExceptionHandler


class Initializer(BaseInitializer):
    def init_db(self):
        pass

    def initialize(self, **kwargs):
        super().initialize()
        RbacExceptionHandler()  # replaces the library's error body with our envelope

        AuthController().post_init()
        CatalogueController().post_init()
        GroupsController().post_init()
        UsersController().post_init()
