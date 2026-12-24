"""行内 OA 账号密码登录与唯一内置管理员约束测试。

所有 OA HTTP 请求均在测试内 mock，不依赖任何真实内网 OA 服务。
"""

from __future__ import annotations

import json
import logging
from urllib.error import URLError
from urllib.parse import parse_qs

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, settings
from app.models import AuditLog, User
from app.models.enums import UserRole
from app.services import oa_auth, rate_limit, system_service

LOGIN_URL = "/api/v1/auth/login"
OA_BASE = "http://oa.test:8000"

DEFAULT_OA_USER = {
    "workcode": "OA1001",
    "lastname": "张三",
    "departmentname": "财务部",
    "subcompanyname": "本部",
    "jobtitle": "财务经理",
    "email": "zhangsan@example.com",
    "mobile": "13800000000",
    "status": "1",
    "loginid": "zhangsan",
}


def _user_payload(user: dict | None = None) -> dict:
    merged = dict(DEFAULT_OA_USER)
    merged.update(user or {})
    return {"code": "1", "data": {"dataList": [merged]}}


class FakeResponse:
    def __init__(self, status: int = 200, payload=None):
        self.status = status
        self._raw = (
            json.dumps(payload if payload is not None else {}).encode("utf-8")
        )

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOA:
    def __init__(
        self,
        *,
        login_payload=None,
        user_payload=None,
        login_status=200,
        user_status=200,
        login_exc=None,
        user_exc=None,
    ):
        self.login_payload = (
            {"loginstatus": "true", "msgcode": "0"}
            if login_payload is None
            else login_payload
        )
        self.user_payload = _user_payload() if user_payload is None else user_payload
        self.login_status = login_status
        self.user_status = user_status
        self.login_exc = login_exc
        self.user_exc = user_exc
        self.requests = []
        self.login_forms = []

    def __call__(self, request, timeout=10):
        self.requests.append(request)
        if request.full_url.endswith("/api/hrm/login/checkLogin"):
            self.login_forms.append(
                parse_qs(
                    (request.data or b"").decode("utf-8"), keep_blank_values=True
                )
            )
            if self.login_exc:
                raise self.login_exc
            return FakeResponse(self.login_status, self.login_payload)
        if request.full_url.endswith("/api/hrm/resful/getHrmUserInfoWithPage"):
            if self.user_exc:
                raise self.user_exc
            payload = self.user_payload
            if callable(payload):
                payload = payload(request)
            return FakeResponse(self.user_status, payload)
        raise AssertionError(f"unexpected OA URL: {request.full_url}")

    def called_login(self) -> bool:
        return any(
            "/api/hrm/login/checkLogin" in req.full_url for req in self.requests
        )


def _install_oa(monkeypatch, **kwargs) -> FakeOA:
    fake = FakeOA(**kwargs)
    monkeypatch.setattr(oa_auth.urllib.request, "urlopen", fake)
    return fake


@pytest.fixture(autouse=True)
def _reset_login_rate_limit():
    rate_limit.login_limiter.clear()
    yield
    rate_limit.login_limiter.clear()


def _login(client: TestClient, account: str, password: str):
    return client.post(LOGIN_URL, json={"username": account, "password": password})


