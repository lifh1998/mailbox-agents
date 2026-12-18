"""HTTP 层：路由、前端装配、会话依赖。

`app` 提供通用入口，`create_app` 供具体应用装配专家与资源。
"""

from .app import app, create_app

__all__ = ["app", "create_app"]
