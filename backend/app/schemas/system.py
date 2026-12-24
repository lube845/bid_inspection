from pydantic import BaseModel, Field


class RuleVersionCreate(BaseModel):
    """新建检测规则版本。"""

    dimension: str = Field(pattern="^(text|personnel|price|ocr|semantic|llm|oa|limits)$")
    params: dict = Field(default_factory=dict)
    change_reason: str = Field(min_length=1, max_length=500)
    # 立即生效需要同时给出 activate 与 confirmed（生效确认）
    activate: bool = False
    confirmed: bool = False


class OCRConnectionTest(BaseModel):
    """OCR 凭据连通性测试。

    凭据为空时使用当前生效的「OCR 识别」规则里的配置。
    """

    api_key: str = Field(default="", max_length=200)
    secret_key: str = Field(default="", max_length=200)
    # 重新获取 access_token（忽略本地缓存）
    refresh: bool = False


class SemanticConnectionTest(BaseModel):
    """语义 Embedding 连通性测试。

    字段为空时使用当前生效的「语义查重」规则 / 环境变量配置。
    """

    endpoint: str = Field(default="", max_length=1000)
    model: str = Field(default="", max_length=200)
    api_key: str = Field(default="", max_length=500)
    timeout_seconds: int | None = Field(default=None, ge=1, le=600)


class LLMConnectionTest(BaseModel):
    """大模型（OpenAI 兼容）连通性测试。

    字段为空或为脱敏占位符时使用当前生效的「大模型（LLM）」规则配置。
    """

    endpoint: str = Field(default="", max_length=1000)
    model: str = Field(default="", max_length=200)
    api_key: str = Field(default="", max_length=500)
    reasoning_effort: str | None = None
    timeout_seconds: int | None = Field(default=None, ge=5, le=300)
    temperature: float | None = Field(default=None, ge=0, le=1)


class OaConnectionTest(BaseModel):
    """行内 OA 连通性测试。字段为空时使用当前生效的「行内 OA 登录」配置。"""

    oa_base_url: str = Field(default="", max_length=1000)


class RuleVersionActivate(BaseModel):
    """生效确认。"""

    confirmed: bool = False


class UserCreate(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    # 工号与邮箱至少填一个，具体在服务层校验（两者都为空时报错）
    employee_no: str | None = Field(default=None, max_length=64)
    email: str | None = Field(default=None, max_length=254)
    password: str = Field(min_length=4, max_length=64)
    display_name: str = Field(default="", max_length=128)
    role: str = Field(default="user", pattern="^(admin|user)$")


class UserUpdate(BaseModel):
    username: str | None = Field(default=None, min_length=2, max_length=64)
    employee_no: str | None = Field(default=None, max_length=64)
    email: str | None = Field(default=None, max_length=254)
    display_name: str | None = Field(default=None, max_length=128)
    role: str | None = Field(default=None, pattern="^(admin|user)$")
    is_active: bool | None = None


class PasswordReset(BaseModel):
    password: str = Field(min_length=4, max_length=64)


class StaleTaskRecoveryRequest(BaseModel):
    """管理员手动回收僵尸任务。

    两项都为空时使用部署配置：``STALE_RUNNING_TASK_SECONDS`` 与
    ``AUTO_REQUEUE_STALE_TASKS``。
    """

    stale_after_seconds: int | None = Field(default=None, ge=0)
    requeue: bool | None = None


class StorageCleanupRequest(BaseModel):
    """孤儿文件清理。默认 dry-run，必须显式传 dry_run=false 才会删除。"""

    dry_run: bool = True
    min_age_seconds: int = Field(default=3600, ge=0)


class DatabaseConfigFields(BaseModel):
    """页面配置数据库连接的表单字段。

    ``port`` 允许字符串，交由 ``build_database_url`` 统一做严格校验并返回
    明确的 400 错误；``password == "********"`` 时回退已保存密码。
    """

    db_type: str = "postgresql"
    host: str = ""
    port: int | str = 5432
    database: str = ""
    username: str = ""
    password: str = ""


class DatabaseConnectionTest(DatabaseConfigFields):
    """测试数据库连接（不改动当前配置）。"""


class DatabaseConfigUpdate(DatabaseConfigFields):
    """保存数据库配置；默认保存后自动重启服务生效。"""

    auto_restart: bool = True


class DatabaseResetRequest(BaseModel):
    """恢复默认 .env 数据库配置；默认自动重启服务。"""

    auto_restart: bool = True