def _token(client: TestClient, account: str, password: str) -> dict:
    response = _login(client, account, password)
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _add_user(
    db,
    *,
    username: str,
    employee_no: str,
    auth_source: str = "local",
    role: str = UserRole.USER.value,
    email: str | None = None,
    department: str = "",
    is_active: bool = True,
    password_hash: str | None = None,
) -> User:
    from app.core.security import hash_password

    if auth_source == "local":
        stored_hash = hash_password(password_hash or "x")
    else:
        stored_hash = password_hash or "!OA_MANAGED!"
    user = User(
        username=username,
        employee_no=employee_no,
        email=email,
        display_name=username,
        department=department,
        auth_source=auth_source,
        password_hash=stored_hash,
        role=role,
        is_active=is_active,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# --------------------------------------------------------------------------- 配置


def test_settings_oa_auth_enabled_ignores_empty_and_placeholder():
    for value in ("", "   ", "<your_oa_base_url>", "oa.com:8000", "ftp://oa.test"):
        assert Settings(oa_base_url=value).oa_auth_enabled is False
    for value in (
        "http://oa.com:8000",
        " https://oa.internal/ ",
        "HTTP://oa.internal",
    ):
        assert Settings(oa_base_url=value).oa_auth_enabled is True


def test_settings_oa_defaults_match_voxaudit():
    loaded = Settings(_env_file=None)
    assert loaded.oa_base_url == ""
    assert loaded.oa_secret_key == ""
    assert loaded.oa_api_identifier == ""
    assert loaded.oa_token_expire_minutes == 5
    assert loaded.oa_time_offset_seconds == 0
    assert loaded.oa_auth_enabled is False


def test_auth_config_endpoint_does_not_leak_secret(db, monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    monkeypatch.setattr(settings, "oa_secret_key", "top-secret-value")
    with TestClient(app) as client:
        response = client.get("/api/v1/auth/config")
    assert response.status_code == 200
    assert response.json() == {"oa_auth_enabled": True}
    assert "top-secret-value" not in response.text
    assert OA_BASE not in response.text


def test_auth_config_endpoint_disabled(db, monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "oa_base_url", "")
    with TestClient(app) as client:
        response = client.get("/api/v1/auth/config")
    assert response.status_code == 200
    assert response.json() == {"oa_auth_enabled": False}


# --------------------------------------------------------------------------- OA 客户端


def test_get_user_info_from_oa_parses_expected_fields(monkeypatch):
    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    fake = _install_oa(monkeypatch)

    info = oa_auth.get_user_info_from_oa("zhangsan")

    assert info == {
        "workcode": "OA1001",
        "lastname": "张三",
        "departmentname": "财务部",
        "subcompanyname": "本部",
        "jobtitle": "财务经理",
        "email": "zhangsan@example.com",
        "mobile": "13800000000",
        "status": "1",
        "loginid": "zhangsan",
    }
    request = fake.requests[0]
    assert request.full_url == f"{OA_BASE}/api/hrm/resful/getHrmUserInfoWithPage"
    assert json.loads(request.data.decode("utf-8")) == {
        "params": {"pagesize": 1, "workcode": "zhangsan"}
    }
    headers = {k.lower(): v for k, v in request.header_items()}
    assert headers["content-type"] == "application/json"


def test_get_user_info_from_oa_handles_failures(monkeypatch):
    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)

    _install_oa(monkeypatch, user_payload={"code": "0"})
    assert oa_auth.get_user_info_from_oa("zhangsan") is None

    _install_oa(monkeypatch, user_payload={"code": "1", "data": {"dataList": []}})
    assert oa_auth.get_user_info_from_oa("zhangsan") is None

    _install_oa(monkeypatch, user_status=500)
    assert oa_auth.get_user_info_from_oa("zhangsan") is None

    _install_oa(monkeypatch, user_exc=URLError("boom"))
    assert oa_auth.get_user_info_from_oa("zhangsan") is None


def test_oa_login_posts_form_and_fetches_user(monkeypatch, caplog):
    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    fake = _install_oa(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="app.services.oa_auth")

    ok, info, message = oa_auth.oa_login_with_password(
        "zhangsan", "SuperSecret123"
    )

    assert ok is True
    assert message == "登录成功"
    assert info["lastname"] == "张三"
    form = fake.login_forms[0]
    assert form == {
        "loginid": ["zhangsan"],
        "userpassword": ["SuperSecret123"],
        "logintype": ["1"],
        "islangueid": ["7"],
        "isRememberPassword": ["false"],
        "validatecode": [""],
        "validateCodeKey": [""],
        "dynamicPassword": [""],
        "messages": [""],
        "isie": ["false"],
        "appid": [""],
        "service": [""],
    }
    headers = {k.lower(): v for k, v in fake.requests[0].header_items()}
    assert headers["content-type"] == "application/x-www-form-urlencoded; charset=UTF-8"
    assert "SuperSecret123" not in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        {"loginstatus": "true"},
        {"loginstatus": True},
        {"msgcode": "0"},
        {"code": "1"},
    ],
)
def test_oa_login_success_conditions(monkeypatch, payload):
    fake = _install_oa(monkeypatch, login_payload=payload)
    ok, info, _ = oa_auth.oa_login_with_password(
        "zhangsan", "pw", base_url=OA_BASE + "/"
    )
    assert ok is True
    assert info["workcode"] == "OA1001"
    assert fake.requests[0].full_url == f"{OA_BASE}/api/hrm/login/checkLogin"


