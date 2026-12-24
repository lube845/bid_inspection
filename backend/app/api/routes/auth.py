import re

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, get_optional_current_user
from app.core.config import settings
from app.core.security import create_access_token, verify_password
from app.db.session import get_db
from app.models import User
from app.models.enums import UserRole
from app.schemas.common import LoginRequest, PasswordChange, TokenResponse
from app.services import audit, oa_auth, rate_limit, rule_service

router = APIRouter(prefix="/auth", tags=["auth"])

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _safe_email_or_none(
    db: Session, raw_email: str | None, *, exclude_user_id: str | None = None
) -> str | None:
    """清洗 OA 返回的邮箱：空串 / 格式非法 / 与其他账号冲突时返回 None。"""
    email = (raw_email or "").strip().lower()
    if not email or not _EMAIL_RE.match(email):
        return None
    query = select(User.id).where(
        (func.lower(User.email) == email) | (User.employee_no == email)
    )
    if exclude_user_id:
        query = query.where(User.id != exclude_user_id)
    if db.scalar(query):
        return None
    return email


def _sync_oa_profile(db: Session, user: User, oa_info: dict[str, str]) -> None:
    """OA 登录成功后同步最新资料，绝不因邮箱冲突阻断登录。"""
    lastname = (oa_info.get("lastname") or "").strip()
    if lastname:
        user.username = lastname
        user.display_name = lastname
    user.department = (oa_info.get("departmentname") or "").strip()
    email = _safe_email_or_none(
        db, oa_info.get("email"), exclude_user_id=user.id
    )
    if email:
        user.email = email


def _authenticate(db: Session, account: str, password: str) -> User:
    """用工号或邮箱登录。

    用户名允许重复（同名同事），因此**不作为登录凭证**；工号与邮箱各自唯一，
    邮箱不区分大小写。本地账号走 bcrypt 校验；OA 账号交由行内 OA 校验，
    首次登录时按 OA 工号自动建号（JIT）。
    """
    account = (account or "").strip()
    if not account:
        raise HTTPException(status_code=401, detail="账号或密码错误")
    oa_config = rule_service.active_oa_config(db)
    oa_enabled = rule_service.is_oa_auth_enabled(oa_config)
    oa_base_url = oa_config.get("oa_base_url") or ""
    user = db.scalars(select(User).where(User.employee_no == account)).first()
    if user is None:
        user = db.scalars(
            select(User).where(func.lower(User.email) == account.lower())
        ).first()

    if user is not None:
        if user.auth_source == "oa":
            if not oa_enabled:
                raise HTTPException(status_code=401, detail="当前环境未启用 OA 登录")
            ok, oa_info, message = oa_auth.oa_login_with_password(
                user.employee_no or account, password, base_url=oa_base_url
            )
            if not ok or oa_info is None:
                raise HTTPException(
                    status_code=401, detail=message or "账号或密码错误"
                )
            if not user.is_active:
                raise HTTPException(status_code=401, detail="账号已停用，请联系管理员")
            _sync_oa_profile(db, user, oa_info)
            return user

        # 本地账号：先校验密码，再暴露「已停用」状态，避免通过错误密码探测账号
        if not verify_password(password, user.password_hash):
            raise HTTPException(status_code=401, detail="账号或密码错误")
        if not user.is_active:
            raise HTTPException(status_code=401, detail="账号已停用，请联系管理员")
        return user

    if not oa_enabled:
        raise HTTPException(status_code=401, detail="账号或密码错误")
    ok, oa_info, message = oa_auth.oa_login_with_password(
        account, password, base_url=oa_base_url
    )
    if not ok or oa_info is None:
        raise HTTPException(status_code=401, detail=message or "账号或密码错误")

    workcode = (oa_info.get("workcode") or account).strip()
    existing = None
    if workcode:
        existing = db.scalars(
            select(User).where(User.employee_no == workcode)
        ).first()
    if existing is not None:
        if existing.auth_source == "local":
            raise HTTPException(
                status_code=401, detail="该工号已绑定本地账号，请使用本地密码登录"
            )
        if not existing.is_active:
            raise HTTPException(status_code=401, detail="账号已停用，请联系管理员")
        _sync_oa_profile(db, existing, oa_info)
        return existing

    lastname = (oa_info.get("lastname") or "").strip() or workcode
    new_user = User(
        employee_no=workcode,
        username=lastname,
        display_name=lastname,
        department=(oa_info.get("departmentname") or "").strip(),
        email=_safe_email_or_none(db, oa_info.get("email")),
        password_hash="!OA_MANAGED!",
        role=UserRole.USER.value,
        auth_source="oa",
        is_active=True,
    )
    db.add(new_user)
    db.flush()
    audit.log_audit(
        db,
        "user.oa_provision",
        "app_user",
        new_user.id,
        new_user,
        {
            "username": new_user.username,
            "employee_no": new_user.employee_no,
            "department": new_user.department,
            "auth_source": new_user.auth_source,
        },
        entity_name=new_user.username,
    )
    return new_user


