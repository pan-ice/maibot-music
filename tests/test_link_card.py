from __future__ import annotations

from types import SimpleNamespace
from typing import List
from unittest.mock import AsyncMock, Mock

import json

import httpx
import pytest

from maibot_music_test_target.music_api import MusicSearchClient
from maibot_music_test_target.music_models import SongInfo
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig


def _link_card_plugin() -> MusicPlugin:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig()
    plugin._plugin_config_instance.music.play_mode = "link_card"
    plugin._ctx = SimpleNamespace(
        send=SimpleNamespace(custom=AsyncMock(), text=AsyncMock()),
        logger=Mock(),
    )
    return plugin


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "song_id", "jump_url", "private"), [
    ("qq", "QQ123", "https://y.qq.com/n/ryqq/songDetail/QQ123", False),
    ("163", "123", "https://music.163.com/song?id=123", True),
    ("qishui", "123", "https://www.qishui.com/share/track?track_id=123", False),
    ("bilibili", "BV1GJ411x7h7:2", "https://www.bilibili.com/video/BV1GJ411x7h7/?p=2", True),
    ("kugou", "mixsong:track1", "https://www.kugou.com/mixsong/track1.html", False),
])
async def test_link_card_posts_onebot_json(platform: str, song_id: str, jump_url: str, private: bool) -> None:
    plugin = _link_card_plugin()
    target_key = "user_id" if private else "group_id"
    plugin._qq_direct_targets["stream"] = {target_key: "12345"}
    requests: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"message_id": 1}})

    api = object.__new__(MusicSearchClient)
    api.qq_music_card = AsyncMock()
    api.get_song_url = AsyncMock()
    plugin._api = api
    song = SongInfo(song_id, '歌曲 ["示例"]', "歌手", "专辑", platform, album_mid="album123")

    async with httpx.AsyncClient(base_url="http://onebot.test", transport=httpx.MockTransport(handler)) as client:
        api._napcat_client = client
        assert await plugin._send_song(song, "stream")

    request, = requests
    assert request.url.path == ("/send_private_msg" if private else "/send_group_msg")
    body = json.loads(request.content)
    assert body[target_key] == 12345
    segment, = body["message"]
    assert segment["type"] == "json"
    card = json.loads(segment["data"]["data"])
    assert card["app"] == "com.tencent.structmsg"
    assert card["view"] == "news"
    assert card["meta"] == {
        "news": {
            "title": song.name,
            "desc": "歌手 · 专辑",
            "jumpUrl": jump_url,
            "preview": (
                "https://y.qq.com/music/photo_new/T002R300x300M000album123.jpg?max_age=2592000"
                if platform == "qq" else ""
            ),
        },
    }
    api.qq_music_card.assert_not_awaited()
    api.get_song_url.assert_not_awaited()
    plugin.ctx.send.custom.assert_not_awaited()
    plugin.ctx.send.text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", [True, False])
async def test_link_card_tool_reports_send_result_without_retrying(sent: bool) -> None:
    plugin = _link_card_plugin()
    plugin._qq_direct_targets["stream"] = {"group_id": "12345"}
    song = SongInfo("QQ123", "晴天", "", "", "qq")
    api = SimpleNamespace(
        search=AsyncMock(return_value=[song, song]),
        napcat_send_message=AsyncMock(return_value=(sent, {})),
    )
    plugin._api = api

    result = await plugin.handle_search_music(query="晴天", platform="qq", stream_id="stream")

    assert ("已发送QQ音乐图文跳转卡" if sent else "未能发送QQ音乐图文跳转卡") in result["content"]
    assert "已播放" not in result["content"]
    api.napcat_send_message.assert_awaited_once()
    plugin.ctx.send.text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("song_id", "reason"), [
    ("QQ123", "没有找到当前会话的 QQ 目标"),
    ("QQ123?jump=https://example.test", "原站歌曲标识无效"),
])
async def test_link_card_reports_missing_target_or_invalid_song(song_id: str, reason: str) -> None:
    plugin = _link_card_plugin()
    api = SimpleNamespace(napcat_send_message=AsyncMock())
    plugin._api = api

    assert not await plugin._send_song(SongInfo(song_id, "歌曲", "", "", "qq"), "stream")

    api.napcat_send_message.assert_not_awaited()
    plugin.ctx.send.text.assert_awaited_once()
    assert reason in plugin.ctx.send.text.await_args.args[0]