def test_oa_login_failure_returns_message(monkeypatch):
    _install_oa(
        monkeypatch, login_payload={"loginstatus": "false", "msg": "密码已过期"}
    )
    ok, info, message = oa_auth.oa_login_with_password(
        "zhangsan", "pw", base_url=OA_BASE
    )
    assert (ok, info, message) == (False, None, "密码已过期")

    _install_oa(monkeypatch, login_payload={"loginstatus": "false"})
    ok, info, message = oa_auth.oa_login_with_password(
        "zhangsan", "pw", base_url=OA_BASE
    )
    assert (ok, info, message) == (False, None, "账号或密码错误")


def test_oa_login_requires_user_info(monkeypatch):
    _install_oa(monkeypatch, user_status=500)
    ok, info, message = oa_auth.oa_login_with_password(
        "zhangsan", "pw", base_url=OA_BASE
    )
    assert ok is False
    assert info is None
    assert message == "登录成功但无法获取员工信息，请联系管理员"


def test_oa_login_network_error(monkeypatch):
    _install_oa(monkeypatch, login_exc=URLError("unreachable"))
    ok, info, message = oa_auth.oa_login_with_password(
        "zhangsan", "pw", base_url=OA_BASE
    )
    assert ok is False
    assert info is None
    assert "OA登录接口请求失败" in message


# --------------------------------------------------------------------------- 登录路由


def test_local_admin_login_still_works_when_oa_enabled(monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    fake = _install_oa(monkeypatch)
    with TestClient(app) as client:
        response = _login(client, "admin", "admin123")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["user"]["auth_source"] == "local"
    assert body["user"]["department"] == ""
    assert fake.called_login() is False


def test_known_local_user_uses_local_password_even_if_oa_enabled(
    db, monkeypatch, tmp_path
):
    from app.main import app

    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    fake = _install_oa(monkeypatch)
    with TestClient(app) as client:
        admin_headers = _token(client, "admin", "admin123")
        created = client.post(
            "/api/v1/system/users",
            headers=admin_headers,
            json={
                "username": "local1",
                "employee_no": "L1001",
                "password": "localpass1",
                "role": "user",
            },
        )
        assert created.status_code == 201, created.text
        response = _login(client, "L1001", "localpass1")
    assert response.status_code == 200, response.text
    assert response.json()["user"]["auth_source"] == "local"
    assert fake.called_login() is False


def test_known_oa_user_login_disabled_environment(db, monkeypatch):
    from app.main import app

    _add_user(
        db,
        username="张三",
        employee_no="OA1001",
        auth_source="oa",
        department="财务部",
    )
    monkeypatch.setattr(settings, "oa_base_url", "")
    fake = _install_oa(monkeypatch)
    with TestClient(app) as client:
        response = _login(client, "OA1001", "any-password")
    assert response.status_code == 401
    assert response.json()["detail"] == "当前环境未启用 OA 登录"
    assert fake.requests == []


def test_known_oa_user_login_syncs_profile_and_hides_change_password(
    db, monkeypatch
):
    from app.main import app

    user = _add_user(
        db,
        username="旧名字",
        employee_no="OA1001",
        auth_source="oa",
        email="old@example.com",
        department="旧部门",
    )
    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    _install_oa(monkeypatch)
    with TestClient(app) as client:
        response = _login(client, "OA1001", "oa-pass")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["user"]["auth_source"] == "oa"
        assert body["user"]["username"] == "张三"
        assert body["user"]["display_name"] == "张三"
        assert body["user"]["department"] == "财务部"
        assert body["user"]["email"] == "zhangsan@example.com"
        assert "warn_default_password" not in body["user"]

        me = client.get("/api/v1/auth/me").json()
        assert me["auth_source"] == "oa"
        assert me["department"] == "财务部"

        change = client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "oa-pass", "new_password": "newpass123"},
        )
        assert change.status_code == 400
        assert change.json()["detail"] == "OA 账号请前往行内 OA 系统修改密码"

    db.refresh(user)
    assert user.username == "张三"
    assert user.display_name == "张三"
    assert user.department == "财务部"
    assert user.email == "zhangsan@example.com"