def _too_many_attempts(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail=f"登录失败次数过多，请在 {retry_after} 秒后重试",
        headers={"Retry-After": str(retry_after)},
    )


def _login_with_rate_limit(
    db: Session, request: Request, username: str, password: str
) -> User:
    """登录前检查锁定状态，失败计数，成功后清零。"""
    ip = rate_limit.client_ip(request)
    limiter = rate_limit.login_limiter

    locked_for = limiter.check(ip, username)
    if locked_for:
        raise _too_many_attempts(locked_for)

    try:
        user = _authenticate(db, username, password)
    except HTTPException as exc:
        if exc.status_code == 401:
            locked_for = limiter.record_failure(ip, username)
            if locked_for:
                raise _too_many_attempts(locked_for) from exc
        raise

    limiter.reset(ip, username)
    return user


def _user_payload(user: User, *, warn_default_password: bool = False) -> dict:
    payload = {
        "id": user.id,
        "username": user.username,
        "employee_no": user.employee_no,
        "email": user.email,
        "display_name": user.display_name,
        "department": user.department,
        "auth_source": user.auth_source,
        "role": user.role,
    }
    if warn_default_password:
        payload["warn_default_password"] = True
    return payload


def _set_auth_cookie(response: Response, token: str) -> None:
    """种下 HttpOnly 登录 Cookie。

    纯内网 HTTP 部署默认 ``secure=False``；同一套代码在 HTTPS 反向代理后
    把 ``AUTH_COOKIE_SECURE`` 设为 true 即可，无需改代码。
    """
    response.set_cookie(
        key=settings.auth_cookie_name,
        value=token,
        max_age=settings.access_token_expire_minutes * 60,
        httponly=True,
        samesite=settings.auth_cookie_samesite,
        secure=settings.auth_cookie_secure,
        path="/",
    )


def _clear_auth_cookie(response: Response) -> None:
    response.delete_cookie(
        key=settings.auth_cookie_name,
        path="/",
        httponly=True,
        samesite=settings.auth_cookie_samesite,
        secure=settings.auth_cookie_secure,
    )


def _token_response(user: User, password: str | None = None) -> TokenResponse:
    # 仍在使用部署配置里的初始口令时下发告警标记，前端引导立即修改密码。
    # 只比较口令本身，不落库明文。
    using_default = bool(
        user.auth_source != "oa"
        and password is not None
        and settings.admin_password
        and user.username == settings.admin_username
        and password == settings.admin_password
    )
    return TokenResponse(
        access_token=create_access_token(
            user.id,
            {"username": user.username, "role": user.role},
            token_version=user.token_version or 0,
        ),
        user=_user_payload(user, warn_default_password=using_default),
    )


