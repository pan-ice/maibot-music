"""QQ 音乐、B 站和酷狗的直连续期协议。"""

from __future__ import annotations

from typing import Dict, Mapping, Tuple
from urllib.parse import unquote

import logging
import re
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
import httpx

from .credential_refresh import (
    CredentialRefreshError,
    LoginRequired,
    RefreshUpdate,
    is_cookie_value,
    issued_cookie,
    refresh_http_client,
    response_object,
)
from .kugou_playback import KUGOU_COOKIE_NAMES
from .public_sources import PUBLIC_USER_AGENT

logger = logging.getLogger("maibot-music.api.credentials")

_QQ_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"
_BILI_HOME = "https://www.bilibili.com"
_BILI_PASSPORT = "https://passport.bilibili.com/x/passport-login/web"
_BILI_COOKIES = ("SESSDATA", "bili_jct", "DedeUserID")
_BILI_CSRF_TAG = re.compile(r'<div\s+id=[\"\']1-name[\"\']\s*>\s*([A-Za-z0-9_-]+)\s*</div>', re.I)
_BILI_PUBLIC_KEY = b"""-----BEGIN PUBLIC KEY-----
MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQDLgd2OAkcGVtoE3ThUREbio0Eg
Uc/prcajMKXvkCKFCWhJYJcLkcM2DKKcSeFpD/j6Boy538YXnR6VhcuUJOhH2x71
nzPjfdTcqMz7djHum0qSZA0AyCBDABUqCrfNgCiJ00Ra7GmRj+YCK1NJEuewlb40
JNrRuoEUXpabUzGB8QIDAQAB
-----END PUBLIC KEY-----"""
_KUGOU_AUTOLOGIN = "https://login-user.kugou.com/v1/autologin"


def _request_headers(referer: str, cookie: str) -> Dict[str, str]:
    return {"User-Agent": PUBLIC_USER_AGENT, "Referer": referer, "Cookie": cookie}


def _join_cookies(values: Mapping[str, str], names: Tuple[str, ...]) -> str:
    return "; ".join(f"{name}={values[name]}" for name in names if values.get(name))


def _decimal(value: object) -> str:
    if type(value) is int and 0 <= value < 10**20:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        return str(int(value))
    return ""


def _quoted_account(value: object) -> str:
    return _decimal(value.removeprefix("o") if isinstance(value, str) else value)


def _qq_code(body: Mapping[str, object]) -> None:
    code = body.get("code")
    if type(code) is not int:
        raise CredentialRefreshError("响应缺少业务码")
    if code in (1000, 104400, 104401):
        raise LoginRequired
    if code != 0:
        raise CredentialRefreshError(f"请求未成功，业务码 {code}")


async def refresh_qq(values: Dict[str, str]) -> RefreshUpdate:
    account = _quoted_account(values["uin"])
    if account in ("", "0"):
        raise LoginRequired("QQ 音乐续期需要数字 musicid")
    key = values["qqmusic_key"]
    login_type = values.get("login_type", "0")
    if login_type == "0":
        login_type = "1" if key.startswith("W_X") else "2"
    if not _decimal(login_type):
        raise LoginRequired("登录类型无效")

    params: Dict[str, str | int] = {
        "loginMode": 2, "openid": values.get("openid", ""), "musickey": key,
        "refresh_key": values["refresh_key"], "refresh_token": values["refresh_token"],
    }
    if login_type != "1":
        params.update({
            "musicid": int(account), "access_token": values.get("access_token", ""),
            "expired_in": int(_decimal(values.get("expired_at")) or "0"),
        })
    if login_type != "2":
        params.update({"str_musicid": values.get("str_musicid") or account, "unionid": values.get("unionid", "")})

    payload = {
        "comm": {"uin": account, "format": "json", "ct": 19, "cv": 0, "authst": key, "tmeLoginType": int(login_type)},
        "req_0": {"module": "music.login.LoginServer", "method": "Login", "param": params},
    }
    async with refresh_http_client(_request_headers("https://y.qq.com/", _join_cookies(values, ("uin", "qqmusic_key")))) as client:
        body = response_object(await client.post(_QQ_URL, json=payload))
    _qq_code(body)
    result = body.get("req_0")
    if not isinstance(result, dict):
        raise CredentialRefreshError("没有登录刷新响应")
    _qq_code(result)
    data = result.get("data")
    if not isinstance(data, dict):
        raise CredentialRefreshError("登录刷新响应没有凭证")
    if _quoted_account(data.get("musicid") or data.get("str_musicid")) != account:
        raise CredentialRefreshError("换发凭证的账号与已配置账号不符或无法确认")
    new_key = data.get("musickey")
    if not is_cookie_value(new_key):
        raise CredentialRefreshError("响应未换发有效 musickey")

    updated = {**values, "qqmusic_key": new_key, "login_type": login_type}
    for name in ("refresh_key", "refresh_token", "openid", "unionid", "access_token", "str_musicid"):
        value = data.get(name)
        if is_cookie_value(value):
            updated[name] = value
    for name, response_name in (("expired_at", "expired_at"), ("login_type", "loginType")):
        number = _decimal(data.get(response_name))
        if number:
            updated[name] = number
    return RefreshUpdate(updated)


def _bili_response(response: httpx.Response) -> Dict[str, object]:
    body = response_object(response)
    code = body.get("code")
    if type(code) is not int:
        raise CredentialRefreshError("响应缺少业务码")
    if code in (-101, -111, 86095):
        raise LoginRequired
    if code != 0:
        raise CredentialRefreshError(f"请求未成功，业务码 {code}")
    return body


