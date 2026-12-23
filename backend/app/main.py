"""FastAPI 应用入口与工厂。

`create_app()` 只做装配（含可注入 trace sink），不产生日志配置等副作用；
进程入口在模块层配置日志。进程级 `app` 使用内存 trace sink
（M1 起替换为 PostgreSQL + JSONL 实现）。
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api.account_terminations import campus_router as campus_account_terminations_router
from app.api.account_terminations import school_router as school_account_terminations_router
from app.api.auth import router as auth_router
from app.api.body_limit import BodyLimit, BodySizeLimitMiddleware
from app.api.campus_chat import router as campus_chat_router
from app.api.campus_feedback import router as campus_feedback_router
from app.api.campus_leaves import router as campus_leaves_router
from app.api.campus_messages import router as campus_messages_router
from app.api.health import router as health_router
from app.api.metrics import router as metrics_router
from app.api.platform_account_terminations import (
    router as platform_account_terminations_router,
)
from app.api.platform_audit import router as platform_audit_router
from app.api.platform_configs import router as platform_configs_router
from app.api.platform_messages import router as platform_messages_router
from app.api.platform_rbac import router as platform_rbac_router
from app.api.platform_tenants import router as platform_tenants_router
from app.api.school_approvals import approval_types_router
from app.api.school_approvals import router as school_approvals_router
from app.api.school_feedback import router as school_feedback_router
from app.api.school_imports import router as school_imports_router
from app.api.school_kb import router as school_kb_router
from app.api.school_messages import router as school_messages_router
from app.api.school_org import router as school_org_router
from app.api.school_personnel import router as school_personnel_router
from app.api.school_rbac import router as school_rbac_router
from app.config import get_settings
from app.core.logging import configure_logging
from app.core.metrics import MetricsMiddleware
from app.db.selfcheck import verify_runtime_database
from app.harness.chat_assembly import build_chat_loop
from app.harness.config_aware import ConfigAwareChatOrchestrator
from app.harness.contracts import AgentEvent
from app.harness.llm import LlmPort, build_llm_port
from app.harness.trace import TraceSink
from app.harness.trace_db import DbTraceSink
from app.tenant.middleware import RequestContextMiddleware


class ChatTurnRunner(Protocol):
    """对话回合运行器协议（FastPathLoop/ChatOrchestrator 结构化满足）。"""

    def run(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        message: str,
        conversation_id: UUID | None = None,
        permissions: frozenset[str],
        school_names: frozenset[str] = frozenset(),
    ) -> AsyncIterator[AgentEvent]: ...

logger = logging.getLogger(__name__)

# 10MB 资质文件 + multipart 边界/表单字段余量（仅注册路由）
MAX_REGISTER_BODY_BYTES = 11 * 1024 * 1024
# 导入文件 ≤10MB（解析器 MAX_FILE_SIZE 同口径）+ multipart 表单余量（M2-ORG02）
MAX_IMPORT_BODY_BYTES = 11 * 1024 * 1024
# 知识库整批 ≤300MB 文件 + 8MB multipart/元数据余量（M3 KB-01；流式计数，不占内存）
MAX_KB_UPLOAD_BODY_BYTES = 308 * 1024 * 1024


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """启动时对预发/生产执行数据库安全自检（TD-073）；shutdown 关闭 LLM 端口。"""

    if get_settings().app_env in {"staging", "production"}:
        await verify_runtime_database()
    if get_settings().metrics_enabled:
        # 端点本身没有鉴权（Prometheus 抓取不带业务令牌），安全性完全依赖网络策略。
        logger.warning(
            "METRICS_ENABLED=true：确认 /metrics 只对抓取端可达，禁止经 Nginx 对外暴露"
            "（deploy/observability/README.md）"
        )
    try:
        yield
    finally:
        # LLM 端口持有 SDK/httpx 客户端；FakeLlm 无 aclose，跳过（审查 m7）。
        llm_port = getattr(app.state, "llm_port", None)
        aclose = getattr(llm_port, "aclose", None)
        if aclose is not None:
            await aclose()
        chat_loop = getattr(app.state, "chat_loop", None)
        close_loop = getattr(chat_loop, "aclose", None)
        if close_loop is not None:
            await close_loop()


def create_app(
    *,
    trace_sink: TraceSink | None = None,
    llm_port: LlmPort | None = None,
    chat_loop: ChatTurnRunner | None = None,
) -> FastAPI:
    """构造 FastAPI 应用。

    参数:
        trace_sink: 可选 trace sink（测试注入内存实现以断言 trace 落点）。
        llm_port: 可选 LLM 端口（测试注入 FakeLlm）；缺省按 Settings 构建，
            未配置 LLM 时为 None（对话链路调用期 fail-closed，M4-AI01a）。
        chat_loop: 可选对话编排器（测试注入）；缺省按 Settings + trace_sink +
            llm_port 装配（M4-AI01b）。

    返回值:
        FastAPI 实例。

    异常:
        pydantic.ValidationError: 配置缺失/非法（含生产必需项校验）。
    """

    settings = get_settings()
    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        docs_url="/docs" if settings.docs_enabled else None,
        redoc_url="/redoc" if settings.docs_enabled else None,
        lifespan=_lifespan,
    )
    # 生产缺省 = DB 落库（TD-330 收口：chat_traces/spans/llm_usage 每回合必写）；
    # InMemory 仅测试显式注入（create_app(trace_sink=...)）
    application.state.trace_sink = trace_sink if trace_sink is not None else DbTraceSink()
    application.state.llm_port = llm_port if llm_port is not None else build_llm_port(settings)
    if chat_loop is not None:
        application.state.chat_loop = chat_loop
    elif llm_port is not None:
        # 显式注入 LLM 端口（测试/调用方）优先，保持既有静态装配路径。
        application.state.chat_loop = build_chat_loop(
            settings,
            trace_sink=application.state.trace_sink,
            llm_port=application.state.llm_port,
        )
    else:
        # 默认装配：每回合按平台模型配置指纹解析并缓存编排器（M6-SAAS-01A）。
        application.state.chat_loop = ConfigAwareChatOrchestrator(
            base_settings=settings,
            trace_sink=application.state.trace_sink,
            base_llm_port=application.state.llm_port,
        )

    @application.exception_handler(RequestValidationError)
    async def _sanitized_validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        """422 只回字段位置/原因/类型，不回显 `input`（避免密码/令牌进响应/日志）。"""

        details = [
            {
                "loc": list(error.get("loc", ())),
                "msg": str(error.get("msg", "")),
                "type": str(error.get("type", "")),
            }
            for error in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": details})

    # 请求级：生成/校验 request_id，并在请求结束时清空身份上下文（防协程复用泄漏）
    # 后添加的中间件在最外层：RequestContext 必须包住 BodySize，413 才带 X-Request-ID。
    # 体积限制只作用于登记路径，避免给后续 KB 大上传引入全局上限（M27）
    application.add_middleware(
        BodySizeLimitMiddleware,
        limits={
            f"{settings.api_prefix}/platform/tenants/register": BodyLimit(
                MAX_REGISTER_BODY_BYTES, "请求体过大（资质凭证不超过 10MB）"
            ),
            # M2-ORG02：导入文件体积限制（10MB 文件 + 表单余量）
            f"{settings.api_prefix}/school/imports": BodyLimit(
                MAX_IMPORT_BODY_BYTES, "请求体过大（导入文件不超过 10MB）"
            ),
            # M3 KB-01：整批 300MB；流式计数避免 300MB 进内存
            f"{settings.api_prefix}/school/kb/documents": BodyLimit(
                MAX_KB_UPLOAD_BODY_BYTES,
                "请求体过大（单批文件合计不超过 300MB）",
                buffer=False,
            ),
        },
    )
    application.add_middleware(RequestContextMiddleware)
    if settings.metrics_enabled:
        # 后添加的中间件在最外层：包住 RequestContext，413/500 与未匹配路由也能计数。
        application.add_middleware(MetricsMiddleware)

    # 健康检查固定在根路径，供 Compose/Nginx/探针使用；业务路由挂 api_prefix。
    # /metrics 始终注册，未开启 METRICS_ENABLED 时由处理器返回 404（默认不暴露）。
    application.include_router(health_router)
    application.include_router(metrics_router)
    application.include_router(auth_router, prefix=settings.api_prefix)
    application.include_router(campus_account_terminations_router, prefix=settings.api_prefix)
    application.include_router(campus_chat_router, prefix=settings.api_prefix)
    application.include_router(campus_feedback_router, prefix=settings.api_prefix)
    application.include_router(campus_leaves_router, prefix=settings.api_prefix)
    application.include_router(campus_messages_router, prefix=settings.api_prefix)
    application.include_router(platform_account_terminations_router, prefix=settings.api_prefix)
    application.include_router(platform_audit_router, prefix=settings.api_prefix)
    application.include_router(platform_configs_router, prefix=settings.api_prefix)
    application.include_router(platform_messages_router, prefix=settings.api_prefix)
    application.include_router(platform_tenants_router, prefix=settings.api_prefix)
    application.include_router(school_personnel_router, prefix=settings.api_prefix)
    application.include_router(school_org_router, prefix=settings.api_prefix)
    application.include_router(school_feedback_router, prefix=settings.api_prefix)
    application.include_router(school_messages_router, prefix=settings.api_prefix)
    application.include_router(school_imports_router, prefix=settings.api_prefix)
    application.include_router(school_kb_router, prefix=settings.api_prefix)
    application.include_router(school_approvals_router, prefix=settings.api_prefix)
    application.include_router(approval_types_router, prefix=settings.api_prefix)
    application.include_router(school_account_terminations_router, prefix=settings.api_prefix)
    application.include_router(school_rbac_router, prefix=settings.api_prefix)
    application.include_router(platform_rbac_router, prefix=settings.api_prefix)
    return application


settings = get_settings()
configure_logging(settings.log_level)

app = create_app()
