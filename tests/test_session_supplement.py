"""补填同次登录信息不能把已换发的会话退回手填值。"""

from pathlib import Path
from types import SimpleNamespace
from typing import Dict
from unittest.mock import Mock

import asyncio
import time
import tomllib

import pytest

from maibot_music_test_target import plugin as plugin_module
from maibot_music_test_target.console_credentials import CredentialInputError, save_credentials
from maibot_music_test_target.credential_fields import CREDENTIAL_FIELDS
from maibot_music_test_target.credential_refresh import CredentialStore
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig


_BILI = {"SESSDATA": "initial", "bili_jct": "csrf", "ac_time_value": "token", "DedeUserID": ""}
_NEW = {"SESSDATA": "rotated", "bili_jct": "new-csrf", "ac_time_value": "new-token", "DedeUserID": "123456"}
_REQUIRED = ("SESSDATA", "bili_jct", "ac_time_value")


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        f'[plugin]\nconfig_version = "{MusicPluginConfig().plugin.config_version}"\n'
        '[bilibili]\nsessdata = "initial"\nbili_jct = "csrf"\nac_time_value = "token"\n', encoding="utf-8",
    )
    monkeypatch.setattr(plugin_module, "_CONFIG_PATH", path)
    CredentialStore(tmp_path / "bilibili-session.json", _BILI, _REQUIRED).save(_NEW, time.time())
    return path


def _plugin(path: Path) -> MusicPlugin:
    plugin = MusicPlugin()
    plugin._ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=path.parent), logger=Mock())
    plugin._plugin_config_instance = MusicPluginConfig.model_validate(tomllib.loads(path.read_text(encoding="utf-8")))
    return plugin


@pytest.mark.parametrize(("platform", "login", "issued", "extra", "expected"), [
    ("163", {"MUSIC_U": "old"}, {"MUSIC_U": "new"}, {"csrf_token": "added"}, {"__csrf": "added"}),
    ("163", {"MUSIC_U": "old"}, {"MUSIC_U": "new", "__csrf": "rotated"},
     {"csrf_token": "previous"}, {"__csrf": "rotated"}),
    ("qq", {"uin": "12345", "qqmusic_key": "old", "refresh_key": "key", "refresh_token": "token"},
     {"qqmusic_key": "new", "refresh_key": "rotated-key", "refresh_token": "rotated-token"},
     {"openid": "added", "expired_at": "500"}, {"openid": "added", "expired_at": "500"}),
    ("kugou", {"KuGoo": "old"}, {"KuGoo": "new"}, {"kg_mid": "device"}, {"kg_mid": "device"}),
    ("bilibili", {"sessdata": "initial", "bili_jct": "csrf", "ac_time_value": "token"},
     {**_NEW, "DedeUserID": ""}, {"dedeuserid": "123456"}, {"DedeUserID": "123456"}),
])
def test_supplement_merges_only_supplied_fields_and_preserves_rotation(
    tmp_path: Path, platform: str, login: Dict[str, str], issued: Dict[str, str],
    extra: Dict[str, str], expected: Dict[str, str],
) -> None:
    spec = CREDENTIAL_FIELDS[platform]
    path = tmp_path / "config.toml"
    path.write_text(f"[{spec.section}]\n" + "".join(f'{k} = "{v}"\n' for k, v in login.items()), encoding="utf-8")
    config = _plugin(path).config
    before = spec.session(config.model_dump()[spec.section])
    store = CredentialStore(tmp_path / "state.json", before, spec.required)
    rotated = {**before, **issued}
    store.save(rotated, 100)
    updated = save_credentials(path, platform, "supplement", extra, config, store)
    target = spec.session(updated[spec.section])
    after = CredentialStore(store.path, target, spec.required)
    assert after.load() == (store.validate({**rotated, **expected}), 100)
    other = {**target, spec.login_cookies[-1]: "different-login"}
    assert CredentialStore(store.path, other, spec.required).load() is None
    assert CredentialStore(store.path, {**target, next(iter(expected)): "edited"}, spec.required).load() is None


def test_supplement_keeps_binding_when_an_inflight_refresh_finishes_after_config_save(session: Path) -> None:
    path = session.parent / "bilibili-session.json"
    store = CredentialStore(path, _BILI, _REQUIRED)
    save_credentials(session, "bilibili", "supplement", {"dedeuserid": "123456"}, _plugin(session).config, store)
    # 旧 worker 退出前完成第二次换发，不能将新配置的绑定冲掉。
    next_session = {**_NEW, "SESSDATA": "next", "ac_time_value": "next-token"}
    store.save(next_session, 200)
    new_config = {**_BILI, "DedeUserID": "123456"}
    assert CredentialStore(path, new_config, _REQUIRED).load() == (next_session, 200)


