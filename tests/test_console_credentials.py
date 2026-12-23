"""使用临时 TOML 和模拟凭证验证控制台保存边界。"""

from pathlib import Path
from typing import Dict

import tomllib

import pytest

from maibot_music_test_target.console_credentials import CredentialInputError, save_credentials
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig


@pytest.fixture
def path(tmp_path: Path) -> Path:
    config = tmp_path / "config.toml"
    config.write_text(
        """[plugin]
config_version = "1.27.0"
[music]
platform_priority = ["qq", "163"]
[netease]
MUSIC_U = "old-music"
csrf_token = "old-csrf"
[qq]
uin = "12345"
qqmusic_key = "old-key"  # 保留注释
refresh_key = "old-refresh-key"
refresh_token = "old-refresh-token"
openid = "old-openid"
unionid = "old-unionid"
access_token = "old-access-token"
login_type = 2
expired_at = 100
auto_refresh = false
[bilibili]
output_mode = "video"
[unknown]
setting = "原样保留"
""", encoding="utf-8",
    )
    return config


def current(path: Path) -> MusicPluginConfig:
    return MusicPluginConfig.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))


def test_replace_qq_only_edits_login_fields(path: Path) -> None:
    config = current(path)
    new = {"uin": "o000111", "qqmusic_key": "new-key=="}
    result = save_credentials(path, "qq", "replace", new, config)
    assert config.qq.uin == "12345"
    assert result == current(path).model_dump()
    assert result["qq"] == {
        **new, "auto_refresh": False, "refresh_key": "", "refresh_token": "", "openid": "",
        "unionid": "", "access_token": "", "login_type": 0, "expired_at": 0,
    }
    assert result["music"]["platform_priority"] == ["qq", "163"]
    assert result["netease"] == config.netease.model_dump()
    text = path.read_text(encoding="utf-8")
    assert "# 保留注释" in text and 'setting = "原样保留"' in text
    assert "old-key" not in text and "old-refresh" not in text
    assert list(path.parent.iterdir()) == [path]


def test_supplement_qq_preserves_omitted_settings_and_converts_numbers(path: Path) -> None:
    config = current(path)
    updated = save_credentials(path, "qq", "supplement", {
        "refresh_key": "new-refresh-key", "refresh_token": "new-refresh-token", "login_type": "1", "expired_at": "900",
    }, config)
    assert updated["qq"] == {
        **config.qq.model_dump(), "refresh_key": "new-refresh-key", "refresh_token": "new-refresh-token",
        "login_type": 1, "expired_at": 900,
    }
    assert updated == current(path).model_dump()


def test_partial_bilibili_login_and_supplement(path: Path) -> None:
    login = {"sessdata": "session%2Cfake", "bili_jct": "test-csrf"}
    result = save_credentials(path, "bilibili", "replace", login, current(path))
    assert result["bilibili"]["output_mode"] == "video"
    assert not result["bilibili"]["ac_time_value"]
    result = save_credentials(path, "bilibili", "supplement", {"ac_time_value": "test-refresh"}, current(path))
    assert result["bilibili"]["ac_time_value"] == "test-refresh"
    assert result["bilibili"]["sessdata"] == login["sessdata"]
    save_credentials(path, "bilibili", "replace", {"sessdata": "new-session"}, current(path))
    assert current(path).bilibili.bili_jct == current(path).bilibili.ac_time_value == ""


def test_kugou_missing_section_and_netease_replacement(path: Path) -> None:
    data = {"KuGoo": "a_id=1001&KugooID=23001&t=new%3D=", "kg_mid": "device"}
    save_credentials(path, "kugou", "replace", data, current(path))
    save_credentials(path, "163", "replace", {"MUSIC_U": "test-music"}, current(path))
    config = current(path)
    assert config.kugou.KuGoo == data["KuGoo"] and config.kugou.kg_mid == "device"
    assert config.netease.MUSIC_U == "test-music" and not config.netease.csrf_token