def _bili_correspond(timestamp: int) -> str:
    key = serialization.load_pem_public_key(_BILI_PUBLIC_KEY)
    if not isinstance(key, rsa.RSAPublicKey):
        raise CredentialRefreshError("刷新网关公钥无效")
    return key.encrypt(
        f"refresh_{timestamp}".encode(), padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None),
    ).hex()


def _bili_headers(values: Dict[str, str]) -> Dict[str, str]:
    return {**_request_headers(f"{_BILI_HOME}/", _join_cookies(values, _BILI_COOKIES)), "Origin": _BILI_HOME}


async def refresh_bilibili(values: Dict[str, str]) -> RefreshUpdate | None:
    async with refresh_http_client(_bili_headers(values)) as client:
        info = _bili_response(await client.get(f"{_BILI_PASSPORT}/cookie/info")).get("data")
        if not isinstance(info, dict) or type(info.get("refresh")) is not bool:
            raise CredentialRefreshError("无法判断是否需要续期")
        if not info["refresh"]:
            return None
        timestamp = info.get("timestamp")
        if type(timestamp) is not int or not 0 < timestamp < 10**16:
            raise CredentialRefreshError("续期检查没有返回有效时间戳")
        correspondence = await client.get(f"{_BILI_HOME}/correspond/1/{_bili_correspond(timestamp)}")
        correspondence.raise_for_status()
        match = _BILI_CSRF_TAG.search(correspondence.text)
        if match is None:
            raise CredentialRefreshError("续期页面没有返回 refresh_csrf")

        old_token = values["ac_time_value"]
        response = await client.post(f"{_BILI_PASSPORT}/cookie/refresh", data={
            "csrf": values["bili_jct"], "refresh_csrf": match[1], "refresh_token": old_token, "source": "main_web",
        })
        renewed = _bili_response(response).get("data")
    if not isinstance(renewed, dict) or renewed.get("status", 0) != 0:
        raise CredentialRefreshError("响应没有返回有效的续期结果")
    new_token = renewed.get("refresh_token")
    if not is_cookie_value(new_token) or new_token == old_token:
        raise CredentialRefreshError("响应未换发有效的刷新令牌")
    updated = {**values, "ac_time_value": new_token}
    for name in ("SESSDATA", "bili_jct"):
        value = issued_cookie(response, name)
        if not is_cookie_value(value):
            raise CredentialRefreshError(f"响应未换发有效的 {name}")
        updated[name] = value
    new_user = issued_cookie(response, "DedeUserID")
    if new_user is not None:
        if not _decimal(new_user) or (values.get("DedeUserID") and values["DedeUserID"] != new_user):
            raise CredentialRefreshError("换发的 B 站账号不匹配")
        updated["DedeUserID"] = new_user

    async def confirm() -> None:
        async with refresh_http_client(_bili_headers(updated)) as client:
            _bili_response(await client.post(f"{_BILI_PASSPORT}/confirm/refresh", data={
                "csrf": updated["bili_jct"], "refresh_token": old_token,
            }))

    return RefreshUpdate(updated, confirm)


def _kugou_fields(cookie: str) -> Dict[str, str]:
    raw = unquote(cookie) if "=" not in cookie else cookie
    return {name: unquote(value) for name, sep, value in (entry.partition("=") for entry in raw.split("&")) if sep}


async def refresh_kugou(values: Dict[str, str]) -> RefreshUpdate | None:
    fields = _kugou_fields(values["KuGoo"])
    account = _decimal(fields.get("KugooID"))
    token = fields.get("t", "")
    if account in ("", "0") or not is_cookie_value(token):
        raise LoginRequired("KuGoo 不包含网页自动登录所需的账号和令牌")
    app_id = _decimal(fields.get("a_id")) or "0"
    issued_at = _decimal(fields.get("ct"))
    if issued_at and 0 <= time.time() - int(issued_at) < 86400:
        return None
    params = {
        "a_id": app_id, "userid": account, "t": token, "ct": issued_at or str(int(time.time())),
        "callback": "", "domain": "kugou.com", "plat": "3" if app_id == "1001" else "4",
    }
    for source, target in (("kg_mid", "mid"), ("kg_dfid", "dfid")):
        if values.get(source):
            params[target] = values[source]

    headers = _request_headers("https://www.kugou.com/", _join_cookies(values, KUGOU_COOKIE_NAMES))
    async with refresh_http_client(headers) as client:
        response = await client.get(_KUGOU_AUTOLOGIN, params=params)
    if response.status_code == 401:
        raise LoginRequired
    response.raise_for_status()
    new_cookie = issued_cookie(response, "KuGoo")
    if new_cookie is None:
        logger.warning("酷狗官网登录未下发新的 KuGoo，保留原凭证。")
        return None
    if not is_cookie_value(new_cookie):
        raise CredentialRefreshError("酷狗下发的 KuGoo 值无效")
    renewed = _kugou_fields(new_cookie)
    if _decimal(renewed.get("KugooID")) != account or not is_cookie_value(renewed.get("t")):
        raise CredentialRefreshError("换发的 KuGoo 账号不匹配或缺少令牌")
    updated = {**values, "KuGoo": new_cookie}
    for name in ("kg_mid", "kg_dfid"):
        value = issued_cookie(response, name)
        if is_cookie_value(value):
            updated[name] = value
    return RefreshUpdate(updated)
