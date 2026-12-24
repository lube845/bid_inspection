"""行内泛微 OA 账号密码认证客户端。

接口协议与 VoxAudit 保持一致，仅使用 Python 标准库，不新增第三方依赖。
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from app.core.config import settings

logger = logging.getLogger(__name__)


def _resolve_base_url(base_url: str | None) -> str:
    value = (base_url if base_url is not None else settings.oa_base_url) or ""
    return value.strip().rstrip("/")


def _read_json(request: urllib.request.Request, timeout: int) -> tuple[int, dict | None]:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200) or 200
            raw = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code or 0
        raw = exc.read() if hasattr(exc, "read") else b""
    if status != 200:
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return status, None


def get_user_info_from_oa(
    loginid: str, *, base_url: str | None = None, timeout: int = 10
) -> dict[str, str] | None:
    """从 OA 获取员工信息；失败返回 None。"""
    resolved_base = _resolve_base_url(base_url)
    if not resolved_base:
        logger.warning("OA 用户信息查询失败：未配置 OA_BASE_URL")
        return None
    url = f"{resolved_base}/api/hrm/resful/getHrmUserInfoWithPage"
    data = {"params": {"pagesize": 1, "workcode": loginid}}
    payload = json.dumps(data).encode("utf-8")
    request = urllib.request.Request(
        url=url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        status, result = _read_json(request, timeout)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("OA 用户信息查询请求失败：%s", exc.__class__.__name__)
        return None
    if status != 200:
        logger.warning("OA 用户信息查询 HTTP 状态异常：%s", status)
        return None
    if not isinstance(result, dict) or result.get("code") != "1":
        code = result.get("code") if isinstance(result, dict) else None
        logger.warning("OA 用户信息查询返回失败：code=%s", code)
        return None
    data_block = result.get("data") or {}
    user_list = data_block.get("dataList") if isinstance(data_block, dict) else None
    if not user_list:
        logger.info("OA 未找到员工信息：loginid=%s", loginid)
        return None
    user = user_list[0] if isinstance(user_list, list) else None
    if not isinstance(user, dict):
        return None
    return {
        "workcode": str(user.get("workcode") or loginid),
        "lastname": str(user.get("lastname") or "未知"),
        "departmentname": str(user.get("departmentname") or "未知"),
        "subcompanyname": str(user.get("subcompanyname") or ""),
        "jobtitle": str(user.get("jobtitle") or ""),
        "email": str(user.get("email") or ""),
        "mobile": str(user.get("mobile") or ""),
        "status": str(user.get("status") or ""),
        "loginid": str(user.get("loginid") or loginid),
    }


def oa_login_with_password(
    loginid: str,
    password: str,
    *,
    base_url: str | None = None,
    timeout: int = 10,
) -> tuple[bool, dict[str, str] | None, str]:
    """使用 OA 工号与密码登录，成功后返回员工信息。"""
    resolved_base = _resolve_base_url(base_url)
    if not resolved_base:
        return False, None, "OA 登录未配置"
    login_url = f"{resolved_base}/api/hrm/login/checkLogin"
    form = {
        "loginid": loginid,
        "userpassword": password,
        "logintype": "1",
        "islangueid": "7",
        "isRememberPassword": "false",
        "validatecode": "",
        "validateCodeKey": "",
        "dynamicPassword": "",
        "messages": "",
        "isie": "false",
        "appid": "",
        "service": "",
    }
    request = urllib.request.Request(
        url=login_url,
        data=urllib.parse.urlencode(form).encode("utf-8"),
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"
        },
        method="POST",
    )
    try:
        status, result = _read_json(request, timeout)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("OA 登录接口请求失败：%s", exc.__class__.__name__)
        return False, None, f"OA登录接口请求失败: {exc}"
    if status != 200 or not isinstance(result, dict):
        logger.warning("OA 登录接口响应异常：status=%s", status)
        return False, None, "OA登录接口请求失败"

    login_ok = (
        str(result.get("loginstatus")).lower() == "true"
        or str(result.get("msgcode")) == "0"
        or str(result.get("code")) == "1"
    )
    if not login_ok:
        msg = result.get("msg") or result.get("message") or "账号或密码错误"
        logger.info("OA 登录失败：loginid=%s", loginid)
        return False, None, str(msg)

    user_info = get_user_info_from_oa(loginid, base_url=resolved_base, timeout=timeout)
    if user_info is None:
        return False, None, "登录成功但无法获取员工信息，请联系管理员"
    return True, user_info, "登录成功"


def probe_connection(base_url: str | None = None, *, timeout: int = 5) -> tuple[bool, str]:
    """轻量探测 OA 地址是否可连通。

    只发起一次 GET 请求，只要收到 HTTP 响应（包括 401 / 404 等业务状态码）
    就认为网络可达；连接拒绝、DNS 失败或超时返回失败原因。
    """
    resolved_base = _resolve_base_url(base_url)
    if not resolved_base:
        return False, "未配置 OA 地址"
    if not resolved_base.lower().startswith(("http://", "https://")):
        return False, "OA 地址必须以 http:// 或 https:// 开头"
    request = urllib.request.Request(url=resolved_base, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200) or 200
    except urllib.error.HTTPError as exc:
        status = exc.code or 0
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", None) or exc
        return False, f"无法连接 OA 地址：{reason}"
    if status >= 500:
        return False, f"OA 地址返回服务端错误（HTTP {status}）"
    return True, f"OA 地址可连通（HTTP {status}）"
