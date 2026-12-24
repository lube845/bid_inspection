from functools import lru_cache

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 已知的示例 / 开发默认密钥。生产环境使用这些值或长度不足 16 时拒绝启动。
INSECURE_SECRET_KEYS = {"dev-secret-change-me", "change-me-in-production"}


class Settings(BaseSettings):
    """Application settings, loaded from environment variables / .env."""

    app_name: str = "Bid Inspection"
    environment: str = "development"
    api_prefix: str = "/api/v1"
    # 日志级别与格式：text（默认，人类可读）/ json（一行一个 JSON 对象，
    # 供 ELK / Loki 采集）。日志会自动附带请求 ID（X-Request-ID）。
    log_level: str = "INFO"
    log_format: str = "text"
    secret_key: str = "change-me-in-production"
    # 访问令牌有效期。默认 8 小时：投标文件属于敏感材料，令牌泄露后的暴露
    # 窗口越短越好；配合退出登录时的令牌版本号撤销，不必依赖超长有效期。
    access_token_expire_minutes: int = 8 * 60
    # HttpOnly Cookie 认证。纯内网 HTTP 环境默认不要求 Secure；如果前端经
    # HTTPS 反向代理访问，应把 AUTH_COOKIE_SECURE 设为 true。
    auth_cookie_name: str = "bid_access_token"
    auth_cookie_secure: bool = False
    auth_cookie_samesite: str = "lax"
    # 文件预览 / SSE 使用的短期票据有效期（秒）
    scoped_ticket_expire_seconds: int = 300
    cors_origins: str = "http://localhost:8080,http://localhost:5173"

    database_url: str = "postgresql+psycopg2://bid:bid@db:5432/bid_inspection"
    redis_url: str = "redis://redis:6379/0"

    # local = 本地卷（默认，零额外依赖）；s3 = S3 兼容对象存储
    # （AWS S3 / MinIO / 腾讯云 COS / 阿里云 OSS）。选择 s3 时才需要安装 boto3。
    storage_backend: str = "local"
    storage_root: str = "/data/storage"
    # S3 兼容对象存储配置。留空时使用 boto3 的默认凭证链 / AWS 默认 endpoint。
    # MinIO、COS、OSS 通常需要显式 endpoint，并开启 path-style 寻址。
    s3_endpoint_url: str = ""
    s3_bucket: str = ""
    s3_region: str = ""
    # 主用变量名与 .env.example / compose 保持一致；同时兼容简写形式。
    s3_access_key_id: str = Field(
        default="", validation_alias=AliasChoices("S3_ACCESS_KEY_ID", "S3_ACCESS_KEY")
    )
    s3_secret_access_key: str = Field(
        default="",
        validation_alias=AliasChoices("S3_SECRET_ACCESS_KEY", "S3_SECRET_KEY"),
    )
    # 所有对象统一写入该前缀下，便于与其他系统共用 bucket。
    s3_prefix: str = ""
    # MinIO 等不支持 virtual-hosted-style 的服务需要设为 true。
    s3_force_path_style: bool = False

    # 兼容旧变量名 MAX_UPLOAD_SIZE_MB，同时支持与已上线版本一致的 MAX_UPLOAD_MB
    max_upload_size_mb: int = Field(
        default=500, validation_alias=AliasChoices("MAX_UPLOAD_SIZE_MB", "MAX_UPLOAD_MB")
    )
    # 压缩包自身、解压后总量与条目数的上限。压缩包按整包大小校验，
    # 解压后再按「单文件 / 总量 / 条目数」三层限额兜住压缩炸弹。
    max_archive_mb: int = 500
    # 累计解压总字节数上限。旧变量名 MAX_ARCHIVE_UNPACKED_MB 继续兼容，
    # 便于不加修改地升级已部署环境。
    max_archive_uncompressed_mb: int = Field(
        default=2048,
        validation_alias=AliasChoices(
            "MAX_ARCHIVE_UNCOMPRESSED_MB", "MAX_ARCHIVE_UNPACKED_MB"
        ),
    )
    # 单条目解压膨胀比上限（解压后 / 压缩后）。仅对 >=1MB 的条目强制校验，
    # 避免极小文件因压缩率波动被误杀；伪造压缩头的包仍会被实际字节计数拦住。
    max_archive_compression_ratio: int = 100
    max_archive_entries: int = 500
    # 单次请求的批次总大小；未配置（0）时自动取单文件与压缩包上限的较大值，
    # 保证最大的单个压缩包无论如何都能传上去。前端据此拆批。
    max_batch_mb: int = 0
    # 一次招标 / 一家公司的文档份数上限（压缩包按解压后的文档数计）
    max_documents_per_target: int = 30
    max_companies_per_project: int = 20
    # 只登记「解析器真正支持」的格式。旧版 DOC 与二进制 WPS 无法解析，
    # 列入允许名单只会在解析阶段失败，因此在上传时就拒绝。
    allowed_file_extensions: str = "pdf,docx,txt,md,wps,xlsx"
    archive_extensions: str = "zip,7z"
    # PDF 页眉页脚几何判定：用行纵坐标 + 字号补删文本规则判不出的页脚
    # （例如每页只有裸数字的页码）。拿不到坐标时自动不启用；置 0 关闭。
    pdf_geometry_furniture: bool = True

    # 展示与导出使用的时区。数据库统一存 UTC，页面按浏览器本地时间显示；
    # Excel 由服务端生成，必须显式换算，否则同一条记录会比页面早/晚 8 小时
    # （QA 首轮第 6 条）。默认东八区，部署到其他时区时改这里即可。
    display_timezone: str = "Asia/Shanghai"

    # Run background jobs inline (useful for local development / tests).
    sync_tasks: bool = False
    seed_demo: bool = False
    # 开发模式下允许 Worker 重启后重新执行停留在 running 的任务（生产环境保持 false）
    allow_rerun_running_tasks: bool = False

    # Celery 任务超时熔断：soft 超时抛出 SoftTimeLimitExceeded，任务据此把
    # 文件/分析任务干净地标记为 failed；hard 超时由 Worker 强制结束进程。
    # 解析与分析的体量差异很大，分别配置；hard 必须不小于 soft。
    celery_parse_soft_time_limit: int = 600
    celery_parse_time_limit: int = 660
    celery_analysis_soft_time_limit: int = 1800
    celery_analysis_time_limit: int = 1860

    # 僵尸任务回收：超过该秒数仍停留在 running / parsing 且无更新的任务，
    # 视为 Worker 崩溃或 OOM 后遗留。默认标记失败并要求重试；
    # AUTO_REQUEUE_STALE_TASKS=true 时改为重置并重新入队（仅建议开发环境）。
    stale_running_task_seconds: int = 1800
    auto_requeue_stale_tasks: bool = False
    recover_stale_tasks_on_startup: bool = True
    # 表结构管理方式：
    #   migrate    —— 用 Alembic 迁移（Postgres / 生产）
    #   create_all —— 按模型直接建表（测试与 SQLite 本地开发）
    #   auto       —— SQLite 用 create_all，其余用 migrate
    schema_management: str = "auto"
    # 开发模式下允许旧库补列（仅 ADD COLUMN）。仅作为基线 stamp 前的 reconciliation，
    # 正常启动不再自动改表。
    auto_sync_schema: bool = False

    admin_username: str = "admin"
    # 仅在首次初始化时创建账号；部署前必须通过环境变量覆盖。
    admin_password: str = "admin123"
    # 生产环境首次创建管理员时，若仍使用默认口令则拒绝启动；只有显式确认
    # 接受风险（ALLOW_DEFAULT_ADMIN_PASSWORD=true）才允许继续。
    allow_default_admin_password: bool = False

    # 是否暴露 /docs、/redoc 与 /openapi.json。未显式设置时开发/测试默认开启，
    # 生产环境默认关闭，避免把完整接口结构直接暴露在公网。
    expose_api_docs: bool | None = None

    # 登录防爆破：按 (client_ip, username) 与 client_ip 统计失败次数，
    # 达到上限后临时锁定 LOGIN_LOCKOUT_SECONDS 秒。
    login_max_attempts: int = 5
    login_lockout_seconds: int = 300
    login_rate_limit_enabled: bool = True

    # 行内泛微 OA 登录配置（与 VoxAudit 保持同名同默认值）。
    # OA_BASE_URL 留空或仍为占位符时视为未启用 OA 登录。
    oa_base_url: str = ""
    oa_secret_key: str = ""
    oa_api_identifier: str = ""
    oa_token_expire_minutes: int = 5
    oa_time_offset_seconds: int = 0

    # Analysis defaults. These are rule thresholds, not model parameters.
    text_similarity_threshold: float = 0.6
    text_min_match_chars: int = 40
    text_min_block_chars: int = 50
    # 文本分块：按规范化字符数每 150～400 字切块，切点与段落边界无关
    text_chunk_target_min: int = 150
    text_chunk_target_max: int = 400
    text_chunk_max_chars: int = 400
    text_chunk_min_chars: int = 150
    # 字符级 3-gram，不依赖中文分词
    text_shingle_size: int = 3
    # 召回：字符级 3-gram 倒排精确召回（不再使用 MinHash/LSH 近似召回）
    text_minhash_num_perm: int = 128
    text_lsh_threshold: float = 0.5
    max_blocks_per_company: int = 3000
    max_candidate_pairs: int = 800
    max_matches_per_pair: int = 100
    # 相邻证据融合：两侧间隔不超过该字符数时合并为连续片段
    merge_gap_chars: int = 60
    # 文本风险按加权相似度定级（与证据条数无关）
    text_weighted_high_threshold: float = 0.80
    text_weighted_medium_threshold: float = 0.60

    price_cv_threshold: float = 0.05
    price_close_deviation: float = 0.01
    price_sequence_tolerance: float = 0.005

    # OCR 识别（解析期设置）。系统管理里的「OCR 识别」规则版本会覆盖这些默认值。
    ocr_enabled: bool = False
    ocr_provider: str = "baidu"
    baidu_api_key: str = ""
    baidu_secret_key: str = ""
    baidu_language_type: str = "CHN_ENG"
    baidu_detect_direction: bool = True
    baidu_probability: bool = False
    ocr_timeout_seconds: int = 60
    # 单次 OCR 上传的原始文件大小上限（MB）；超过时 PDF 会被自动拆分成多个文件
    # 逐份上传。百度接口 base64 后的硬上限是 8MB，原始文件最大约 6MB。
    ocr_max_file_mb: int = 6
    # 通用外部 OCR 容器协议：本服务只发 HTTP 请求，不在本地加载 OCR 模型。
    # 对接方按 app/services/ocr.HttpOCRProvider 的请求/响应约定实现即可。
    ocr_endpoint: str = ""
    ocr_api_token: str = ""

    # 语义相似二阶段扩展接口（A1/A2）。默认关闭：不加载任何向量模型、
    # 不产生额外计算；启用后由注册表按 SEMANTIC_PROVIDER 构造实现。
    semantic_enabled: bool = False
    # none / http / openai_compatible；http 与 openai_compatible 指向同一个
    # 标准 OpenAI /v1/embeddings 兼容实现（见 app/services/semantic.py）。
    semantic_provider: str = "none"
    semantic_endpoint: str = ""
    # 外部 Embedding 服务参数：本服务只发 HTTP 请求，不加载本地模型。
    semantic_model: str = ""
    semantic_api_key: str = ""
    semantic_min_score: float = 0.85
    semantic_top_k: int = 20
    semantic_timeout_seconds: int = 30

    # 大模型（LLM）扩展接口。与 SEMANTIC_* 完全对称：默认关闭，不加载任何
    # 本地模型；启用后按 LLM_PROVIDER 通过标准 HTTP 调用 OpenAI 兼容接口。
    llm_enabled: bool = False
    # none / http / openai_compatible；http 与 openai_compatible 均使用标准
    # OpenAI Chat Completions 协议（见 app/services/llm.py）。
    llm_provider: str = "none"
    llm_endpoint: str = ""
    llm_model: str = ""
    llm_api_key: str = ""
    # 内网按 IP 访问网关时，可填写虚拟主机名覆盖 HTTP Host 请求头（如 aigc.com）；
    # 留空则按 URL 原样发送。
    llm_host_header: str = ""
    # 思考强度参数（如 low / medium / high / max）；留空不传。
    llm_reasoning_effort: str = ""
    llm_timeout_seconds: int = 60
    llm_temperature: float = 0.1

    # DOCX 没有 Word 分页标记时，按版面字数估算页码（约 A4 正文一页的容量）
    docx_estimated_chars_per_page: int = 1200

    algorithm_version: str = "shared-shingle+sequencematcher+merged-evidence-v5"

    @field_validator("max_batch_mb", mode="before")
    @classmethod
    def _empty_batch_mb(cls, value):
        """compose 里 ``MAX_BATCH_MB: ${MAX_BATCH_MB:-}`` 会传入空字符串，
        语义是「未设置、自动取较大值」，不能当作非法数字。"""
        if value is None or (isinstance(value, str) and not value.strip()):
            return 0
        return value

    @field_validator(
        "max_archive_uncompressed_mb", "max_archive_compression_ratio"
    )
    @classmethod
    def _positive_archive_limits(cls, value):
        """解压总量与膨胀比必须是正整数；配置错误在启动时暴露。"""
        if int(value) < 1:
            raise ValueError("压缩包解压上限必须为正整数")
        return int(value)

    @field_validator("auth_cookie_samesite", mode="before")
    @classmethod
    def _validate_auth_cookie_samesite(cls, value):
        """只接受浏览器支持的 SameSite 取值（大小写与空白容错）。"""
        normalized = str(value or "lax").strip().lower()
        if normalized not in {"lax", "strict", "none"}:
            raise ValueError("AUTH_COOKIE_SAMESITE 只能是 lax、strict 或 none")
        return normalized

    @field_validator("expose_api_docs", mode="before")
    @classmethod
    def _empty_expose_api_docs(cls, value):
        """``EXPOSE_API_DOCS=`` 视为未设置，而不是非法布尔值。"""
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return value

    @field_validator("log_format", mode="before")
    @classmethod
    def _validate_log_format(cls, value):
        """只接受 text / json；大小写与空白容错，配置错误在启动时暴露。"""
        normalized = str(value or "text").strip().lower()
        if normalized not in {"text", "json"}:
            raise ValueError("LOG_FORMAT 只能是 text 或 json")
        return normalized

    @field_validator("storage_backend", mode="before")
    @classmethod
    def _validate_storage_backend(cls, value):
        normalized = str(value or "local").strip().lower()
        if normalized not in {"local", "s3"}:
            raise ValueError("STORAGE_BACKEND 只能是 local 或 s3")
        return normalized

    @field_validator("log_level", mode="before")
    @classmethod
    def _validate_log_level(cls, value):
        normalized = str(value or "INFO").strip().upper()
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
        if normalized not in allowed:
            raise ValueError(f"LOG_LEVEL 必须是 {', '.join(sorted(allowed))} 之一")
        return normalized

    @model_validator(mode="after")
    def _validate_celery_time_limits(self) -> "Settings":
        """hard limit 必须不小于 soft limit，避免配置错误导致任务一开始就被强杀。"""
        for soft, hard, label in (
            (
                self.celery_parse_soft_time_limit,
                self.celery_parse_time_limit,
                "CELERY_PARSE",
            ),
            (
                self.celery_analysis_soft_time_limit,
                self.celery_analysis_time_limit,
                "CELERY_ANALYSIS",
            ),
        ):
            if soft <= 0 or hard <= 0:
                raise ValueError(f"{label}_SOFT_TIME_LIMIT / TIME_LIMIT 必须为正整数")
            if hard < soft:
                raise ValueError(
                    f"{label}_TIME_LIMIT（{hard}s）不能小于 "
                    f"{label}_SOFT_TIME_LIMIT（{soft}s）"
                )
        return self

    @model_validator(mode="after")
    def _reject_insecure_production_defaults(self) -> "Settings":
        """生产环境使用弱 SECRET_KEY 时直接拒绝启动（fail-fast）。"""
        if self.is_production:
            secret = (self.secret_key or "").strip()
            if secret in INSECURE_SECRET_KEYS or len(secret) < 16:
                raise ValueError(
                    "生产环境 SECRET_KEY 不安全：不能使用默认值或少于 16 个字符，"
                    "请通过环境变量设置足够随机的密钥后再启动。"
                )
        return self

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    @property
    def is_production(self) -> bool:
        return (self.environment or "").strip().lower() == "production"

    @property
    def oa_auth_enabled(self) -> bool:
        """OA_BASE_URL 配置为合法的 http(s) 地址时启用 OA 登录。"""
        base_url = (self.oa_base_url or "").strip()
        if not base_url or base_url == "<your_oa_base_url>":
            return False
        return base_url.lower().startswith(("http://", "https://"))

    @property
    def api_docs_enabled(self) -> bool:
        if self.expose_api_docs is not None:
            return self.expose_api_docs
        return not self.is_production

    @property
    def cors_origin_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def allowed_extensions(self) -> set[str]:
        return {ext.strip().lower().lstrip(".") for ext in self.allowed_file_extensions.split(",")}

    @property
    def archive_extension_set(self) -> set[str]:
        return {ext.strip().lower().lstrip(".") for ext in self.archive_extensions.split(",")}

    @property
    def max_archive_unpacked_mb(self) -> int:
        """旧字段名兼容：语义等同累计解压上限。"""
        return self.max_archive_uncompressed_mb

    @property
    def effective_max_batch_mb(self) -> int:
        return self.max_batch_mb or max(self.max_upload_size_mb, self.max_archive_mb)


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
