import os
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.deps import error_response, parse_date_bound, require_admin
from app.core import db_config
from app.core.config import settings
from app.db.session import get_db
from app.models import User
from app.models.enums import UserRole
from app.schemas.system import (
    DatabaseConfigUpdate,
    DatabaseConnectionTest,
    DatabaseResetRequest,
    LLMConnectionTest,
    OaConnectionTest,
    OCRConnectionTest,
    PasswordReset,
    RuleVersionActivate,
    RuleVersionCreate,
    SemanticConnectionTest,
    StaleTaskRecoveryRequest,
    StorageCleanupRequest,
    UserCreate,
    UserUpdate,
)
from app.services import (
    audit,
    llm,
    oa_auth,
    ocr,
    rule_service,
    semantic,
    storage_maintenance,
    system_service,
    task_recovery,
)
from app.storage import get_storage

router = APIRouter(prefix="/system", tags=["system"])

# 可选的 OCR 调用方式：百度智能云，或部署方提供的独立 OCR 容器（HTTP 协议）
OCR_PROVIDERS = [
    {"value": "baidu", "label": "百度智能云 OCR", "doc": "https://cloud.baidu.com/doc/OCR/s/vk3h7y58v"},
    {"value": "http", "label": "外部 OCR 容器（HTTP）", "doc": ""},
]


# --------------------------------------------------------------------------- 检测规则


