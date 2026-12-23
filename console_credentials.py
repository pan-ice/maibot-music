"""音乐控制台仅修改当前平台的登录字段，保留配置注释与非登录设置。"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict

import re

from .console_config import ConsoleConfigError as CredentialInputError, write_config
from .credential_fields import ACCOUNT_CONFLICT, CREDENTIAL_FIELDS, account_conflicts
from .credential_refresh import CredentialRefreshError, CredentialStore, is_cookie_value

if TYPE_CHECKING:
    from .plugin import MusicPluginConfig


_COOKIE_PREFIXES = tuple(
    name.lower() + "=" for spec in CREDENTIAL_FIELDS.values() for name in spec.login + spec.renewal + spec.extra
) + ("__csrf=", "cookie:")


def _parse_field(name: str, value: str) -> str | int:
    if not is_cookie_value(value) or value.lower().startswith(_COOKIE_PREFIXES):
        raise CredentialInputError(f"{name} 请只填写单项原始值，不含字段名、空白或整行 Cookie。")
    if name in ("login_type", "expired_at"):
        if not re.fullmatch(r"[0-9]{1,19}", value) or int(value) > (255 if name == "login_type" else 2**63 - 1):
            raise CredentialInputError(f"{name} 请填写有效的非负整数。")
        return int(value)
    if name in ("uin", "dedeuserid"):
        account = value.removeprefix("o") if name == "uin" else value
        if not re.fullmatch(r"[0-9]{1,20}", account) or int(account) == 0:
            raise CredentialInputError(f"{name} 请填写有效的账号 ID。")
    return value


def save_credentials(
    path: Path, platform: str, mode: str, fields: Dict[str, str], current: MusicPluginConfig,
    store: CredentialStore | None = None,
) -> Dict[str, Any]:
    """返回可直接交给插件的完整配置。须在线程中调用，结果不可返回浏览器。"""
    if not isinstance(platform, str) or platform not in CREDENTIAL_FIELDS or mode not in ("replace", "supplement"):
        raise CredentialInputError("未知的音乐平台或保存方式。")
    spec = CREDENTIAL_FIELDS[platform]
    primary, optional = set(spec.login), set(spec.renewal + spec.extra)
    if not isinstance(fields, dict) or not fields or fields.keys() - (primary | optional):
        raise CredentialInputError("请填写所选平台允许保存的凭证字段。")
    section = spec.section
    values = current.model_dump()
    account = values[section]
    before = spec.session(account)
    if mode == "replace":
        if not primary.issubset(fields):
            raise CredentialInputError("更换登录时请填全该平台的主凭证。")
        # 续期字段和设备标识只属于同一次登录，不跨登录沿用。
        defaults = type(current)().model_dump()[section]
        for name in optional:
            account[name] = defaults[name]
    elif primary.intersection(fields) or not all(account[name].strip() for name in primary):
        raise CredentialInputError("补充字段需要已有登录凭证。修改主凭证请使用更换登录。")
    for name, value in fields.items():
        account[name] = _parse_field(name, value)
    if mode == "supplement" and account_conflicts(before, spec.session(account)):
        raise CredentialInputError(ACCOUNT_CONFLICT)
    if platform == "qq" and fields.keys() & set(spec.renewal):
        if not all(account[name].strip() for name in spec.renewal):
            raise CredentialInputError(f"QQ 音乐续期需要同一次登录的 {' 和 '.join(spec.renewal)}。")

    try:
        validated = type(current).model_validate(values).model_dump()
        supplement = None
        if mode == "supplement" and store is not None:
            supplement = store.supplement(before, spec.session(validated[section]))
        return write_config(path, current, validated, during_write=supplement)
    except CredentialInputError:
        raise
    except CredentialRefreshError as exc:
        raise CredentialInputError(str(exc)) from None
    except OSError:
        raise CredentialInputError("无法读写插件配置，请检查配置文件和目录权限。") from None
    except ValueError:
        raise CredentialInputError("插件配置或凭证格式无效，请核对后重试。") from None
