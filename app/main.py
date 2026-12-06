"""FastAPI 应用入口。

本地运行：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
容器运行：``docker compose up --build``，然后打开 http://localhost:8000/docs
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .api import router
from .core import ConfigError, Store
from .seed import build_seed_snapshot

SERVICE_NAME = "园区备份网段共享 · 虚拟路由域导入服务"
SERVICE_VERSION = "1.0.0"


def create_app(store: Store | None = None, *, seed: bool = True) -> FastAPI:
    """构造应用。

    ``store`` 可注入（测试用）；默认创建带演示种子数据的存储。
    """
    app = FastAPI(
        title=SERVICE_NAME,
        version=SERVICE_VERSION,
        description=(
            "把园区备份网段共享给指定虚拟路由域的 FastAPI 服务。\n\n"
            "核心规则：\n"
            "1. 每个路由域维护本地 IPv4 路由与**有序**可导入源域列表；\n"
            "2. 只导入源域的**本地路由**，导入项不再转供其他域（无传递导入）；\n"
            "3. 选路先比最长前缀；同前缀时本地路由优先，再按导入源顺序裁决；\n"
            "4. 撤路由/撤导入关系后，新查询自动改走剩余路由或返回不可达；\n"
            "5. 配置以不可变快照发布，整批查询共用同一快照，失败更新整体保留原配置。\n\n"
            "交互式演示见 Swagger UI（本页）；端到端脚本见 ``scripts/demo.sh``。"
        ),
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    if store is None:
        store = Store(build_seed_snapshot(version=1) if seed else None)
    app.state.store = store

    app.include_router(router)

    @app.exception_handler(ConfigError)
    async def _config_error_handler(_request: Request, exc: ConfigError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )

    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/docs", status_code=302)

    return app


app = create_app()