@router.get("/rules")
def list_rules(
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """当前生效规则 + 版本历史（仅系统管理员可见）。

    规则与 OCR/Semantic 凭据均属于系统配置，非管理员不应读取。
    """
    include_secrets = user.role == UserRole.ADMIN.value
    versions = rule_service.list_versions(db)
    active = {
        dimension: rule_service.version_payload(record, include_secrets=include_secrets)
        for dimension, record in (
            (dimension, rule_service.active_version(db, dimension))
            for dimension in rule_service.DIMENSION_PARAMS
        )
        if record is not None
    }
    return {
        "dimensions": [
            {
                "dimension": dimension,
                "label": rule_service.DIMENSION_LABELS.get(dimension, dimension),
                "active": active.get(dimension),
                "default_params": (
                    rule_service.default_params(dimension)
                    if include_secrets
                    else rule_service.mask_params(rule_service.default_params(dimension))
                ),
            }
            for dimension in rule_service.DIMENSION_PARAMS
        ],
        "versions": [
            rule_service.version_payload(record, include_secrets=include_secrets)
            for record in versions
        ],
        "ocr_providers": OCR_PROVIDERS,
        "can_edit": include_secrets,
    }


@router.post("/ocr/test")
def test_ocr_connection(
    payload: OCRConnectionTest,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """测试 OCR 凭据是否可用（只验证能否换取 access_token）。"""
    config = rule_service.active_ocr_config(db)
    if str(config.get("ocr_provider") or "").strip().lower() == "http":
        endpoint = str(config.get("ocr_endpoint") or "").strip()
        if not endpoint:
            raise HTTPException(400, "外部 OCR 未配置 OCR_ENDPOINT")
        return {
            "ok": True,
            "message": f"外部 OCR 端点已配置：{_safe_endpoint(endpoint)}",
            "token_preview": "",
        }
    api_key = _resolve_secret(payload.api_key, config.get("baidu_api_key"))
    secret_key = _resolve_secret(payload.secret_key, config.get("baidu_secret_key"))
    try:
        token = ocr.fetch_access_token(
            api_key, secret_key, timeout=20, force=payload.refresh
        )
    except ocr.OCRError as exc:
        raise HTTPException(400, f"OCR 凭据校验失败：{exc}") from exc
    audit.log_audit(
        db,
        "rule.update",
        "detection_rule_version",
        "ocr",
        user,
        {"action": "ocr_connection_test"},
        entity_name="百度 OCR 凭据测试",
    )
    db.commit()
    return {
        "ok": True,
        "message": "百度 OCR 凭据校验通过，已成功获取 access_token。",
        "token_preview": f"{token[:6]}…{token[-4:]}" if len(token) > 12 else "已获取",
    }


@router.post("/semantic/test")
def test_semantic_connection(
    payload: SemanticConnectionTest | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """测试外部 OpenAI 兼容 Embedding 服务连通性（管理员）。

    用请求体覆盖当前生效配置；发一条短文本，验证协议、鉴权与向量返回。
    失败只影响本次检测，不改动规则版本。
    """
    options = payload or SemanticConnectionTest()
    config = rule_service.active_semantic_config(db)
    endpoint = options.endpoint.strip() or str(config.get("semantic_endpoint") or "").strip()
    model = options.model.strip() or str(config.get("semantic_model") or "").strip()
    api_key = _resolve_secret(options.api_key, config.get("semantic_api_key"))
    timeout = int(
        options.timeout_seconds
        or config.get("semantic_timeout_seconds")
        or settings.semantic_timeout_seconds
    )

    def _audit(result: str, detail: str) -> None:
        audit.log_audit(
            db,
            "rule.update",
            "detection_rule_version",
            "semantic",
            user,
            {
                "action": "semantic_connection_test",
                "endpoint": _safe_endpoint(endpoint),
                "model": model,
                "detail": detail,
            },
            result=result,
            entity_name="语义查重连通性测试",
        )
        db.commit()

    if not endpoint:
        _audit("failed", "未配置 SEMANTIC_ENDPOINT")
        raise HTTPException(400, "语义查重未配置 SEMANTIC_ENDPOINT")
    try:
        provider = semantic.HttpEmbeddingProvider(
            endpoint,
            model=model,
            api_key=api_key,
            timeout=timeout,
        )
        vectors = provider.embed(["标书语义连通性测试"])
        if not vectors or not vectors[0]:
            raise semantic.EmbeddingError("Embedding 接口未返回向量")
    except Exception as exc:  # noqa: BLE001 - 连通性检测需要把原因原样返回给管理员
        reason = str(exc).strip() or exc.__class__.__name__
        _audit("failed", reason)
        raise HTTPException(400, f"语义 Embedding 接口连通性检测失败：{reason}") from exc

    dimensions = len(vectors[0])
    message = f"Embedding 接口连通正常（向量维度 {dimensions}）"
    _audit("success", message)
    return {
        "ok": True,
        "model": model,
        "dimensions": dimensions,
        "message": message,
    }


@router.post("/llm/test")
def test_llm_connection(
    payload: LLMConnectionTest | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """测试 OpenAI 兼容大模型接口连通性（管理员）。

    支持请求体覆盖或 ``********`` 回退已保存密钥；发一条极简消息验证协议与鉴权。
    失败只影响本次检测，不改动规则版本；审计日志与返回内容均不含密钥。
    """
    options = payload or LLMConnectionTest()
    config = rule_service.active_llm_config(db)
    endpoint = options.endpoint.strip() or str(config.get("llm_endpoint") or "").strip()
    model = options.model.strip() or str(config.get("llm_model") or "").strip()
    api_key = _resolve_secret(options.api_key, config.get("llm_api_key"))
    reasoning_effort = (
        options.reasoning_effort.strip().lower()
        if options.reasoning_effort is not None
        else str(config.get("llm_reasoning_effort") or "").strip().lower()
    )
    timeout = int(
        options.timeout_seconds
        or config.get("llm_timeout_seconds")
        or settings.llm_timeout_seconds
    )
    temperature = (
        options.temperature
        if options.temperature is not None
        else float(
            config.get("llm_temperature")
            if config.get("llm_temperature") not in (None, "")
            else settings.llm_temperature
        )
    )

    def _redact(text: str) -> str:
        if api_key:
            return str(text).replace(api_key, "***")
        return str(text)

    def _audit(result: str, detail: str) -> None:
        audit.log_audit(
            db,
            "rule.update",
            "detection_rule_version",
            "llm",
            user,
            {
                "action": "llm_connection_test",
                "endpoint": _safe_endpoint(endpoint),
                "model": model,
                "detail": detail,
            },
            result=result,
            entity_name="大模型连通性测试",
        )
        db.commit()

    if not endpoint:
        _audit("failed", "未配置 LLM_ENDPOINT")
        raise HTTPException(400, "大模型未配置 LLM_ENDPOINT")
    if not model:
        _audit("failed", "未配置 LLM_MODEL")
        raise HTTPException(400, "大模型未配置 LLM_MODEL")
    started = time.monotonic()
    try:
        provider = llm.HttpLLMProvider(
            endpoint,
            model=model,
            api_key=api_key,
            timeout=timeout,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
        )
        reply = provider.chat(
            [{"role": "user", "content": "请只回复 OK"}],
            # 推理模型（尤其 reasoning_effort=max）思考阶段会消耗大量 token，
            # 过小的 max_tokens 会导致 content 为空；开启推理强度时不传上限，
            # 与用户 curl 的最简请求保持一致。
            max_tokens=None if reasoning_effort else 64,
        )
        if not str(reply or "").strip():
            raise llm.LLMError("大模型接口未返回内容")
    except Exception as exc:  # noqa: BLE001 - 连通性检测需要把原因返回给管理员
        reason = _redact(str(exc).strip() or exc.__class__.__name__)
        _audit("failed", reason)
        raise HTTPException(400, f"大模型接口连通性检测失败：{reason}") from exc

    latency_ms = int(round((time.monotonic() - started) * 1000))
    cleaned_reply = _redact(
        llm.strip_think_blocks(str(reply or "")).strip().replace("\n", " ")
    )
    preview = cleaned_reply[:80]
    message = f"大模型接口连通正常（{model}）"
    _audit("success", message)
    return {
        "ok": True,
        "message": message,
        "model": model,
        "reply_preview": preview,
        "latency_ms": latency_ms,
    }


@router.post("/oa/test")
def test_oa_connection(
    payload: OaConnectionTest | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """测试行内 OA 地址连通性（管理员）。

    支持请求体覆盖 OA 地址，否则使用当前生效的「行内 OA 登录」配置。
    只做一次轻量 HTTP 探测（5 秒超时），不校验账号密码，不改动规则版本。
    """
    options = payload or OaConnectionTest()
    config = rule_service.active_oa_config(db)
    base_url = options.oa_base_url.strip() or str(config.get("oa_base_url") or "").strip()

    ok, message = oa_auth.probe_connection(base_url, timeout=5)
    audit.log_audit(
        db,
        "rule.update",
        "detection_rule_version",
        "oa",
        user,
        {
            "action": "oa_connection_test",
            "base_url": _safe_endpoint(base_url),
            "detail": message,
        },
        result="success" if ok else "failed",
        entity_name="行内 OA 连通性测试",
    )
    db.commit()
    return {"ok": ok, "message": message}


@router.post("/rules/versions", status_code=201)
def create_rule_version(
    payload: RuleVersionCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """新建规则版本。默认保存为待生效；立即生效需要同时给出生效确认。"""
    if payload.activate and not payload.confirmed:
        raise HTTPException(400, "检测规则变更需要生效确认")
    try:
        record = rule_service.create_version(
            db,
            payload.dimension,
            payload.params,
            payload.change_reason,
            actor=user,
            activate=payload.activate,
        )
    except rule_service.RuleError as exc:
        raise error_response(exc) from exc
    audit.log_audit(
        db,
        "rule.update",
        "detection_rule_version",
        record.id,
        user,
        {"dimension": record.dimension, "version_no": record.version_no},
        before=rule_service.mask_params(record.previous_params),
        after=rule_service.mask_params(record.params),
        entity_name=f"{record.dimension} v{record.version_no}",
    )
    db.commit()
    db.refresh(record)
    return rule_service.version_payload(record)


@router.post("/rules/versions/{version_id}/activate")
def activate_rule_version(
    version_id: str,
    payload: RuleVersionActivate,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """生效确认：把待生效版本置为生效，同维度旧版本转为历史版本。"""
    if not payload.confirmed:
        raise HTTPException(400, "检测规则变更需要生效确认")
    try:
        record = rule_service.activate(db, version_id, actor=user)
    except rule_service.RuleError as exc:
        raise error_response(exc) from exc
    audit.log_audit(
        db,
        "rule.update",
        "detection_rule_version",
        record.id,
        user,
        {"dimension": record.dimension, "version_no": record.version_no, "activated": True},
        before=rule_service.mask_params(record.previous_params),
        after=rule_service.mask_params(record.params),
        entity_name=f"{record.dimension} v{record.version_no}",
    )
    db.commit()
    db.refresh(record)
    return rule_service.version_payload(record)


# --------------------------------------------------------------------------- 数据库连接


def schedule_process_restart(delay_seconds: float = 0.8) -> None:
    """延迟重启当前 API 进程（独立函数便于测试替换）。"""
    db_config.schedule_process_restart(delay_seconds)


def _database_record_payload(record: dict, *, source: str) -> dict:
    """把覆盖配置转换成可安全回传 / 审计的结构（绝不含明文密码）。"""
    return {
        "source": source,
        "db_type": record.get("db_type", ""),
        "host": record.get("host", ""),
        "port": record.get("port"),
        "database": record.get("database", ""),
        "username": record.get("username", ""),
        "has_password": bool(record.get("password")),
        "updated_at": record.get("updated_at"),
        "can_auto_restart": True,
    }


def _current_database_payload() -> dict:
    override = db_config.load_db_override()
    if override is not None:
        return _database_record_payload(override, source="override")
    try:
        parsed = db_config.parse_database_url(db_config.get_effective_database_url())
    except ValueError:
        parsed = {
            "db_type": "",
            "host": "",
            "port": None,
            "database": "",
            "username": "",
            "has_password": False,
        }
    return {
        "source": "env",
        **parsed,
        "updated_at": None,
        "can_auto_restart": True,
    }


def _database_target_payload(payload: DatabaseConnectionTest) -> dict:
    return {
        "db_type": payload.db_type,
        "host": payload.host,
        "port": payload.port,
        "database": payload.database,
        "username": payload.username,
        "has_password": bool(payload.password),
    }


def _process_boot_id() -> str:
    """当前 API 进程的启动标识，供前端区分重启前后的 /health 响应。"""
    from app.main import PROCESS_BOOT_ID

    return PROCESS_BOOT_ID


def _audit_database(
    db: Session,
    user: User,
    operation: str,
    *,
    before: dict | None = None,
    after: dict | None = None,
    result: str = "success",
    message: str | None = None,
) -> None:
    payload = {"action": operation}
    if message:
        payload["message"] = message
    audit.log_audit(
        db,
        "system.database_update",
        "system",
        None,
        user,
        payload,
        result=result,
        before=before,
        after=after,
        entity_name="数据库配置",
    )
    db.commit()


@router.get("/database")
def get_database_config(
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """当前生效数据库连接信息（管理员）；密码只回传是否已配置。

    只读接口，不写入变更审计日志（与 ``GET /system/rules`` 保持一致）。
    """
    return _current_database_payload()


@router.post("/database/test")
def test_database_config(
    payload: DatabaseConnectionTest,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """测试数据库连接（支持 ******** 密码回退），失败返回 400 与脱敏原因。"""
    fields = payload.model_dump()
    target = _database_target_payload(payload)
    url = ""
    try:
        url = db_config.build_url_for_payload(fields)
        result = db_config.test_database_connection(url)
    except ValueError as exc:
        reason = db_config.redact_database_error(str(exc), url) if url else str(exc)
        _audit_database(
            db,
            user,
            "database_test",
            after=target,
            result="failed",
            message=reason,
        )
        raise HTTPException(400, reason) from exc
    _audit_database(
        db,
        user,
        "database_test",
        after=target,
        message=result["message"],
    )
    return result


@router.put("/database")
def update_database_config(
    payload: DatabaseConfigUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """保存数据库覆盖配置；连通性通过后才落盘，并按需触发自动重启。"""
    fields = {
        "db_type": payload.db_type,
        "host": payload.host,
        "port": payload.port,
        "database": payload.database,
        "username": payload.username,
        "password": payload.password,
    }
    before = _current_database_payload()
    url = ""
    try:
        url = db_config.build_url_for_payload(fields)
        db_config.test_database_connection(url)
        saved = db_config.save_db_override(fields)
    except ValueError as exc:
        reason = db_config.redact_database_error(str(exc), url) if url else str(exc)
        _audit_database(
            db,
            user,
            "database_update",
            before=before,
            after=_database_target_payload(payload),
            result="failed",
            message=reason,
        )
        raise HTTPException(400, reason) from exc

    after = _database_record_payload(saved, source="override")
    _audit_database(
        db,
        user,
        "database_update",
        before=before,
        after=after,
        message="数据库配置已保存",
    )
    restarting = bool(payload.auto_restart)
    if restarting:
        schedule_process_restart(0.8)
    message = (
        "数据库配置已保存，正在自动重启服务生效…"
        if restarting
        else "数据库配置已保存，请手动重启服务生效。"
    )
    return {
        "ok": True,
        "restarting": restarting,
        "message": message,
        "config": after,
        "boot_id": _process_boot_id(),
    }


@router.delete("/database")
def reset_database_config(
    payload: DatabaseResetRequest | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """删除页面覆盖配置，恢复使用 .env 默认数据库并按需自动重启。"""
    options = payload or DatabaseResetRequest()
    before = _current_database_payload()
    db_config.clear_db_override()
    after = _current_database_payload()
    _audit_database(
        db,
        user,
        "database_reset",
        before=before,
        after=after,
        message="已恢复默认数据库配置",
    )
    restarting = bool(options.auto_restart)
    if restarting:
        schedule_process_restart(0.8)
    message = (
        "已恢复默认数据库配置，正在自动重启服务…"
        if restarting
        else "已恢复默认数据库配置，请手动重启服务生效。"
    )
    return {
        "ok": True,
        "restarting": restarting,
        "message": message,
        "boot_id": _process_boot_id(),
    }


# --------------------------------------------------------------------------- 操作日志


@router.get("/logs")
def list_logs(
    action: str | None = None,
    actor_id: str | None = None,
    entity_type: str | None = None,
    result: str | None = None,
    source: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    return system_service.list_logs(
        db,
        action=action,
        actor_id=actor_id,
        entity_type=entity_type,
        result=result,
        source=source,
        date_from=parse_date_bound(date_from, end=False),
        date_to=parse_date_bound(date_to, end=True),
        page=page,
        page_size=page_size,
    )


@router.get("/log-options")
def log_options(
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    return {
        "actions": [
            {"value": value, "label": label}
            for value, label in system_service.ACTION_LABELS.items()
            if value not in system_service.LEGACY_ACTION_LABELS
        ],
        "results": [
            {"value": value, "label": label} for value, label in system_service.RESULT_LABELS.items()
        ],
        "sources": [
            {"value": value, "label": label} for value, label in system_service.SOURCE_LABELS.items()
        ],
        "actors": system_service.list_log_actors(db),
    }


# --------------------------------------------------------------------------- 运维兜底


@router.post("/recover-stale-tasks")
def recover_stale_tasks(
    payload: StaleTaskRecoveryRequest | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """手动回收长时间停留在 running / parsing 的僵尸任务。

    默认按部署配置决定「标记失败」还是「重新入队」，也可在请求体里覆盖。
    """
    options = payload or StaleTaskRecoveryRequest()
    summary = task_recovery.recover_stale_running_tasks(
        db,
        options.stale_after_seconds,
        requeue=options.requeue,
    )
    audit.log_audit(
        db,
        "system.recover_stale_tasks",
        "system",
        None,
        user,
        summary,
        entity_name="僵尸任务回收",
    )
    db.commit()
    return summary


@router.get("/metrics")
def runtime_metrics(
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """项目 / 企业 / 文件 / 分析任务与存储的运行指标（仅管理员）。"""
    return system_service.runtime_metrics(db)


def _resolve_secret(value: str | None, saved: str | None) -> str:
    """请求中的凭据为空或脱敏占位符时，回退使用数据库中已保存的值。"""
    candidate = (value or "").strip()
    if not candidate or candidate == rule_service.SECRET_MASK:
        return str(saved or "").strip()
    return candidate


def _safe_endpoint(url: str) -> str:
    """脱敏 endpoint：即便误配成 ``https://user:pass@host`` 也不回传凭据。"""
    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if parts.username is None and parts.password is None:
        return raw
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit(parts._replace(netloc=host))


def _s3_summary() -> dict:
    """运维面板用的 S3 配置概要（只含非敏感字段）。"""
    return {
        "bucket": settings.s3_bucket,
        "endpoint": _safe_endpoint(settings.s3_endpoint_url),
        "region": settings.s3_region,
        "prefix": settings.s3_prefix,
        "force_path_style": settings.s3_force_path_style,
        "configured": bool(settings.s3_bucket),
        "credentials_configured": bool(
            settings.s3_access_key_id and settings.s3_secret_access_key
        ),
    }


@router.get("/storage")
def storage_overview(
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """查看存储占用、数据库引用与孤儿文件统计，并带出当前存储后端概要。"""
    stats = storage_maintenance.storage_stats(db)
    stats["backend"] = settings.storage_backend
    stats["s3"] = _s3_summary()
    return stats


@router.post("/storage/test")
def test_storage_connection(
    user: User = Depends(require_admin),
) -> dict:
    """检测当前存储后端是否可读写 / 可连通（管理员）。

    - local：在存储根目录写入并删除临时探针文件；
    - s3：通过 ``head_bucket``（必要时退化为 ``list_objects_v2``）验证
      Endpoint、凭据与 Bucket 是否可用。
    """
    backend = (settings.storage_backend or "local").strip().lower()
    if backend == "local":
        root = Path(settings.storage_root).resolve()
        probe = root / f".storage-probe-{os.getpid()}-{os.urandom(4).hex()}"
        try:
            root.mkdir(parents=True, exist_ok=True)
            payload = b"bid-storage-probe"
            probe.write_bytes(payload)
            if probe.read_bytes() != payload:
                raise OSError("探针文件内容校验失败")
        except OSError as exc:
            raise HTTPException(400, f"本地存储目录不可读写：{exc}") from exc
        finally:
            probe.unlink(missing_ok=True)
        return {
            "ok": True,
            "backend": "local",
            "target": str(root),
            "message": "本地存储目录读写正常",
        }

    try:
        storage = get_storage()
        storage.check_connection()
    except Exception as exc:
        reason = str(exc).strip() or exc.__class__.__name__
        raise HTTPException(400, f"对象存储连通性检测失败：{reason}") from exc

    bucket = getattr(storage, "bucket", settings.s3_bucket)
    endpoint = getattr(storage, "endpoint_url", "") or settings.s3_endpoint_url
    return {
        "ok": True,
        "backend": "s3",
        "target": bucket,
        "endpoint": _safe_endpoint(endpoint),
        "message": f"对象存储连接正常（Bucket：{bucket}）",
    }


@router.post("/storage/cleanup")
def cleanup_storage(
    payload: StorageCleanupRequest | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    """预览 / 执行孤儿文件清理（默认 dry-run，写审计日志）。"""
    options = payload or StorageCleanupRequest()
    summary = storage_maintenance.cleanup_orphan_storage(
        db,
        dry_run=options.dry_run,
        min_age_seconds=options.min_age_seconds,
    )
    audit.log_audit(
        db,
        "system.storage_cleanup",
        "system",
        None,
        user,
        summary,
        entity_name="孤儿文件清理",
    )
    db.commit()
    return summary


# --------------------------------------------------------------------------- 用户管理


@router.get("/users")
def list_users(
    q: str | None = None,
    role: str | None = None,
    is_active: bool | None = None,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    return system_service.list_users(db, q=q, role=role, is_active=is_active)


@router.post("/users", status_code=201)
def create_user(
    payload: UserCreate,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    try:
        created = system_service.create_user(
            db,
            payload.username,
            payload.password,
            payload.display_name,
            payload.role,
            actor=user,
            employee_no=payload.employee_no,
            email=payload.email,
        )
    except system_service.SystemError as exc:
        raise error_response(exc) from exc
    audit.log_audit(
        db,
        "user.create",
        "app_user",
        created["id"],
        user,
        {"username": created["username"], "role": created["role"]},
        after={
            "username": created["username"],
            "employee_no": created["employee_no"],
            "email": created["email"],
            "role": created["role"],
        },
        entity_name=created["username"],
    )
    db.commit()
    return created


@router.patch("/users/{user_id}")
def update_user(
    user_id: str,
    payload: UserUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "用户不存在")
    before = {
        "username": target.username,
        "employee_no": target.employee_no,
        "email": target.email,
        "role": target.role,
        "is_active": target.is_active,
        "display_name": target.display_name,
    }
    # PATCH 用 model_fields_set 区分「没传」与「显式传 null」
    identity_set = {
        field: getattr(payload, field)
        for field in ("username", "employee_no", "email")
        if field in payload.model_fields_set
    }
    try:
        updated = system_service.update_user(
            db,
            target,
            display_name=payload.display_name,
            role=payload.role,
            is_active=payload.is_active,
            actor=user,
            identity_set=identity_set,
        )
    except system_service.SystemError as exc:
        raise error_response(exc) from exc
    audit.log_audit(
        db,
        "user.update",
        "app_user",
        target.id,
        user,
        {"username": target.username},
        before=before,
        after={
            "username": updated["username"],
            "employee_no": updated["employee_no"],
            "email": updated["email"],
            "role": updated["role"],
            "is_active": updated["is_active"],
            "display_name": updated["display_name"],
        },
        entity_name=target.username,
    )
    db.commit()
    return updated


@router.post("/users/{user_id}/password")
def reset_password(
    user_id: str,
    payload: PasswordReset,
    db: Session = Depends(get_db),
    user: User = Depends(require_admin),
) -> dict:
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "用户不存在")
    try:
        system_service.reset_password(db, target, payload.password)
    except system_service.SystemError as exc:
        raise error_response(exc) from exc
    audit.log_audit(
        db,
        "user.reset_password",
        "app_user",
        target.id,
        user,
        {"username": target.username},
        entity_name=target.username,
    )
    db.commit()
    return {"message": "密码已重置"}