def test_plugin_template_round_trips_through_sdk(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_bytes((Path(__file__).parents[1] / "config.example.toml").read_bytes())
    plugin = MusicPlugin()
    plugin.set_plugin_config(tomllib.loads(path.read_text(encoding="utf-8")))
    new = save_credentials(path, "163", "replace", {"MUSIC_U": "fresh-login"}, plugin.config)
    plugin.set_plugin_config(new)
    assert plugin.config == current(path)
    assert plugin.config.netease.MUSIC_U == "fresh-login"
    assert plugin.config.music.platform_priority == []
    priority = plugin.get_webui_config_schema()["sections"]["music"]["fields"]["platform_priority"]
    assert priority["choices"] == ["163", "qq", "kugou", "bilibili"]
    assert not priority.get("disabled")


@pytest.mark.parametrize(("platform", "mode", "fields"), [
    ("private-value", "replace", {"uin": "12345"}),
    ("qq", "private-value", {"uin": "12345"}),
    ("qq", "supplement", {"private-value": "abc"}),
    ("qq", "supplement", {"auto_refresh": "true"}),
    ("qq", "supplement", {"uin": "54321"}),
    ("qq", "supplement", {"qqmusic_key": "private-value"}),
    ("qq", "replace", {"uin": "12345"}),
    ("qq", "replace", {"uin": "o000", "qqmusic_key": "private-value"}),
    ("qq", "replace", {"uin": "12345", "qqmusic_key": "private-value", "refresh_key": "secret"}),
    ("qq", "supplement", {"login_type": "256"}),
    ("qq", "supplement", {"expired_at": "-1"}),
    ("qq", "supplement", {"expired_at": "1.5"}),
    ("kugou", "supplement", {"kg_dfid": "device"}),
    ("bilibili", "supplement", {"bili_jct": "private-value"}),
    ("bilibili", "replace", {"sessdata": "private-value", "output_mode": "voice"}),
    ("163", "replace", {"MUSIC_U": "Cookie:MUSIC_U=private-value"}),
    ("163", "replace", {"MUSIC_U": "MUSIC_U=private-value"}),
    ("163", "replace", {"MUSIC_U": "private-value;__csrf=x"}),
    ("163", "replace", {"MUSIC_U": "private-value\r\nheader"}),
    ("163", "replace", {"MUSIC_U": " "}),
    ("163", "replace", {"MUSIC_U": ""}),
    ("163", "supplement", {}),
])
def test_bad_fields_do_not_change_config_or_leak_values(
    path: Path, platform: str, mode: str, fields: Dict[str, str],
) -> None:
    source = path.read_bytes()
    with pytest.raises(CredentialInputError) as exc:
        save_credentials(path, platform, mode, fields, current(path))
    assert "private-value" not in str(exc.value) and str(path) not in str(exc.value)
    assert path.read_bytes() == source
    assert list(path.parent.iterdir()) == [path]


def test_stale_or_invalid_config_not_overwritten(path: Path) -> None:
    config = current(path)
    save_credentials(path, "163", "replace", {"MUSIC_U": "other-login"}, config)
    source = path.read_bytes()
    with pytest.raises(CredentialInputError, match="变化|修改"):
        save_credentials(path, "163", "replace", {"MUSIC_U": "new"}, config)
    assert path.read_bytes() == source
    path.write_text('[qq]\nuin = "private-value', encoding="utf-8")
    with pytest.raises(CredentialInputError) as exc:
        save_credentials(path, "163", "replace", {"MUSIC_U": "new"}, config)
    assert "private-value" not in str(exc.value)
    assert path.read_text(encoding="utf-8") == '[qq]\nuin = "private-value'


def test_symlink_is_rejected_before_reading(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = current(path)
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == path)
    with pytest.raises(CredentialInputError, match="符号链接"):
        save_credentials(path, "163", "replace", {"MUSIC_U": "new"}, config)


def test_external_edit_while_saving_is_preserved(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = current(path)
    other_edit = path.read_bytes() + b"# external change\n"
    read = Path.read_bytes
    reads = 0

    def read_with_edit(self: Path) -> bytes:
        nonlocal reads
        reads += 1
        if reads == 2:
            path.write_bytes(other_edit)
        return read(self)

    monkeypatch.setattr(Path, "read_bytes", read_with_edit)
    with pytest.raises(CredentialInputError, match="变化|修改"):
        save_credentials(path, "163", "replace", {"MUSIC_U": "new"}, config)
    assert read(path) == other_edit
    assert list(path.parent.iterdir()) == [path]


def test_failed_replace_cleans_temporary_file_and_hides_errors(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original = path.read_bytes()

    def fail_replace(self: Path, target: Path) -> None:
        assert self.parent == path.parent and target == path
        raise PermissionError("private-value", str(target))

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(CredentialInputError) as exc:
        save_credentials(path, "163", "replace", {"MUSIC_U": "new"}, current(path))
    assert "private-value" not in str(exc.value) and str(path) not in str(exc.value)
    assert path.read_bytes() == original
    assert list(path.parent.iterdir()) == [path]
