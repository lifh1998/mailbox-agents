"""HTTP 应用的公开入口。按需加载工厂，单独导入路由或服务不会加载部署资源。"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .factory import create_app

__all__ = ["create_app"]


def __getattr__(name: str):
    if name == "create_app":
        from .factory import create_app
        return create_app
    raise AttributeError(name)
