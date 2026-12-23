"""音乐控制台的可编辑设置，以及凭证和基础配置共用的 TOML 写入逻辑。"""

from __future__ import annotations

from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from pydantic import ValidationError
from tempfile import NamedTemporaryFile
from threading import Lock
from tomlkit import array, inline_table, parse, table
from tomlkit.exceptions import TOMLKitError
from typing import TYPE_CHECKING, Any, Dict

import tomllib

from .credential_fields import CREDENTIAL_FIELDS

if TYPE_CHECKING:
    from .plugin import MusicPluginConfig


class ConsoleConfigError(ValueError):
    """可向控制台展示的配置错误，不包含文件内容、路径或凭证。"""


_CONFLICT = "配置已发生变化，请刷新并核对最新配置后再保存。"
_SAVE_LOCK = Lock()

# 读写使用同一份白名单，新增的模型字段不会自动开放给控制台。
_MUSIC_FIELDS = (
    "platform_priority", "command_prefix", "auto_parse_url", "auto_parse_bilibili_url", "auto_parse_card",
    "search_limit", "search_sort_strategy", "preferred_artists", "artist_aliases", "fuzzy_artist_matching",
    "auto_select_first", "llm_select_song", "play_mode", "voice_source", "cache_storage_dir", "cache_napcat_dir",
    "cache_max_size_mb", "cache_expire_hours", "cache_cleanup_interval_hours", "cache_max_file_size_mb",
    "cache_download_timeout_seconds",
)
_SETTINGS = {
    **{key: ("music", key) for key in _MUSIC_FIELDS},
    "bilibili_output_mode": ("bilibili", "output_mode"),
    **{f"{spec.section}_auto_refresh": (spec.section, "auto_refresh") for spec in CREDENTIAL_FIELDS.values()},
}


def settings_fields(config: MusicPluginConfig) -> Dict[str, Any]:
    """只返回当前生效的基础配置。"""
    sections = config.model_dump(include={
        "music": set(_MUSIC_FIELDS),
        **{spec.section: {"auto_refresh"} for spec in CREDENTIAL_FIELDS.values()},
        "bilibili": {"auto_refresh", "output_mode"},
    })
    return {key: sections[section][name] for key, (section, name) in _SETTINGS.items()}


def save_settings(path: Path, fields: Dict[str, Any], current: MusicPluginConfig) -> Dict[str, Any]:
    """用插件自身的模型校验合并后的配置，不允许提交模型会忽略的附加字段。"""
    if not isinstance(fields, dict) or not fields or fields.keys() - _SETTINGS.keys():
        raise ConsoleConfigError("请只提交需要修改的基础配置项。")
    values = current.model_dump()
    for key, value in fields.items():
        section, name = _SETTINGS[key]
        if type(value) is not type(values[section][name]):
            raise ConsoleConfigError("配置项类型不正确，请核对后重试。")
        if type(value) is int and not 1 <= value <= 2**53 - 1:
            raise ConsoleConfigError("搜索数量和缓存参数必须是有效的正整数。")
        if key == "command_prefix" and (len(value) != 1 or value.isspace() or not value.isprintable()):
            raise ConsoleConfigError("点歌命令前缀应为一个非空白字符，例如 / 或 #。")
        if key in ("cache_storage_dir", "cache_napcat_dir") and (
            not value.strip() or any(char in value for char in "\r\n\x00")
        ):
            raise ConsoleConfigError("请填写有效的缓存目录。")
        if key == "preferred_artists" and any(not isinstance(item, str) or not item.strip() for item in value):
            raise ConsoleConfigError("偏好歌手请填写非空的歌手名。")
        if key == "artist_aliases" and any(
            not isinstance(group, dict) or group.keys() != {"name", "aliases"} for group in value
        ):
            raise ConsoleConfigError("每组歌手别名只能包含主名和别名列表。")
        values[section][name] = value
    try:
        validated = type(current).model_validate(values, strict=True).model_dump()
    except ValidationError as exc:
        # 不将校验异常原文返回页面，模型级错误可能包含整份配置。
        location = exc.errors(include_input=False, include_context=False)[0]["loc"]
        if location[:2] == ("music", "artist_aliases"):
            raise ConsoleConfigError("每组须填写主名和至少一个不同的别名，同一署名不能出现在多组中。") from None
        if location[:2] == ("music", "platform_priority"):
            raise ConsoleConfigError("请选择支持的点歌平台，同一平台不能重复添加。") from None
        raise ConsoleConfigError("配置项的值不符合要求，请核对后重试。") from None
    if validated != values:
        raise ConsoleConfigError("请使用当前版本支持的配置值。")
    return write_config(path, current, validated)


def _read(path: Path) -> bytes:
    if path.is_symlink():
        raise ConsoleConfigError("配置文件不能是符号链接。")
    return path.read_bytes()


def _write(path: Path, source: bytes, content: bytes) -> None:
    handle = NamedTemporaryFile(dir=path.parent, prefix=".music-config-", delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(content)
        if _read(path) != source:
            raise ConsoleConfigError(_CONFLICT)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_config(
    path: Path, current: MusicPluginConfig, validated: Dict[str, Any],
    *, during_write: AbstractContextManager[None] | None = None,
) -> Dict[str, Any]:
    """线程中只写入模型值有变化的字段，保留原文件的注释和其他设置。结果仅供插件核对热更新。"""
    try:
        with _SAVE_LOCK:
            source = _read(path)
            document = parse(source.decode("utf-8"))
            if type(current).model_validate(document.unwrap()) != current:
                raise ConsoleConfigError(_CONFLICT)
            previous = current.model_dump()
            if validated == previous:
                return validated
            for section, values in validated.items():
                for name, value in values.items():
                    if previous[section][name] == value:
                        continue
                    if section not in document:
                        document[section] = table()
                    if section == "music" and name == "artist_aliases":
                        # 以行内表数组保存，避免自动转成子表后丢失模板中的示例注释。
                        groups = array()
                        for group in value:
                            entry = inline_table()
                            entry.update(group)
                            groups.append(entry)
                        value = groups
                    document[section][name] = value
            content = document.as_string()
            if type(current).model_validate(tomllib.loads(content)).model_dump() != validated:
                raise ConsoleConfigError("写入前校验失败，已保留原配置。")
            with during_write if during_write is not None else nullcontext():
                _write(path, source, content.encode("utf-8"))
            return validated
    except ConsoleConfigError:
        raise
    except OSError:
        raise ConsoleConfigError("无法读写插件配置，请检查配置文件和目录权限。") from None
    except (ValueError, TOMLKitError):
        raise ConsoleConfigError("插件配置格式无效，请核对后重试。") from None