def test_inflight_rotation_cannot_bind_another_account_to_supplemented_config(
    session: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    path = session.parent / "bilibili-session.json"
    store = CredentialStore(path, _BILI, _REQUIRED)
    store.save({**_NEW, "DedeUserID": ""}, 100)
    save_credentials(session, "bilibili", "supplement", {"dedeuserid": "654321"}, _plugin(session).config, store)
    store.save(_NEW, 200)
    assert CredentialStore(path, {**_BILI, "DedeUserID": "654321"}, _REQUIRED).load() is None
    assert store.load() == (_NEW, 200)
    assert "账号" in caplog.text and "123456" not in caplog.text and "654321" not in caplog.text


@pytest.mark.parametrize(("platform", "login", "changed"), [
    ("bilibili", {"sessdata": "cookie", "dedeuserid": "123456"}, {"dedeuserid": "654321"}),
    ("qq", {"uin": "123456", "qqmusic_key": "key", "openid": "original"}, {"openid": "other"}),
    ("qq", {"uin": "123456", "qqmusic_key": "key", "unionid": "original"}, {"unionid": "other"}),
])
def test_supplement_cannot_change_known_identity_without_refresh_worker(
    tmp_path: Path, platform: str, login: Dict[str, str], changed: Dict[str, str],
) -> None:
    path = tmp_path / "config.toml"
    content = f"[{platform}]\n" + "".join(f'{k} = "{v}"\n' for k, v in login.items())
    path.write_text(content, encoding="utf-8")
    with pytest.raises(CredentialInputError, match="账号"):
        save_credentials(path, platform, "supplement", changed, _plugin(path).config)
    assert path.read_text(encoding="utf-8") == content


def test_failed_config_write_leaves_only_previous_session_binding(
    session: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = CredentialStore(session.parent / "bilibili-session.json", _BILI, _REQUIRED)
    previous = store.load()
    replace = Path.replace

    def reject_config(path: Path, target: Path) -> Path:
        if target == session:
            raise PermissionError("private-value")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", reject_config)
    with pytest.raises(CredentialInputError, match="读写"):
        save_credentials(session, "bilibili", "supplement", {"dedeuserid": "123456"}, _plugin(session).config, store)
    assert store.load() == previous
    assert CredentialStore(store.path, {**_BILI, "DedeUserID": "123456"}, _REQUIRED).load() is None
    assert _plugin(session).config.bilibili.dedeuserid == ""


def test_replace_does_not_authorize_reuse_of_rotated_session(session: Path) -> None:
    path = session.parent / "bilibili-session.json"
    store = CredentialStore(path, _BILI, _REQUIRED)
    new = {"sessdata": "other-login", "bili_jct": "other-csrf", "ac_time_value": "other-token"}
    updated = save_credentials(session, "bilibili", "replace", new, _plugin(session).config, store)
    values = CREDENTIAL_FIELDS["bilibili"].session(updated["bilibili"])
    assert CredentialStore(path, values, _REQUIRED).load() is None


@pytest.mark.asyncio
async def test_supplement_preserves_rotated_session_after_reload_and_restart(
    session: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = _plugin(session)
    written = asyncio.Event()
    loop = asyncio.get_running_loop()
    save = plugin_module.save_credentials

    def notify(*args: object) -> Dict[str, object]:
        result = save(*args)
        loop.call_soon_threadsafe(written.set)
        return result

    monkeypatch.setattr(plugin_module, "save_credentials", notify)
    await plugin.on_load()
    try:
        assert plugin._api.refresh_status("bilibili")["state"] == "scheduled"
        task = asyncio.create_task(plugin.music_console_save_credentials(
            "bilibili", "supplement", {"dedeuserid": "123456"}, plugin._config_revision,
        ))
        try:
            await asyncio.wait_for(written.wait(), 2)
            data = tomllib.loads(session.read_text(encoding="utf-8"))
            assert data["bilibili"]["dedeuserid"] == "123456"
            assert "rotated" not in str(data) and "new-token" not in str(data)
            state = CredentialStore(session.parent / "bilibili-session.json", {**_BILI, "DedeUserID": "123456"}, _REQUIRED)
            restored = state.load()
            assert restored is not None and restored[0] == _NEW
            plugin.set_plugin_config(data)
            await plugin.on_config_update("self", data, "test")
            result = await task
            assert result["saved"] and "已保存并加载" in result["message"]
            assert plugin._api.refresh_status("bilibili")["state"] == "scheduled"
            assert plugin._api._public_sources._bilibili_client.headers["Cookie"] == "SESSDATA=rotated"
            assert CredentialStore(state.path, _BILI, _REQUIRED).load() is None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    finally:
        await plugin.on_unload()

    restarted = _plugin(session)
    await restarted.on_load()
    try:
        assert restarted._api.refresh_status("bilibili")["state"] == "scheduled"
        assert restarted._api._public_sources._bilibili_client.headers["Cookie"] == "SESSDATA=rotated"
    finally:
        await restarted.on_unload()


@pytest.mark.asyncio
async def test_supplement_rejects_different_bilibili_account_without_writing(
    session: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plugin_module, "_CONFIG_APPLY_WAIT_SECONDS", 0.01)
    plugin = _plugin(session)
    await plugin.on_load()
    try:
        before = session.read_bytes()
        result = await plugin.music_console_save_credentials(
            "bilibili", "supplement", {"dedeuserid": "654321"}, plugin._config_revision,
        )
        assert not result["saved"] and "账号" in result["message"]
        assert "123456" not in str(result) and "654321" not in str(result)
        assert session.read_bytes() == before
        assert plugin._api.refresh_status("bilibili")["state"] == "scheduled"
    finally:
        await plugin.on_unload()
