"""配置字段、平台 Cookie 名与续期必填项的对应关系。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Tuple


_COOKIE_NAMES = {"csrf_token": "__csrf", "sessdata": "SESSDATA", "dedeuserid": "DedeUserID"}
ACCOUNT_CONFLICT = "补充的账号信息与当前登录不符，请核对或更换登录凭证。"
BILIBILI_LOGIN_HINT = "不填 Cookie 也能搜索和播放公开投稿，但无法播放充电专属投稿。"


def account_conflicts(current: Mapping[str, object], updated: Mapping[str, str]) -> bool:
    """账号标识允许从空值补齐，已知的两个非空值必须相同。"""
    return any(
        current.get(key) and updated.get(key) and current[key] != updated[key]
        for key in ("DedeUserID", "openid", "unionid")
    )


@dataclass(frozen=True)
class CredentialFields:
    section: str
    login: Tuple[str, ...]
    renewal: Tuple[str, ...] = ()
    extra: Tuple[str, ...] = ()

    @property
    def login_cookies(self) -> Tuple[str, ...]:
        return tuple(_COOKIE_NAMES.get(name, name) for name in self.login)

    @property
    def required(self) -> Tuple[str, ...]:
        return self.login_cookies + self.renewal

    def session(self, account: Mapping[str, Any]) -> Dict[str, str]:
        """顺序与已有会话文件的来源指纹保持一致。"""
        values = {}
        for name in self.login + self.renewal + self.extra:
            value = str(account[name])
            if self.section == "qq" or name in ("bili_jct", "ac_time_value", "dedeuserid"):
                value = value.strip()
            values[_COOKIE_NAMES.get(name, name)] = value
        if self.section == "qq":
            values["str_musicid"] = ""
        return values


CREDENTIAL_FIELDS = {
    "163": CredentialFields("netease", ("MUSIC_U",), extra=("csrf_token",)),
    "qq": CredentialFields(
        "qq", ("uin", "qqmusic_key"), ("refresh_key", "refresh_token"),
        ("openid", "unionid", "access_token", "login_type", "expired_at"),
    ),
    "kugou": CredentialFields("kugou", ("KuGoo",), extra=("kg_mid", "kg_dfid")),
    "bilibili": CredentialFields("bilibili", ("sessdata",), ("bili_jct", "ac_time_value"), ("dedeuserid",)),
}