def test_known_oa_user_success_does_not_block_on_email_conflict(db, monkeypatch):
    from app.main import app

    _add_user(
        db, username="占用者", employee_no="LOCAL9", email="taken@example.com"
    )
    oa_user = _add_user(
        db,
        username="OA用户",
        employee_no="OA1001",
        auth_source="oa",
        email="keepme@example.com",
    )
    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    _install_oa(monkeypatch, user_payload=_user_payload({"email": "TAKEN@example.com"}))
    with TestClient(app) as client:
        response = _login(client, "OA1001", "oa-pass")
    assert response.status_code == 200, response.text
    assert response.json()["user"]["email"] == "keepme@example.com"
    db.refresh(oa_user)
    assert oa_user.email == "keepme@example.com"
    assert oa_user.department == "财务部"


def test_known_oa_user_login_failure_and_disabled(db, monkeypatch):
    from app.main import app

    user = _add_user(
        db, username="OA用户", employee_no="OA1001", auth_source="oa"
    )
    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    _install_oa(
        monkeypatch, login_payload={"loginstatus": "false", "message": "密码错误"}
    )
    with TestClient(app) as client:
        failed = _login(client, "OA1001", "bad-pass")
    assert failed.status_code == 401
    assert failed.json()["detail"] == "密码错误"

    user.is_active = False
    db.commit()
    _install_oa(monkeypatch)
    with TestClient(app) as client:
        disabled = _login(client, "OA1001", "oa-pass")
    assert disabled.status_code == 401
    assert disabled.json()["detail"] == "账号已停用，请联系管理员"


def test_unknown_account_when_oa_disabled(db, monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "oa_base_url", "")
    fake = _install_oa(monkeypatch)
    with TestClient(app) as client:
        response = _login(client, "NOPE99", "pw")
    assert response.status_code == 401
    assert response.json()["detail"] == "账号或密码错误"
    assert fake.requests == []


