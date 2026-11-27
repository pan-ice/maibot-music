from __future__ import annotations

from types import SimpleNamespace
from typing import Dict, List, Tuple
from unittest.mock import AsyncMock, Mock

import json

import pytest

from maibot_music_test_target.music_models import SongInfo
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig

_SONGS = (
    SongInfo("1", "翻唱版", "Radiohead Tribute", "", "163"),
    SongInfo("2", "合唱版", "客串, Radiohead", "", "163"),
    SongInfo("3", "其他版本", "其他歌手", "", "163"),
    SongInfo("4", "独唱版", "林俊杰", "", "163"),
)


@pytest.fixture
def music_plugin() -> MusicPlugin:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig()
    plugin._ctx = SimpleNamespace(
        send=SimpleNamespace(text=AsyncMock(return_value=True)),
        llm=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "response": "2"})),
        logger=Mock(),
    )
    plugin._api = SimpleNamespace(search=AsyncMock(return_value=list(_SONGS)))
    plugin._send_song = AsyncMock(return_value=True)
    return plugin


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preferred_artists", "expected_indices"),
    [
        ([], (0, 1, 2, 3)),
        (["未命中歌手", "  "], (0, 1, 2, 3)),
        (["林俊杰", " radiohead "], (1, 3, 0, 2)),
    ],
)
async def test_music_command_ranks_list_and_selects_by_rank(
    music_plugin: MusicPlugin, preferred_artists: List[str], expected_indices: Tuple[int, ...],
) -> None:
    music_plugin.config.music.preferred_artists = preferred_artists
    expected = [_SONGS[index] for index in expected_indices]

    assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 测试歌曲"))[0]
    music_plugin._api.search.assert_awaited_once_with("测试歌曲", "163", limit=5)
    text = music_plugin.ctx.send.text.await_args.args[0]
    assert text.splitlines()[1:-1] == [f"  {index}. {song.display()}" for index, song in enumerate(expected, 1)]
    music_plugin._send_song.assert_not_awaited()
    music_plugin.ctx.llm.generate.assert_not_awaited()

    assert (await music_plugin.handle_select_command(stream_id="stream", text="/选歌 1"))[0]
    music_plugin._send_song.assert_awaited_once_with(expected[0], "stream")


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tool", [False, True], ids=["command", "tool"])
async def test_music_auto_selection_tries_preferred_artist_first(music_plugin: MusicPlugin, use_tool: bool) -> None:
    music_plugin.config.music.preferred_artists = ["Radiohead"]
    music_plugin.config.music.auto_select_first = True
    music_plugin.config.music.llm_select_song = True

    if use_tool:
        result = await music_plugin.handle_search_music(query="测试歌曲", stream_id="stream")
        assert result["content"] == f"已播放: {_SONGS[1].display()}"
        music_plugin._send_song.assert_awaited_once_with(_SONGS[1], "stream", silent=True)
    else:
        assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 测试歌曲"))[0]
        music_plugin._send_song.assert_awaited_once_with(_SONGS[1], "stream")

    music_plugin.ctx.send.text.assert_not_awaited()
    music_plugin.ctx.llm.generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tool", [False, True], ids=["command", "tool"])
async def test_llm_can_select_a_song_other_than_the_first(music_plugin: MusicPlugin, use_tool: bool) -> None:
    music_plugin.config.music.preferred_artists = ["Radiohead"]
    music_plugin.config.music.llm_select_song = True
    query = "翻唱版 Radiohead Tribute"

    if use_tool:
        result = await music_plugin.handle_search_music(query=query, stream_id="stream")
        assert result["content"] == f"已播放: {_SONGS[0].display()}"
        music_plugin._send_song.assert_awaited_once_with(_SONGS[0], "stream", silent=True)
    else:
        assert (await music_plugin.handle_music_command(stream_id="stream", text=f"/点歌 {query}"))[0]
        music_plugin._send_song.assert_awaited_once_with(_SONGS[0], "stream")

    music_plugin.ctx.send.text.assert_not_awaited()
    music_plugin.ctx.llm.generate.assert_awaited_once()
    prompt = music_plugin.ctx.llm.generate.await_args.args[0]
    payload = json.loads(prompt[1]["content"])
    assert payload["query"] == query
    assert [row["title"] for row in payload["candidates"]] == [_SONGS[index].name for index in (1, 0, 2, 3)]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tool", [False, True], ids=["command", "tool"])
@pytest.mark.parametrize(
    ("response", "message"),
    [
        ({"success": True, "response": "0"}, "无法从候选中选出"),
        ({"success": True, "response": "5"}, "无效的歌曲编号"),
        ({"success": True, "response": "我选 2"}, "无效的歌曲编号"),
        ({"success": False, "error": "model unavailable"}, "LLM 选歌请求失败"),
        (TimeoutError("model request timed out"), "LLM 选歌请求失败"),
    ],
    ids=["no-match", "out-of-range", "not-an-index", "model-error", "timeout"],
)
async def test_llm_selection_failure_does_not_play_another_song(
    music_plugin: MusicPlugin, use_tool: bool, response: Dict[str, bool | str] | Exception, message: str,
) -> None:
    music_plugin.config.music.llm_select_song = True
    if isinstance(response, Exception):
        music_plugin.ctx.llm.generate.side_effect = response
    else:
        music_plugin.ctx.llm.generate.return_value = response

    if use_tool:
        result = await music_plugin.handle_search_music(query="测试歌曲", stream_id="stream")
        assert message in result["content"]
    else:
        success, reason, _handled = await music_plugin.handle_music_command(stream_id="stream", text="/点歌 测试歌曲")
        assert not success
        assert message in reason
        music_plugin.ctx.send.text.assert_awaited_once_with(reason, "stream")

    music_plugin._send_song.assert_not_awaited()
    music_plugin._api.search.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tool", [False, True], ids=["command", "tool"])
async def test_single_search_result_does_not_use_llm(music_plugin: MusicPlugin, use_tool: bool) -> None:
    music_plugin.config.music.llm_select_song = True
    music_plugin._api.search.return_value = [_SONGS[0]]

    if use_tool:
        result = await music_plugin.handle_search_music(query="测试歌曲", stream_id="stream")
        assert result["content"] == f"已播放: {_SONGS[0].display()}"
        music_plugin._send_song.assert_awaited_once_with(_SONGS[0], "stream", silent=True)
    else:
        assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 测试歌曲"))[0]
        music_plugin._send_song.assert_awaited_once_with(_SONGS[0], "stream")

    music_plugin.ctx.llm.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_llm_tool_does_not_retry_other_songs_when_selected_song_fails(music_plugin: MusicPlugin) -> None:
    music_plugin.config.music.llm_select_song = True
    music_plugin._send_song.return_value = False

    result = await music_plugin.handle_search_music(query="测试歌曲", stream_id="stream")

    assert f"选中了「{_SONGS[1].display()}」，但发送失败" in result["content"]
    music_plugin._send_song.assert_awaited_once_with(_SONGS[1], "stream", silent=True)
    music_plugin._api.search.assert_awaited_once()