@router.get("/config")
def auth_config(db: Session = Depends(get_db)) -> dict:
    """公开登录配置：前端据此决定是否展示 OA 登录提示，不泄露任何凭据。

    OA 登录开关优先读取系统配置中当前生效的「行内 OA 登录」规则，未配置时
    回落到 .env 部署默认值，因此后台修改后无需重启即可生效。
    """
    config = rule_service.active_oa_config(db)
    return {"oa_auth_enabled": rule_service.is_oa_auth_enabled(config)}


@router.post("/login", response_model=TokenResponse)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> TokenResponse:
    user = _login_with_rate_limit(db, request, payload.username, payload.password)
    audit.log_audit(
        db,
        "auth.login",
        "app_user",
        user.id,
        user,
        {"username": user.username},
        entity_name=user.username,
    )
    db.commit()
    result = _token_response(user, payload.password)
    # JSON 令牌保持原样（兼容既有脚本与测试），同时为浏览器种下 HttpOnly Cookie。
    _set_auth_cookie(response, result.access_token)
    return result


@router.post("/token", response_model=TokenResponse, include_in_schema=False)
def login_form(
    request: Request,
    response: Response,
    form: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
) -> TokenResponse:
    user = _login_with_rate_limit(db, request, form.username, form.password)
    audit.log_audit(
        db,
        "auth.login",
        "app_user",
        user.id,
        user,
        {"username": user.username, "via": "form"},
        entity_name=user.username,
    )
    db.commit()
    result = _token_response(user, form.password)
    _set_auth_cookie(response, result.access_token)
    return result


@router.post("/refresh", response_model=TokenResponse)
def refresh(
    response: Response, user: User = Depends(get_current_user)
) -> TokenResponse:
    """用当前有效的 Bearer / Cookie 换发新令牌，并刷新 Cookie 有效期。"""
    result = _token_response(user)
    _set_auth_cookie(response, result.access_token)
    return result


@router.post("/logout")
def logout(
    response: Response,
    db: Session = Depends(get_db),
    user: User | None = Depends(get_optional_current_user),
) -> dict:
    """退出登录：清除认证 Cookie，并在已登录时吊销该账号的全部令牌与票据。

    无状态 JWT 无法逐条撤回，令牌版本号是等价的撤销机制——旧令牌里的
    ``tv`` 与数据库中的版本对不上，后续请求一律 401。未登录时也返回成功，
    保证退出操作可重复调用、Cookie 一定被清除。
    """
    if user is not None:
        user.token_version = int(user.token_version or 0) + 1
        audit.log_audit(
            db,
            "auth.logout",
            "app_user",
            user.id,
            user,
            {"username": user.username, "token_version": user.token_version},
            entity_name=user.username,
        )
        db.commit()
    _clear_auth_cookie(response)
    return {"ok": True}


@router.get("/me")
def me(user: User = Depends(get_current_user)) -> dict:
    return _user_payload(user)


@router.post("/change-password")
def change_password(
    payload: PasswordChange,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """用户自助修改密码。

    部署时下发的初始管理员口令只能由用户自己改掉——否则「首次登录必须改密」
    要么做不到（只能管理员代改），要么只能靠提示。改密后递增令牌版本号，
    旧令牌与票据立即失效，前端需重新登录。
    """
    from app.services import system_service

    if user.auth_source == "oa":
        raise HTTPException(
            status_code=400, detail="OA 账号请前往行内 OA 系统修改密码"
        )
    if not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="原密码不正确")
    if payload.current_password == payload.new_password:
        raise HTTPException(status_code=400, detail="新密码不能与原密码相同")
    if (
        user.username == settings.admin_username
        and payload.new_password == settings.admin_password
    ):
        raise HTTPException(status_code=400, detail="新密码不能继续使用部署配置的初始口令")
    system_service.reset_password(db, user, payload.new_password)
    audit.log_audit(
        db,
        "auth.change_password",
        "app_user",
        user.id,
        user,
        {"username": user.username},
        entity_name=user.username,
    )
    db.commit()
    return {"message": "密码已修改，请使用新密码重新登录"}
