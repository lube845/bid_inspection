import logging
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.routes import (
    analysis,
    auth,
    companies,
    compliance,
    events,
    files,
    projects,
    quotes,
    results,
    system,
    workbench,
)
from app.core.config import Settings, settings
from app.core.logging_config import RequestIdMiddleware, configure_logging
from app.db.init_db import init_db
from app.db.session import SessionLocal
from app.services.analysis_service import AnalysisValidationError
from app.services.company_service import CompanyError
from app.services.compliance_service import ComplianceError
from app.services.file_service import FileValidationError
from app.services.results_service import ReviewError
from app.services.rule_service import RuleError
from app.services.system_service import SystemError

configure_logging(settings.log_level, settings.log_format)
logger = logging.getLogger(__name__)

# 进程级启动标识：每次进程重启都会变化，供前端确认新进程已上线。
PROCESS_BOOT_ID = uuid.uuid4().hex


def _recover_stale_tasks_on_startup() -> None:
    """容器重启后回收上一次进程遗留的 running / parsing 僵尸任务。

    使用独立会话，且失败只记日志、不阻断启动——回收是兜底能力，不能反过来
    让 API 起不来。
    """
    if not settings.recover_stale_tasks_on_startup:
        return
    from app.services import task_recovery

    db = SessionLocal()
    try:
        summary = task_recovery.recover_stale_running_tasks(db)
        if summary["stale_tasks"] or summary["stale_files"]:
            logger.warning("启动时已回收僵尸任务：%s", summary)
    except Exception:
        db.rollback()
        logger.exception("启动时回收僵尸任务失败")
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    _recover_stale_tasks_on_startup()
    yield


def create_app(config: Settings | None = None) -> FastAPI:
    """按给定配置创建 FastAPI 应用（测试可传入独立配置）。"""
    cfg = config or settings
    configure_logging(cfg.log_level, cfg.log_format)
    docs_enabled = cfg.api_docs_enabled

    application = FastAPI(
        title="投标文件智能比对与风险分析系统",
        description=(
            "V1 业务框架：项目/企业/原始文件/逻辑标书/解析/两两比对/证据溯源/人工审核/Excel 报告。\n\n"
            "算法与 OCR 均为可替换的框架实现，不依赖外部模型部署。"
        ),
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )

    application.add_middleware(RequestIdMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cfg.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @application.exception_handler(CompanyError)
    async def company_error_handler(request: Request, exc: CompanyError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @application.exception_handler(FileValidationError)
    async def file_error_handler(request: Request, exc: FileValidationError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @application.exception_handler(AnalysisValidationError)
    async def analysis_error_handler(request: Request, exc: AnalysisValidationError):
        return JSONResponse(
            status_code=400,
            content={
                "detail": str(exc),
                "errors": exc.errors,
                "warnings": exc.warnings,
            },
        )

    @application.exception_handler(RuleError)
    async def rule_error_handler(request: Request, exc: RuleError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @application.exception_handler(ReviewError)
    async def review_error_handler(request: Request, exc: ReviewError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @application.exception_handler(ComplianceError)
    async def compliance_error_handler(request: Request, exc: ComplianceError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @application.exception_handler(SystemError)
    async def system_error_handler(request: Request, exc: SystemError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @application.get("/health", tags=["system"])
    def health() -> dict:
        return {
            "status": "ok",
            "app": cfg.app_name,
            "environment": cfg.environment,
            "boot_id": PROCESS_BOOT_ID,
        }

    @application.get("/api/v1/health", tags=["system"])
    def api_health() -> dict:
        return {"status": "ok", "algorithm_version": cfg.algorithm_version}

    application.include_router(auth.router, prefix=cfg.api_prefix)
    application.include_router(projects.router, prefix=cfg.api_prefix)
    application.include_router(companies.router, prefix=cfg.api_prefix)
    application.include_router(compliance.router, prefix=cfg.api_prefix)
    application.include_router(files.router, prefix=cfg.api_prefix)
    application.include_router(quotes.router, prefix=cfg.api_prefix)
    application.include_router(analysis.router, prefix=cfg.api_prefix)
    application.include_router(results.router, prefix=cfg.api_prefix)
    application.include_router(events.router, prefix=cfg.api_prefix)
    application.include_router(workbench.router, prefix=cfg.api_prefix)
    application.include_router(system.router, prefix=cfg.api_prefix)

    return application


app = create_app()