def test_unknown_account_jit_provisions_oa_user_and_audits(db, monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    _install_oa(
        monkeypatch,
        user_payload=_user_payload(
            {
                "workcode": "OA9001",
                "lastname": "李四",
                "departmentname": "工程部",
                "email": "lisi@example.com",
            }
        ),
    )
    with TestClient(app) as client:
        response = _login(client, "OA9001", "oa-pass")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["user"]["auth_source"] == "oa"
    assert body["user"]["role"] == "user"
    assert body["user"]["department"] == "工程部"
    assert body["user"]["email"] == "lisi@example.com"
    assert "warn_default_password" not in body["user"]

    created = db.query(User).filter(User.employee_no == "OA9001").one()
    assert created.auth_source == "oa"
    assert created.username == "李四"
    assert created.display_name == "李四"
    assert created.department == "工程部"
    assert created.password_hash == "!OA_MANAGED!"
    assert created.role == UserRole.USER.value
    assert created.is_active is True

    audit = (
        db.query(AuditLog)
        .filter(AuditLog.action == "user.oa_provision", AuditLog.entity_id == created.id)
        .one()
    )
    assert audit.payload["entity_name"] == "李四"


def test_jit_rejects_when_workcode_belongs_to_local_account(db, monkeypatch):
    from app.main import app

    _add_user(
        db, username="本地用户", employee_no="BOUND01", auth_source="local"
    )
    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    _install_oa(
        monkeypatch,
        user_payload=_user_payload({"workcode": "BOUND01", "loginid": "alias"}),
    )
    with TestClient(app) as client:
        response = _login(client, "alias@example.com", "oa-pass")
    assert response.status_code == 401
    assert (
        response.json()["detail"] == "该工号已绑定本地账号，请使用本地密码登录"
    )


def test_jit_reuses_existing_oa_account_found_by_workcode(db, monkeypatch):
    from app.main import app

    existing = _add_user(
        db,
        username="旧OA",
        employee_no="OA3003",
        auth_source="oa",
        department="旧部门",
    )
    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    _install_oa(
        monkeypatch,
        user_payload=_user_payload(
            {"workcode": "OA3003", "lastname": "新名字", "departmentname": "新部门"}
        ),
    )
    with TestClient(app) as client:
        response = _login(client, "another-login", "oa-pass")
    assert response.status_code == 200, response.text
    assert response.json()["user"]["id"] == existing.id
    db.refresh(existing)
    assert existing.display_name == "新名字"
    assert existing.department == "新部门"


def test_jit_email_conflict_and_empty_email_become_none(db, monkeypatch):
    from app.main import app

    _add_user(
        db, username="占用邮箱", employee_no="TAKEN1", email="taken@example.com"
    )
    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    _install_oa(
        monkeypatch,
        user_payload=_user_payload(
            {
                "workcode": "OA9002",
                "lastname": "王五",
                "departmentname": "法务部",
                "email": "TAKEN@example.com",
            }
        ),
    )
    with TestClient(app) as client:
        response = _login(client, "OA9002", "oa-pass")
    assert response.status_code == 200, response.text
    created = db.query(User).filter(User.employee_no == "OA9002").one()
    assert created.email is None

    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    _install_oa(
        monkeypatch,
        user_payload=_user_payload(
            {
                "workcode": "OA9003",
                "lastname": "赵六",
                "departmentname": "人事部",
                "email": "",
            }
        ),
    )
    with TestClient(app) as client:
        response = _login(client, "OA9003", "oa-pass")
    assert response.status_code == 200, response.text
    created = db.query(User).filter(User.employee_no == "OA9003").one()
    assert created.email is None


def test_jit_falls_back_to_account_as_workcode(db, monkeypatch):
    from app.main import app

    monkeypatch.setattr(settings, "oa_base_url", OA_BASE)
    _install_oa(
        monkeypatch,
        user_payload=_user_payload(
            {"workcode": "", "lastname": "无工号", "email": ""}
        ),
    )
    with TestClient(app) as client:
        response = _login(client, "LOGIN009", "oa-pass")
    assert response.status_code == 200, response.text
    created = db.query(User).filter(User.employee_no == "LOGIN009").one()
    assert created.auth_source == "oa"
    assert created.display_name == "无工号"


# --------------------------------------------------------------------------- 唯一内置管理员约束


def test_create_user_rejects_admin_and_forces_local_user(db):
    with pytest.raises(system_service.SystemError) as excinfo:
        system_service.create_user(
            db,
            "second_admin",
            "pass1234",
            "第二管理员",
            UserRole.ADMIN.value,
            employee_no="ADM002",
        )
    assert str(excinfo.value) == "系统仅保留唯一内置管理员，不支持新增管理员账号"

    created = system_service.create_user(
        db, "normal", "pass1234", "普通用户", "user", employee_no="U0001"
    )
    assert created["role"] == "user"
    assert created["auth_source"] == "local"
    assert created["department"] == ""


def test_update_user_rejects_admin_promotion(db):
    created = system_service.create_user(
        db, "normal", "pass1234", "普通用户", "user", employee_no="U0002"
    )
    user = db.get(User, created["id"])
    with pytest.raises(system_service.SystemError) as excinfo:
        system_service.update_user(db, user, role=UserRole.ADMIN.value)
    assert (
        str(excinfo.value)
        == "系统仅保留唯一内置管理员，不允许将其他账号提升为管理员"
    )


def test_oa_account_profile_is_read_only_except_active_flag(db):
    oa_user = _add_user(
        db,
        username="OA用户",
        employee_no="OA8008",
        auth_source="oa",
        department="工程部",
        email="oa8008@example.com",
    )
    for kwargs in (
        {"display_name": "改名"},
        {"identity_set": {"username": "改名"}},
        {"identity_set": {"employee_no": "E999"}},
        {"identity_set": {"email": "new@example.com"}},
        {"role": UserRole.ADMIN.value},
    ):
        with pytest.raises(system_service.SystemError) as excinfo:
            system_service.update_user(db, oa_user, **kwargs)
        assert str(excinfo.value) in {
            "系统仅保留唯一内置管理员，不允许将其他账号提升为管理员",
            "OA 账号资料由行内 OA 自动同步，仅支持启用/停用",
        }

    updated = system_service.update_user(db, oa_user, is_active=False)
    assert updated["is_active"] is False
    db.refresh(oa_user)
    assert oa_user.display_name == "OA用户"
    assert oa_user.employee_no == "OA8008"
    assert oa_user.email == "oa8008@example.com"


def test_reset_password_rejects_oa_account(db):
    oa_user = _add_user(db, username="OA用户", employee_no="OA8009", auth_source="oa")
    with pytest.raises(system_service.SystemError) as excinfo:
        system_service.reset_password(db, oa_user, "newpass123")
    assert str(excinfo.value) == "OA 账号不支持本地重置密码，请前往行内 OA 修改"


def test_system_user_endpoints_enforce_admin_constraints_and_oa_fields(
    db, monkeypatch
):
    from app.main import app

    monkeypatch.setattr(settings, "oa_base_url", "")
    with TestClient(app) as client:
        headers = _token(client, "admin", "admin123")

        rejected = client.post(
            "/api/v1/system/users",
            headers=headers,
            json={
                "username": "admin2",
                "employee_no": "ADM002",
                "password": "pass1234",
                "role": "admin",
            },
        )
        assert rejected.status_code == 400
        assert rejected.json()["detail"] == "系统仅保留唯一内置管理员，不支持新增管理员账号"

        normal = client.post(
            "/api/v1/system/users",
            headers=headers,
            json={
                "username": "normal2",
                "employee_no": "U0003",
                "password": "pass1234",
                "role": "user",
            },
        )
        assert normal.status_code == 201, normal.text
        normal_id = normal.json()["id"]
        promoted = client.patch(
            f"/api/v1/system/users/{normal_id}",
            headers=headers,
            json={"role": "admin"},
        )
        assert promoted.status_code == 400
        assert (
            promoted.json()["detail"]
            == "系统仅保留唯一内置管理员，不允许将其他账号提升为管理员"
        )

        oa_user = _add_user(
            db,
            username="OA用户",
            employee_no="OA7007",
            auth_source="oa",
            department="技术部",
            email="oa7007@example.com",
        )
        listed = client.get("/api/v1/system/users", headers=headers)
        assert listed.status_code == 200
        item = next(
            entry for entry in listed.json()["items"] if entry["id"] == oa_user.id
        )
        assert item["auth_source"] == "oa"
        assert item["department"] == "技术部"

        edit = client.patch(
            f"/api/v1/system/users/{oa_user.id}",
            headers=headers,
            json={"display_name": "手工改名"},
        )
        assert edit.status_code == 400
        assert "OA 账号资料由行内 OA 自动同步" in edit.json()["detail"]

        toggle = client.patch(
            f"/api/v1/system/users/{oa_user.id}",
            headers=headers,
            json={"is_active": False},
        )
        assert toggle.status_code == 200, toggle.text
        assert toggle.json()["is_active"] is False

        reset = client.post(
            f"/api/v1/system/users/{oa_user.id}/password",
            headers=headers,
            json={"password": "newpass123"},
        )
        assert reset.status_code == 400
        assert (
            reset.json()["detail"]
            == "OA 账号不支持本地重置密码，请前往行内 OA 修改"
        )


def test_action_label_for_oa_provision():
    assert (
        system_service.ACTION_LABELS["user.oa_provision"]
        == "OA 首次登录自动建号"
    )
