from __future__ import annotations

from types import SimpleNamespace
from typing import Dict, List, Literal, Tuple
from unittest.mock import AsyncMock, Mock, call

import asyncio
import json

import pytest

from maibot_music_test_target.artist_matching import ArtistMatch, match_artist, match_credits
from maibot_music_test_target.music_models import (
    AlbumOwnership, BilibiliAccessError, MusicAPIResponseError, MusicPlatformUnavailable, SongInfo, normalized_song_text,
)
from maibot_music_test_target.plugin import MusicPlugin, MusicPluginConfig
from maibot_music_test_target.song_ranking import SongSortStrategy

_SONGS = (
    SongInfo("1", "翻唱版", "Radiohead Tribute", "", "163"),
    SongInfo("2", "合唱版", "客串, Radiohead", "", "163"),
    SongInfo("3", "其他版本", "其他歌手", "", "163"),
    SongInfo("4", "独唱版", "林俊杰", "", "163"),
)
_VERSION_SONGS = (
    SongInfo("cover", "【翻唱】晴天", "翻唱歌手", "翻唱专辑", "163"),
    SongInfo("unmarked", "晴天", "未知歌手", "", "163"),
    SongInfo("album", "晴天", "发行歌手", "正式专辑", "163"),
    SongInfo("original", "晴天 - （原唱）", "原唱歌手", "", "163"),
    SongInfo("original_album", "晴天 - Original Version", "原唱歌手", "原版专辑", "163"),
)
_VERSION_ALBUM_OWNERSHIP = {
    "cover": AlbumOwnership.UNOWNED, "album": AlbumOwnership.OWNED, "original_album": AlbumOwnership.OWNED,
}


@pytest.fixture
def music_plugin() -> MusicPlugin:
    plugin = MusicPlugin()
    plugin._plugin_config_instance = MusicPluginConfig.model_validate({
        "music": {"platform_priority": ["163"]},
        "netease": {"MUSIC_U": "expired-netease-test-cookie"},
        "qq": {"uin": "10001", "qqmusic_key": "expired-qq-test-cookie"},
    })
    plugin._ctx = SimpleNamespace(
        send=SimpleNamespace(text=AsyncMock(return_value=True)),
        llm=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "response": "2"})),
        logger=Mock(),
    )
    plugin._api = SimpleNamespace(
        search=AsyncMock(return_value=list(_SONGS)), get_album_ownership=AsyncMock(return_value={}),
        get_bilibili_denied_ids=AsyncMock(return_value=set()),
    )
    plugin._send_song = AsyncMock(return_value=True)
    return plugin


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", [False, "cancel", True])
async def test_choice_uses_last_delivered_list_without_blocking_other_chats(
    music_plugin: MusicPlugin, delivery: bool | str,
) -> None:
    previous, replacement = list(_SONGS[:2]), list(_SONGS[2:])
    music_plugin._api.search.side_effect = [previous, replacement, previous]
    assert (await music_plugin.handle_music_command(stream_id="one", text="/点歌 A"))[0]
    entered, release = asyncio.Event(), asyncio.Event()

    async def send_list(text: str, stream_id: str) -> bool:
        if stream_id == "one":
            entered.set()
            await release.wait()
        return bool(delivery) if stream_id == "one" else True

    music_plugin.ctx.send.text.side_effect = send_list
    listing = asyncio.create_task(music_plugin.handle_music_command(stream_id="one", text="/点歌 B"))
    await asyncio.wait_for(entered.wait(), 2)
    selection = asyncio.create_task(music_plugin.handle_select_command(stream_id="one", text="/选歌 1"))
    try:
        assert (await asyncio.wait_for(music_plugin.handle_music_command(stream_id="two", text="/点歌 A"), 2))[0]
        await asyncio.sleep(0)
        assert not selection.done()
        if delivery == "cancel":
            listing.cancel()
    finally:
        release.set()
        result, selected = await asyncio.gather(listing, selection, return_exceptions=True)
    if delivery == "cancel":
        assert isinstance(result, asyncio.CancelledError)
    else:
        assert result[0] is delivery
    assert selected[0]
    expected = replacement if delivery is True else previous
    music_plugin._send_song.assert_awaited_once_with(expected[0], "one", silent=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("names", [("未知歌手",), ("Unknown Artist",), ("甲", "Unknown Artist")])
async def test_placeholder_artist_cannot_authorize_a_replacement(music_plugin: MusicPlugin, names: Tuple[str, ...]) -> None:
    selected = SongInfo("1", "同名", "、".join(names), "", "163", artist_names=names)
    alternate = SongInfo("2", selected.name, selected.artists, "", "163")
    music_plugin._api.search.return_value = [selected, alternate]
    music_plugin._send_song.side_effect = [False, True]
    response = await music_plugin.handle_search_music(query=selected.name, stream_id="one")
    assert "未能发送" in response["content"]
    music_plugin._send_song.assert_awaited_once_with(selected, "one", silent=True)
    music_plugin._api.search.assert_awaited_once()
    assert alternate.work_key() is None and selected.work_key() is None


@pytest.mark.asyncio
async def test_source_switch_widens_title_on_original_platform_and_ranks_owned_album(music_plugin: MusicPlugin) -> None:
    music = music_plugin.config.music
    music.platform_priority = ["163", "qq"]
    music.search_limit, music.search_sort_strategy = 1, "album"
    first, unknown, unowned, owned = [SongInfo(key, "同名", "歌手", key, "163") for key in ("first", "unknown", "unowned", "owned")]
    music_plugin._api.search.side_effect = [[first], [first], [unknown, unowned, owned, first]]
    music_plugin._api.get_album_ownership.return_value = {"owned": AlbumOwnership.OWNED, "unowned": AlbumOwnership.UNOWNED}
    music_plugin._send_song.side_effect = [False, True]
    response = await music_plugin.handle_search_music(query="同名", stream_id="one")
    assert response["content"] == f"已发送网易云音乐可播卡：{owned.display()}"
    assert music_plugin._api.search.await_args_list == [
        call("同名", "163", limit=1), call("同名 歌手", "163", limit=5), call("同名", "163", limit=5),
    ]
    assert music_plugin._send_song.await_args_list == [call(first, "one", silent=True), call(owned, "one", silent=True)]


@pytest.mark.asyncio
async def test_single_word_original_suffix_respects_the_word_boundary(music_plugin: MusicPlugin) -> None:
    music_plugin.config.music.search_sort_strategy = "original"
    cover, original, other = [SongInfo(str(index), title, "歌手", "", "163") for index, title in enumerate(
        ("晴天 (Cover)", "晴天 Original", "晴天Original"),
    )]
    music_plugin._api.search.return_value = [other, cover, original]
    await music_plugin.handle_search_music(query="晴天", stream_id="one")
    music_plugin._send_song.assert_awaited_once_with(original, "one", silent=True)


@pytest.mark.asyncio
async def test_host_chat_platform_is_not_a_music_platform_request(music_plugin: MusicPlugin) -> None:
    await music_plugin.handle_search_music(query="晴天", platform="qq", chat_id="one", stream_id="one")
    music_plugin._api.search.assert_awaited_once_with("晴天", "163", limit=5)


@pytest.mark.asyncio
async def test_explicit_full_title_is_not_shortened_to_a_version_hint(music_plugin: MusicPlugin) -> None:
    music_plugin.config.music.search_sort_strategy = "original"
    shorter, requested = [SongInfo(title, title, "artist", "", "163") for title in ("Long", "Long Live")]
    music_plugin._api.search.return_value = [shorter, requested]
    await music_plugin.handle_search_music(query="Long Live", stream_id="one")
    music_plugin._send_song.assert_awaited_once_with(requested, "one", silent=True)


@pytest.mark.asyncio
async def test_album_replacement_uses_evidence_from_both_platform_queries(music_plugin: MusicPlugin) -> None:
    music_plugin.config.music.search_sort_strategy = "album"
    first, unknown, unowned, owned = [SongInfo(key, "同名", "歌手", key, "163") for key in ("首选", "未知", "未购", "已购")]
    music_plugin._api.search.side_effect = [[first, unowned], [first, unknown], [unowned, owned]]
    music_plugin._api.get_album_ownership.side_effect = [{}, {}, {unowned.song_id: AlbumOwnership.UNOWNED,
                                                                owned.song_id: AlbumOwnership.OWNED}]
    music_plugin._send_song.side_effect = [False, False, True]
    await music_plugin.handle_search_music(query="关键词", stream_id="one")
    assert music_plugin._send_song.await_args_list == [call(song, "one", silent=True) for song in (first, owned, unknown)]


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
    music_plugin._send_song.assert_awaited_once_with(expected[0], "stream", silent=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("strategy", "expected_indices"), [
    ("default", (0, 1, 2, 3, 4)),
    ("original", (3, 4, 1, 2, 0)),
    ("album", (2, 4, 1, 3)),
    ("original_album", (4, 3, 2, 1)),
])
async def test_music_command_ranks_versions_within_the_first_platform(
    music_plugin: MusicPlugin, strategy: SongSortStrategy, expected_indices: Tuple[int, ...],
) -> None:
    music_plugin.config.music.search_sort_strategy = strategy
    music_plugin.config.music.platform_priority = ["163", "qq"]
    music_plugin._api.search.return_value = list(_VERSION_SONGS)
    music_plugin._api.get_album_ownership.return_value = _VERSION_ALBUM_OWNERSHIP
    expected = [_VERSION_SONGS[index] for index in expected_indices]

    assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 晴天"))[0]
    music_plugin._api.search.assert_awaited_once_with("晴天", "163", limit=5)
    text = music_plugin.ctx.send.text.await_args.args[0]
    assert text.splitlines()[1:-1] == [f"  {index}. {song.display()}" for index, song in enumerate(expected, 1)]
    if strategy in {"album", "original_album"}:
        music_plugin._api.get_album_ownership.assert_awaited_once_with("163", list(_VERSION_SONGS))
    else:
        music_plugin._api.get_album_ownership.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "selected_id"), [
    ("晴天", "original"),
    ("晴天 翻唱歌手", "cover"),
    ("晴天《翻唱专辑》", "cover"),
    ("晴天Cover", "cover"),
    ("晴天 现场版", "live"),
])
async def test_explicit_song_request_takes_priority_over_version_sorting(
    music_plugin: MusicPlugin, query: str, selected_id: str,
) -> None:
    music_plugin.config.music.search_sort_strategy = "original_album"
    songs = [
        SongInfo("unrelated", "晴天以后（原唱）", "其他歌手", "其他专辑", "163"),
        SongInfo("live", "晴天现场版", "原唱歌手", "现场专辑", "163"),
        *_VERSION_SONGS[:2],
        _VERSION_SONGS[3],
    ]
    music_plugin._api.search.return_value = songs

    await music_plugin.handle_search_music(query=query, stream_id="stream")

    selected = next(song for song in songs if song.song_id == selected_id)
    music_plugin._send_song.assert_awaited_once_with(selected, "stream", silent=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_select_first", [True, False], ids=["auto-first", "llm"])
async def test_tool_uses_version_strategy_before_artist_preferences(
    music_plugin: MusicPlugin, auto_select_first: bool,
) -> None:
    music = music_plugin.config.music
    music.search_sort_strategy = "original_album"
    music.preferred_artists = ["翻唱歌手"]
    music.auto_select_first = auto_select_first
    music.llm_select_song = True
    music_plugin._api.search.return_value = list(_VERSION_SONGS)
    music_plugin._api.get_album_ownership.return_value = _VERSION_ALBUM_OWNERSHIP
    music_plugin.ctx.llm.generate.return_value = {"success": True, "response": "1"}

    await music_plugin.handle_search_music(query="晴天", stream_id="stream")

    music_plugin._send_song.assert_awaited_once_with(_VERSION_SONGS[4], "stream", silent=True)
    if auto_select_first:
        music_plugin.ctx.llm.generate.assert_not_awaited()
    else:
        prompt = music_plugin.ctx.llm.generate.await_args.args[0]
        candidates = json.loads(prompt[1]["content"])["candidates"]
        assert candidates[0]["album"] == _VERSION_SONGS[4].album
        assert _VERSION_SONGS[0].album not in [candidate["album"] for candidate in candidates]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_other_platform", [False, True])
async def test_unowned_paid_album_is_hidden_even_for_an_explicit_album_request(
    music_plugin: MusicPlugin, use_other_platform: bool,
) -> None:
    music_plugin.config.music.search_sort_strategy = "album"
    music_plugin.config.music.platform_priority = ["163", "qq"] if use_other_platform else ["163"]
    unowned = _VERSION_SONGS[0]
    alternative = SongInfo("1", "晴天", "翻唱歌手", "数字专辑", "qq")
    music_plugin._api.search.side_effect = [[unowned], [alternative]]
    music_plugin._api.get_album_ownership.side_effect = [{unowned.song_id: AlbumOwnership.UNOWNED}, {}]
    query = f"晴天《{unowned.album}》"

    result = await music_plugin.handle_search_music(query=query, stream_id="stream")

    if use_other_platform:
        assert music_plugin._api.search.await_args_list == [call(query, "163", limit=5), call(query, "qq", limit=5)]
        music_plugin._send_song.assert_awaited_once_with(alternative, "stream", silent=True)
    else:
        assert "当前账号未购买的数字专辑" in result["content"]
        music_plugin._api.search.assert_awaited_once_with(query, "163", limit=5)
        music_plugin._send_song.assert_not_awaited()


@pytest.mark.asyncio
async def test_source_switch_skips_unowned_album_and_keeps_searching_the_same_work(music_plugin: MusicPlugin) -> None:
    music_plugin.config.music.search_sort_strategy = "album"
    music_plugin.config.music.platform_priority = ["163", "qq"]
    selected = SongInfo("1", "晴天", "歌手", "", "163")
    unowned = SongInfo("2", selected.name, selected.artists, "未购专辑", "qq")
    alternate = SongInfo("3", selected.name, selected.artists, "已购专辑", "qq")
    music_plugin._api.search.side_effect = [[selected], [selected], [unowned], [alternate]]
    music_plugin._api.get_album_ownership.side_effect = [
        {}, {}, {unowned.song_id: AlbumOwnership.UNOWNED}, {alternate.song_id: AlbumOwnership.OWNED},
    ]
    music_plugin._send_song.side_effect = [False, True]

    await music_plugin.handle_search_music(query=selected.name, stream_id="stream")

    exact_query = f"{selected.name} {selected.artists}"
    assert music_plugin._api.search.await_args_list == [
        call(selected.name, "163", limit=5), call(exact_query, "163", limit=5),
        call(exact_query, "qq", limit=5), call(selected.name, "qq", limit=5),
    ]
    assert music_plugin._send_song.await_args_list == [
        call(selected, "stream", silent=True), call(alternate, "stream", silent=True),
    ]


def test_song_sort_strategy_is_a_localized_webui_select() -> None:
    plugin = MusicPlugin()
    schema = plugin.get_webui_config_schema()["sections"]["music"]["fields"]["search_sort_strategy"]

    assert schema["label"] == "点歌排序策略"
    assert schema["type"] == "select" and schema["choices"] == ["default", "original", "album", "original_album"]
    assert schema["i18n"]["zh-CN"]["choice:original"] == "原唱优先"
    assert schema["i18n"]["zh-CN"]["choice:album"] == "已购专辑优先"


@pytest.mark.asyncio
@pytest.mark.parametrize(("output_mode", "play_mode", "filter_results"), [
    ("voice", "card", True), ("video", "card", True), ("inherit", "voice", True),
    ("file", "card", True), ("inherit", "file", True), ("inherit", "card", False),
])
async def test_bilibili_permission_filter_only_applies_to_media_candidates(
    music_plugin: MusicPlugin,
    output_mode: Literal["voice", "video", "file", "inherit"],
    play_mode: Literal["voice", "card", "file"],
    filter_results: bool,
) -> None:
    music_plugin.config.bilibili.output_mode = output_mode
    music_plugin.config.music.play_mode = play_mode
    songs = [
        SongInfo("av1", "充电专属候选", "", "", "bilibili"),
        SongInfo("av2", "公开候选", "", "", "bilibili"),
        SongInfo("av3", "权限未知候选", "", "", "bilibili"),
    ]
    music_plugin._api.search.return_value = songs
    music_plugin._api.get_bilibili_denied_ids.return_value = {"av1"}

    assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 B站 歌曲"))[0]

    text = music_plugin.ctx.send.text.await_args.args[0]
    assert "公开候选" in text and "权限未知候选" in text
    assert ("充电专属候选" in text) is not filter_results
    if filter_results:
        music_plugin._api.get_bilibili_denied_ids.assert_awaited_once_with(songs)
    else:
        music_plugin._api.get_bilibili_denied_ids.assert_not_awaited()


@pytest.mark.asyncio
async def test_bilibili_fully_denied_search_continues_to_the_next_enabled_platform(music_plugin: MusicPlugin) -> None:
    music_plugin.config.bilibili.output_mode = "video"
    music_plugin.config.music.platform_priority = ["bilibili", "163"]
    blocked = SongInfo("av1", "充电专属", "", "", "bilibili")
    alternative = _SONGS[0]
    music_plugin._api.search.side_effect = [[blocked], [alternative]]
    music_plugin._api.get_bilibili_denied_ids.return_value = {blocked.song_id}

    await music_plugin.handle_search_music(query="歌曲", stream_id="stream")

    assert music_plugin._api.search.await_args_list == [call("歌曲", "bilibili", limit=5), call("歌曲", "163", limit=5)]
    music_plugin._send_song.assert_awaited_once_with(alternative, "stream", silent=True)


@pytest.mark.asyncio
async def test_kugou_album_sort_keeps_songs_when_ownership_is_unknown(music_plugin: MusicPlugin) -> None:
    music_plugin.config.music.search_sort_strategy = "album"
    priced = SongInfo("1", "歌曲", "歌手", "付费专辑", "kugou", album_id="42", priced_album=True)
    other = SongInfo("2", "歌曲", "歌手", "另一张专辑", "kugou")
    music_plugin._api.search.return_value = [priced, other]
    music_plugin._api.get_album_ownership.return_value = {}

    assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 酷狗 歌曲"))[0]

    text = music_plugin.ctx.send.text.await_args.args[0]
    assert text.splitlines()[1:-1] == [f"  1. {priced.display()}", f"  2. {other.display()}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tool", [False, True], ids=["command", "tool"])
async def test_music_auto_selection_tries_preferred_artist_first(music_plugin: MusicPlugin, use_tool: bool) -> None:
    music_plugin.config.music.preferred_artists = ["Radiohead"]
    music_plugin.config.music.auto_select_first = True
    music_plugin.config.music.llm_select_song = True

    if use_tool:
        result = await music_plugin.handle_search_music(query="测试歌曲", stream_id="stream")
        assert result["content"] == f"已发送网易云音乐可播卡：{_SONGS[1].display()}"
        music_plugin._send_song.assert_awaited_once_with(_SONGS[1], "stream", silent=True)
    else:
        assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 测试歌曲"))[0]
        music_plugin._send_song.assert_awaited_once_with(_SONGS[1], "stream", silent=True)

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
        assert result["content"] == f"已发送网易云音乐可播卡：{_SONGS[0].display()}"
        music_plugin._send_song.assert_awaited_once_with(_SONGS[0], "stream", silent=True)
    else:
        assert (await music_plugin.handle_music_command(stream_id="stream", text=f"/点歌 {query}"))[0]
        music_plugin._send_song.assert_awaited_once_with(_SONGS[0], "stream", silent=True)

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
        assert result["content"] == f"已发送网易云音乐可播卡：{_SONGS[0].display()}"
        music_plugin._send_song.assert_awaited_once_with(_SONGS[0], "stream", silent=True)
    else:
        assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 测试歌曲"))[0]
        music_plugin._send_song.assert_awaited_once_with(_SONGS[0], "stream", silent=True)

    music_plugin.ctx.llm.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_llm_tool_does_not_retry_other_songs_when_selected_song_fails(music_plugin: MusicPlugin) -> None:
    music_plugin.config.music.llm_select_song = True
    music_plugin._send_song.return_value = False

    result = await music_plugin.handle_search_music(query="测试歌曲", stream_id="stream")

    assert f"已找到「{_SONGS[1].display()}」，但未能发送" in result["content"]
    music_plugin._send_song.assert_awaited_once_with(_SONGS[1], "stream", silent=True)
    assert music_plugin._api.search.await_args_list == [
        call("测试歌曲", "163", limit=5), call(f"{_SONGS[1].name} {_SONGS[1].artists}", "163", limit=5),
        call(_SONGS[1].name, "163", limit=5),
    ]


def test_priority_schema_offers_all_platforms_without_network_or_implicit_enrollment() -> None:
    plugin = MusicPlugin()
    plugin._get_api = Mock(side_effect=AssertionError("配置检查不应联网"))
    config = plugin.build_default_config()
    config["music"] = {"default_platform": "qq"}
    config["plugin"]["config_version"] = "1.11.0"
    config["qishui"] = {"search_api_key": "other-token"}
    config["napcat"]["http_token"] = "other-token"

    for music_u, uin, key, kugou_login, sessdata in [
        ("", "", "", "", ""),
        ("  ", "10001", "", "  ", "  "),
        ("expired", "", "key-only", "", ""),
        ("expired", "10001", "expired", "expired", "SESSDATA=expired%2Cvalue"),
    ]:
        config["netease"] = {"MUSIC_U": music_u}
        config["qq"] = {"uin": uin, "qqmusic_key": key}
        config["kugou"] = {"KuGoo": kugou_login, "kg_mid": "device-only", "kg_dfid": "device-only"}
        config["bilibili"] = {"sessdata": sessdata}
        normalized, _ = plugin.normalize_plugin_config(config)
        assert normalized["music"]["platform_priority"] == []
        assert "default_platform" not in normalized["music"]
        assert "qishui" not in normalized
        sections = plugin.get_webui_config_schema()["sections"]
        field = sections["music"]["fields"]["platform_priority"]
        assert field["type"] == "select" and field["multiple"]
        assert field["choices"] == ["163", "qq", "kugou", "bilibili"]
        assert not field.get("disabled")

    assert list(sections) == sorted(sections, key=lambda name: sections[name]["order"]) == [
        "plugin", "music", "netease", "qq", "kugou", "bilibili", "napcat",
    ]
    assert field["i18n"]["zh-CN"]["choice:qq"] == "QQ 音乐"
    assert field["i18n"]["zh-CN"]["choice:kugou"] == "酷狗音乐"
    assert field["i18n"]["zh-CN"]["choice:bilibili"] == "B 站"
    assert sections["bilibili"]["fields"]["sessdata"]["input_type"] == "password"
    config["music"] = {"platform_priority": ["bilibili", "kugou", "qq", "163"]}
    plugin.set_plugin_config(config)
    assert plugin.config.music.platform_priority == ["bilibili", "kugou", "qq", "163"]
    assert plugin.config.bilibili.sessdata == "expired%2Cvalue"
    plugin._get_api.assert_not_called()


@pytest.mark.parametrize(("credentials", "expected_login"), [
    ({}, ""), ({"KuGoo": "saved-login"}, "saved-login"), ({"cookie": "KuGoo=saved-login"}, "saved-login"),
    ({"cookie": "KuGoo=saved-login", "KuGoo": "  "}, ""),
])
def test_legacy_kugou_priority_is_preserved_with_or_without_migrated_login(
    credentials: Dict[str, str], expected_login: str,
) -> None:
    plugin = MusicPlugin()
    plugin._get_api = Mock(side_effect=AssertionError("配置检查不应联网"))
    config = plugin.build_default_config()
    config["plugin"]["config_version"] = "1.18.0"
    config["kugou"] = {"purchase_api_url": "https://legacy.example.test", "userid": "123456", "token": "legacy-token",
                       **credentials}
    config["qq"] = {"uin": "10001", "qqmusic_key": "test-qq-key"}
    config["bilibili"]["sessdata"] = "test-bilibili-session"
    config["music"]["platform_priority"] = ["bilibili", "kugou", "qq"]

    normalized, changed = plugin.normalize_plugin_config(config)

    sections = plugin.get_webui_config_schema()["sections"]
    assert changed
    assert normalized["kugou"] == {"KuGoo": expected_login, "kg_mid": "", "kg_dfid": "", "auto_refresh": True}
    kugou_fields = sections["kugou"]["fields"]
    assert list(kugou_fields) == ["KuGoo", "kg_mid", "kg_dfid", "auto_refresh"]
    assert all(kugou_fields[name]["input_type"] == "password" for name in ("KuGoo", "kg_mid", "kg_dfid"))
    assert normalized["music"]["platform_priority"] == ["bilibili", "kugou", "qq"]
    assert sections["music"]["fields"]["platform_priority"]["choices"] == ["163", "qq", "kugou", "bilibili"]
    plugin._get_api.assert_not_called()


@pytest.mark.parametrize(("uin", "key"), [("", ""), ("10001", "  "), ("", "test-key")])
def test_priority_accepts_guest_platforms_and_incomplete_credentials(uin: str, key: str) -> None:
    plugin = MusicPlugin()
    config = plugin.build_default_config()
    order = ["bilibili", "qq", "163", "kugou"]
    config["music"]["platform_priority"] = order
    config["qq"].update(uin=uin, qqmusic_key=key)
    plugin.set_plugin_config(config)
    assert plugin.config.music.platform_priority == order


@pytest.mark.parametrize(("priority", "reason"), [
    (["qq", "qq"], "重复"), (["qishui"], "platform_priority"),
])
def test_priority_rejects_duplicate_or_unknown_platforms_without_exposing_credentials(
    priority: List[str], reason: str,
) -> None:
    plugin = MusicPlugin()
    config = plugin.build_default_config()
    config.update(
        music={"platform_priority": priority}, qq={"uin": "10001", "qqmusic_key": "test-secret"},
        kugou={"kg_mid": "test-secret", "kg_dfid": "test-secret"},
        netease={"MUSIC_U": "test-secret", "csrf_token": "test-secret"},
    )
    with pytest.raises(ValueError, match=reason) as error:
        plugin.normalize_plugin_config(config)
    assert "test-secret" not in str(error.value)


@pytest.mark.parametrize("invalid", ["SESSDATA=test-secret; bili_jct=another", "test-secret\r\nHost: example.test"])
def test_bilibili_sessdata_rejects_multivalue_or_unsafe_input_without_echoing_it(invalid: str) -> None:
    with pytest.raises(ValueError, match="只填写.*SESSDATA") as error:
        MusicPluginConfig.model_validate({"bilibili": {"sessdata": invalid}})
    assert "test-secret" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tool", [False, True], ids=["command", "tool"])
@pytest.mark.parametrize("priority", [[], ["qq"], ["qq", "163"], ["163", "qq"], ["kugou"], ["qq", "kugou", "163"]])
async def test_unqualified_search_only_visits_listed_platforms_in_order(
    music_plugin: MusicPlugin, use_tool: bool, priority: List[str],
) -> None:
    config = music_plugin.config.model_dump()
    config["kugou"]["KuGoo"] = "test-kugou-login"
    config["music"]["platform_priority"] = priority
    music_plugin.set_plugin_config(config)
    music_plugin._api.search.return_value = []
    if use_tool:
        message = (await music_plugin.handle_search_music(query="晴天", stream_id="stream"))["content"]
        music_plugin.ctx.send.text.assert_not_awaited()
    else:
        sent, message, _handled = await music_plugin.handle_music_command(stream_id="stream", text="/点歌 晴天")
        assert not sent
        music_plugin.ctx.send.text.assert_awaited_once_with(message, "stream")
    assert ("未找到" if priority else "未配置点歌平台优先级") in message
    assert music_plugin._api.search.await_args_list == [call("晴天", platform, limit=5) for platform in priority]
    music_plugin._send_song.assert_not_awaited()
    music_plugin.ctx.llm.generate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_result", [[], MusicAPIResponseError("登录过期")], ids=["no-results", "provider-error"])
async def test_next_listed_platform_is_searched_if_first_has_no_results(
    music_plugin: MusicPlugin, first_result: List[SongInfo] | Exception,
) -> None:
    music_plugin.config.music.platform_priority = ["qq", "163"]
    music_plugin._api.search.side_effect = [first_result, [_SONGS[1]]]

    result = await music_plugin.handle_search_music(query="测试", stream_id="stream")

    assert result["content"] == f"已发送网易云音乐可播卡：{_SONGS[1].display()}"
    assert music_plugin._api.search.await_args_list == [call("测试", "qq", limit=5), call("测试", "163", limit=5)]
    music_plugin._send_song.assert_awaited_once_with(_SONGS[1], "stream", silent=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("play_mode", ["card", "voice", "file"])
async def test_guest_order_skips_login_only_platforms_before_presenting_choices(
    music_plugin: MusicPlugin, play_mode: Literal["card", "voice", "file"],
) -> None:
    config = music_plugin.build_default_config()
    config["music"].update(platform_priority=["qq", "kugou", "163"], play_mode=play_mode)
    music_plugin.set_plugin_config(config)
    music_plugin._api.search.side_effect = [MusicPlatformUnavailable("QQ音乐搜索需要登录"), list(_SONGS[:2])]

    assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 测试"))[0]
    assert music_plugin._api.search.await_args_list == [call("测试", "qq", limit=5), call("测试", "163", limit=5)]
    assert _SONGS[1].display() in music_plugin.ctx.send.text.await_args.args[0]
    assert (await music_plugin.handle_select_command(stream_id="stream", text="/选歌 2"))[0]
    music_plugin._send_song.assert_awaited_once_with(_SONGS[1], "stream", silent=True)
    music_plugin.ctx.send.text.assert_awaited_once()


@pytest.mark.asyncio
async def test_guest_source_failure_only_looks_forward_and_skips_unplayable_kugou(music_plugin: MusicPlugin) -> None:
    music_plugin.config.music.platform_priority = ["bilibili", "163", "kugou", "qq"]
    music_plugin.config.music.play_mode = "voice"
    music_plugin.config.netease.MUSIC_U = ""
    selected = SongInfo("001", "晴天", "周杰伦", "", "163")
    alternate = SongInfo("002", selected.name, selected.artists, "", "qq")
    music_plugin._api.search.side_effect = [[], [selected], [selected], [alternate]]
    music_plugin._send_song.side_effect = [MusicPlatformUnavailable("当前音源不可用"), True]

    result = await music_plugin.handle_search_music(query="晴天", stream_id="stream")
    assert "已发送QQ音乐音频" in result["content"]
    assert music_plugin._api.search.await_args_list == [
        call("晴天", "bilibili", limit=5), call("晴天", "163", limit=5),
        call("晴天 周杰伦", "163", limit=5), call("晴天 周杰伦", "qq", limit=5),
    ]
    assert music_plugin._send_song.await_args_list == [
        call(selected, "stream", silent=True), call(alternate, "stream", silent=True),
    ]
    music_plugin.ctx.send.text.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True])
async def test_guest_bilibili_access_failure_retries_original_keyword_only_for_automatic_search(
    music_plugin: MusicPlugin, explicit: bool,
) -> None:
    music_plugin.config.music.platform_priority = ["bilibili", "163"]
    music_plugin.config.bilibili.output_mode = "video"
    video = SongInfo("av1", "一段没有歌手信息的视频", "", "", "bilibili")
    song = SongInfo("2", "晴天", "周杰伦", "", "163")
    music_plugin._api.search.side_effect = [[video], [song]]
    music_plugin._send_song.side_effect = [BilibiliAccessError("该视频不可播放"), True]
    result = await music_plugin.handle_search_music(
        query="晴天", music_platform="B站" if explicit else "", stream_id="stream",
    )
    if explicit:
        assert "该视频不可播放" in result["content"]
        music_plugin._api.search.assert_awaited_once_with("晴天", "bilibili", limit=5)
        music_plugin._send_song.assert_awaited_once_with(video, "stream", silent=True)
    else:
        assert "已发送网易云音乐" in result["content"]
        assert music_plugin._api.search.await_args_list == [
            call("晴天", "bilibili", limit=5), call("晴天", "163", limit=5),
        ]
        assert music_plugin._send_song.await_args_list == [
            call(video, "stream", silent=True), call(song, "stream", silent=True),
        ]
    music_plugin.ctx.send.text.assert_not_awaited()


@pytest.mark.asyncio
async def test_guest_only_kugou_reports_required_login_without_sending_a_link(music_plugin: MusicPlugin) -> None:
    music_plugin.config.music.platform_priority = ["kugou"]
    music_plugin.config.music.play_mode = "voice"
    sent, reason, _ = await music_plugin.handle_music_command(stream_id="stream", text="/点歌 晴天")
    assert not sent and "KuGoo" in reason
    music_plugin._api.search.assert_not_awaited()
    music_plugin._send_song.assert_not_awaited()
    music_plugin.ctx.send.text.assert_awaited_once_with(reason, "stream")


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["manual", "auto", "llm-command", "tool", "llm-tool"])
async def test_failed_selection_exhausts_exact_local_sources_then_tries_exact_cross_platform_work(
    music_plugin: MusicPlugin, entry: str,
) -> None:
    music = music_plugin.config.music
    music.platform_priority = ["qq", "163"]
    music.auto_select_first = entry == "auto"
    music.llm_select_song = entry.startswith("llm-")
    selected = SongInfo("1", "晴天 (Live)", "Alice, Bob", "原专辑", "qq")
    cached = SongInfo("2", selected.name, selected.artists, "精选", "qq")
    local = SongInfo("3", "晴天 （Ｌｉｖｅ）", "Bob、ALICE", "现场合辑", "qq")
    remote = SongInfo("1", selected.name, "Bob，Alice", "网易云专辑", "163")
    cover = SongInfo("4", selected.name, "翻唱歌手", "", "qq")
    studio = SongInfo("5", "晴天", selected.artists, "", "qq")
    initial = [cover, selected] if entry == "manual" or music.llm_select_song else [selected, cover]
    music_plugin._api.search.side_effect = [
        [*initial, cached, cached], [selected, cached, studio, local], [selected, local],
        [SongInfo("6", selected.name, "", "", "163"), SongInfo("7", selected.name, "Alice", "", "163"), remote],
    ]
    music_plugin._send_song.side_effect = [False, False, False, True]

    if entry.endswith("tool"):
        receipt = (await music_plugin.handle_search_music(query="演唱会", stream_id="stream"))["content"]
    else:
        sent, receipt, _handled = await music_plugin.handle_music_command(stream_id="stream", text="/点歌 演唱会")
        assert sent
        if entry == "manual":
            sent, receipt, _handled = await music_plugin.handle_select_command(stream_id="stream", text="/选歌 2")
            assert sent

    exact = f"{selected.name} {selected.artists}"
    assert music_plugin._api.search.await_args_list == [
        call("演唱会", "qq", limit=5), call(exact, "qq", limit=5), call(selected.name, "qq", limit=5), call(exact, "163", limit=5),
    ]
    assert music_plugin._send_song.await_args_list == [
        call(song, "stream", silent=True) for song in (selected, cached, local, remote)
    ]
    assert receipt == f"已发送网易云音乐可播卡：{remote.display()}"
    assert music_plugin.ctx.llm.generate.await_count == int(music.llm_select_song)
    assert music_plugin.ctx.send.text.await_count == int(entry == "manual")


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit", [False, True], ids=["only-one-enrolled", "explicit-unlisted-source"])
async def test_does_not_switch_outside_scope_or_repeat_an_identical_search(
    music_plugin: MusicPlugin, explicit: bool,
) -> None:
    music_plugin.config.music.platform_priority = ["163"] if explicit else ["qq"]
    song = SongInfo("1", "晴天", "原唱", "", "qq")
    music_plugin._api.search.return_value = [song, SongInfo("2", song.name, "翻唱", "", "qq")]
    music_plugin._send_song.return_value = False

    result = await music_plugin.handle_search_music(
        query="晴天 原唱", music_platform="QQ" if explicit else "", stream_id="stream",
    )

    assert "未能发送QQ音乐可播卡" in result["content"] and "未找到" not in result["content"]
    assert music_plugin._api.search.await_args_list == [call("晴天 原唱", "qq", limit=5), call("晴天", "qq", limit=5)]
    music_plugin._send_song.assert_awaited_once_with(song, "stream", silent=True)


@pytest.mark.asyncio
async def test_one_visible_result_still_tries_local_sources_before_crossing_platforms(music_plugin: MusicPlugin) -> None:
    music = music_plugin.config.music
    music.platform_priority = ["163", "qq"]
    music.search_limit = 1
    song = _SONGS[0]
    alternate = SongInfo("other", song.name, song.artists, "另一张专辑", "163")
    query = f"{song.name} {song.artists}"
    music_plugin._api.search.side_effect = [[song], [song, alternate]]
    music_plugin._send_song.side_effect = [False, True]

    sent, receipt, _handled = await music_plugin.handle_music_command(stream_id="stream", text=f"/点歌 {query}")

    assert sent and alternate.display() in receipt
    assert music_plugin._api.search.await_args_list == [call(query, "163", limit=1), call(query, "163", limit=5)]
    assert music_plugin._send_song.await_count == 2
    music_plugin.ctx.send.text.assert_not_awaited()


@pytest.mark.asyncio
async def test_failure_with_unknown_artist_does_not_guess_or_search_other_platforms(music_plugin: MusicPlugin) -> None:
    music_plugin.config.music.platform_priority = ["163", "qq"]
    song = SongInfo("1", "晴天", "", "", "163")
    music_plugin._api.search.return_value = [song, SongInfo("2", song.name, "", "", "163")]
    music_plugin._send_song.return_value = False

    assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 晴天"))[0]
    sent, receipt, _handled = await music_plugin.handle_select_command(stream_id="stream", text="/选歌 1")

    assert not sent and "未能发送" in receipt
    music_plugin._api.search.assert_awaited_once()
    music_plugin._send_song.assert_awaited_once_with(song, "stream", silent=True)
    assert music_plugin.ctx.send.text.await_args == call(receipt, "stream")
    assert music_plugin.ctx.send.text.await_count == 2


@pytest.mark.asyncio
async def test_manual_choice_does_not_reuse_a_removed_platform(music_plugin: MusicPlugin) -> None:
    assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 测试"))[0]
    music_plugin.config.music.platform_priority = ["qq"]

    sent, receipt, _handled = await music_plugin.handle_select_command(stream_id="stream", text="/选歌 1")

    assert not sent and "已移出优先级" in receipt
    music_plugin._api.search.assert_awaited_once()
    music_plugin._send_song.assert_not_awaited()
    assert "stream" not in music_plugin._pending_choices


@pytest.mark.asyncio
@pytest.mark.parametrize("use_tool", [False, True], ids=["command", "tool"])
async def test_shared_song_link_failure_never_triggers_keyword_search(
    music_plugin: MusicPlugin, use_tool: bool,
) -> None:
    music_plugin.config.music.platform_priority = ["qq"]
    music_plugin._send_song.return_value = False
    link = "https://music.163.com/song?id=123"
    if use_tool:
        receipt = (await music_plugin.handle_search_music(query=link, stream_id="stream"))["content"]
    else:
        sent, receipt, _handled = await music_plugin.handle_music_command(stream_id="stream", text=f"/点歌 {link}")
        assert not sent
    assert "未能发送网易云音乐" in receipt
    music_plugin._send_song.assert_awaited_once_with(SongInfo("123", "", "", "", "163"), "stream", silent=use_tool)
    music_plugin._api.search.assert_not_awaited()
    music_plugin.ctx.llm.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_album_link_does_not_turn_into_a_keyword_search(music_plugin: MusicPlugin) -> None:
    result = await music_plugin.handle_search_music(query="https://music.163.com/album?id=123", stream_id="stream")

    assert "未识别到支持的单曲" in result["content"]
    music_plugin._api.search.assert_not_awaited()
    music_plugin._send_song.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("priority", "tag"), [([], "音乐分享"), (["163"], "QQ音乐")])
async def test_text_only_share_does_not_trigger_search_outside_priority(
    music_plugin: MusicPlugin, priority: List[str], tag: str,
) -> None:
    music_plugin.config.music.platform_priority = priority
    message = {"session_id": "stream", "processed_plain_text": f"[{tag}] 晴天 - 周杰伦"}

    assert await music_plugin.handle_music_url_parse(message=message) == {"action": "continue"}
    music_plugin._api.search.assert_not_awaited()
    music_plugin._send_song.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("found_with_original_credit", [True, False], ids=["credit-match", "title-query"])
async def test_switch_source_recognizes_configured_artist_aliases(
    music_plugin: MusicPlugin, found_with_original_credit: bool,
) -> None:
    config = music_plugin.config.model_dump()
    config["music"].update(
        platform_priority=["163", "qq"],
        artist_aliases=[{"name": "测试歌手", "aliases": ["測試歌手", "Test Artist"]}],
    )
    music_plugin.set_plugin_config(config)
    selected = SongInfo("1", "夜曲 (Live)", "測試歌手, 嘉宾", "", "163")
    alternate = SongInfo("1", selected.name, "嘉宾, Ｔｅｓｔ Ａｒｔｉｓｔ", "", "qq")
    wrong_songs = [
        SongInfo("2", selected.name, "嘉宾, Test Artist Tribute", "", "qq"),
        SongInfo("3", selected.name, "Test Artist", "", "qq"),
        SongInfo("4", "夜曲", "嘉宾, Test Artist", "", "qq"),
        SongInfo("5", selected.name, "", "", "qq"),
    ]
    exact_query = f"{selected.name} {selected.artists}"
    results = [*wrong_songs, alternate]
    music_plugin._api.search.side_effect = (
        [[selected], [selected], results] if found_with_original_credit
        else [[selected], [selected], wrong_songs, results]
    )
    music_plugin._send_song.side_effect = [False, True]

    response = await music_plugin.handle_search_music(query=selected.name, stream_id="stream")

    assert response["content"] == f"已发送QQ音乐可播卡：{alternate.display()}"
    expected_searches = [
        call(selected.name, "163", limit=5), call(exact_query, "163", limit=5), call(exact_query, "qq", limit=5),
    ]
    if not found_with_original_credit:
        expected_searches.append(call(selected.name, "qq", limit=5))
    assert music_plugin._api.search.await_args_list == expected_searches
    assert music_plugin._send_song.await_args_list == [
        call(selected, "stream", silent=True), call(alternate, "stream", silent=True),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("preferred_name", ["测试歌手", " Test Artist "])
async def test_preferred_artist_can_be_configured_using_any_name_in_the_group(
    music_plugin: MusicPlugin, preferred_name: str,
) -> None:
    config = music_plugin.config.model_dump()
    config["music"].update(
        preferred_artists=[preferred_name],
        artist_aliases=[{"name": "测试歌手", "aliases": ["測試歌手", "Test Artist"]}],
        auto_select_first=True,
    )
    music_plugin.set_plugin_config(config)
    cover = SongInfo("1", "夜曲", "Test Artist Tribute", "", "163")
    original = SongInfo("2", "夜曲", "嘉宾, 測試歌手", "", "163", artist_names=("嘉宾", "測試歌手"))
    music_plugin._api.search.return_value = [cover, original]

    assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 夜曲"))[0]

    music_plugin._api.search.assert_awaited_once_with("夜曲", "163", limit=5)
    music_plugin._send_song.assert_awaited_once_with(original, "stream", silent=True)


def test_structured_credits_distinguish_a_comma_in_an_artist_name_from_a_duet() -> None:
    solo = SongInfo("1", "同一首歌", "Artist, Jr.", "", "163", artist_names=("Artist, Jr.",))
    duet = SongInfo("2", solo.name, solo.artists, "", "qq", artist_names=("Artist", "Jr."))

    assert solo.work_key() != duet.work_key()


def test_artist_aliases_have_a_group_editor_in_webui() -> None:
    plugin = MusicPlugin()
    fields = plugin.get_webui_config_schema()["sections"]["music"]["fields"]
    aliases = fields["artist_aliases"]

    assert aliases["label"] == "歌手别名"
    assert aliases["type"] == "array"
    assert aliases["ui_type"] == "list" and aliases["item_type"] == "object"
    assert aliases["item_fields"]["name"]["type"] == "string"
    assert aliases["item_fields"]["aliases"]["type"] == "array"


@pytest.mark.parametrize(("groups", "reason"), [
    ([{"name": " ", "aliases": ["测试歌手"]}], "非空别名"),
    ([{"name": "测试歌手", "aliases": []}], "非空别名"),
    ([{"name": "测试歌手", "aliases": ["测试歌手 "]}], "非空别名"),
    ([{"name": "歌手甲", "aliases": ["T. Artist"]}, {"name": "歌手乙", "aliases": ["ｔ． artist"]}], "多组别名"),
])
def test_artist_alias_config_rejects_invalid_or_ambiguous_groups(
    groups: List[Dict[str, str | List[str]]], reason: str,
) -> None:
    with pytest.raises(ValueError, match=reason):
        MusicPluginConfig.model_validate({"music": {"artist_aliases": groups}})


@pytest.mark.asyncio
@pytest.mark.parametrize(("preferred", "display"), [
    ("测试乐队", "測試樂隊"),
    ("Night Shift", "Night-Shift"),
    ("Alexandra Morgan", "Alexandra Morgna"),
    ("Example Artist", "測試樂隊（Example Artist）"),
])
async def test_fuzzy_artist_preference_needs_no_alias_config(
    music_plugin: MusicPlugin, preferred: str, display: str,
) -> None:
    music = music_plugin.config.music
    music.preferred_artists = [preferred]
    music.auto_select_first = True
    cover = SongInfo("1", "同一首歌", f"{display} Tribute", "", "163")
    original = SongInfo("2", cover.name, display, "", "163")
    music_plugin._api.search.return_value = [cover, original]

    assert (await music_plugin.handle_music_command(stream_id="stream", text="/点歌 同一首歌"))[0]
    music_plugin._send_song.assert_awaited_once_with(original, "stream", silent=True)


@pytest.mark.asyncio
async def test_fuzzy_cross_platform_match_looks_up_the_title_when_artist_spelling_differs(
    music_plugin: MusicPlugin,
) -> None:
    music_plugin.config.music.platform_priority = ["163", "qq"]
    selected = SongInfo("origin", "夜曲 (Live)", "測試樂隊, 嘉宾", "", "163")
    alternate = SongInfo("same", selected.name, "嘉宾, 测试乐队", "", "qq")
    wrong_songs = [
        SongInfo("near-name", selected.name, "嘉宾, 测试乐团", "", "qq"),
        SongInfo("solo", selected.name, "测试乐队", "", "qq"),
        SongInfo("studio", "夜曲", "嘉宾, 测试乐队", "", "qq"),
        SongInfo("missing-credits", selected.name, "", "", "qq"),
    ]
    music_plugin._api.search.side_effect = [[selected], [selected], [], [*wrong_songs, alternate]]
    music_plugin._send_song.side_effect = [False, True]

    response = await music_plugin.handle_search_music(query=selected.name, stream_id="stream")

    assert response["content"] == f"已发送QQ音乐可播卡：{alternate.display()}"
    exact_query = f"{selected.name} {selected.artists}"
    assert music_plugin._api.search.await_args_list == [
        call(selected.name, "163", limit=5), call(exact_query, "163", limit=5),
        call(exact_query, "qq", limit=5), call(selected.name, "qq", limit=5),
    ]
    assert music_plugin._send_song.await_args_list == [
        call(selected, "stream", silent=True), call(alternate, "stream", silent=True),
    ]


@pytest.mark.asyncio
async def test_fuzzy_switch_abstains_when_two_artist_lineups_are_equally_plausible(
    music_plugin: MusicPlugin,
) -> None:
    music_plugin.config.music.platform_priority = ["163", "qq"]
    selected = SongInfo("origin", "夜曲", "Alexandra Morgan", "", "163")
    fuzzy_one = SongInfo("one", selected.name, "Alexandra Morgna", "", "qq")
    fuzzy_two = SongInfo("two", selected.name, "Alexandra Morgane", "", "qq")
    music_plugin._api.search.side_effect = [[selected], [selected], [fuzzy_one], [fuzzy_two]]
    music_plugin._send_song.return_value = False

    response = await music_plugin.handle_search_music(query=selected.name, stream_id="stream")

    assert "未能发送网易云音乐可播卡" in response["content"]
    music_plugin._send_song.assert_awaited_once_with(selected, "stream", silent=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("fuzzy_enabled", [True, False], ids=["prefer-exact", "strict-only"])
async def test_exact_artist_source_takes_precedence_over_a_spelling_variant(
    music_plugin: MusicPlugin, fuzzy_enabled: bool,
) -> None:
    music = music_plugin.config.music
    music.platform_priority = ["163", "qq"]
    music.fuzzy_artist_matching = fuzzy_enabled
    selected = SongInfo("origin", "夜曲", "Alexandra Morgan", "", "163")
    similar = SongInfo("similar", selected.name, "Alexandra Morgna", "", "qq")
    exact = SongInfo("exact", selected.name, selected.artists, "", "qq")
    music_plugin._api.search.side_effect = [[selected], [selected], [similar], [exact]]
    music_plugin._send_song.side_effect = [False, True]

    response = await music_plugin.handle_search_music(query=selected.name, stream_id="stream")

    if fuzzy_enabled:
        assert response["content"] == f"已发送QQ音乐可播卡：{exact.display()}"
        assert music_plugin._api.search.await_count == 4
        assert music_plugin._send_song.await_args_list == [
            call(selected, "stream", silent=True), call(exact, "stream", silent=True),
        ]
    else:
        assert "未能发送网易云音乐可播卡" in response["content"]
        assert music_plugin._api.search.await_count == 3
        music_plugin._send_song.assert_awaited_once_with(selected, "stream", silent=True)


@pytest.mark.parametrize(("first", "second"), [
    ("歌手甲 (Alexandra Morgan)", "歌手乙 (Alexandra Morgan)"),
    ("歌手甲", "歌手甲 (Example Tribute)"),
    ("乐队甲", "乐队乙"),
    ("Alexandra Morgan 1", "Alexandra Morgan 2"),
])
def test_artist_similarity_rejects_conflicting_or_short_near_names(first: str, second: str) -> None:
    assert match_artist(normalized_song_text(first), normalized_song_text(second)) == ArtistMatch.NONE


def test_fuzzy_credits_require_a_unique_counterpart_for_each_artist() -> None:
    expected = frozenset({"alexandra morgan", "alexandra morgana"})
    actual = frozenset({"alexandra morgna", "alexandra morgane"})

    assert match_artist("alexandra morgan", "alexandra morgna") == ArtistMatch.SPELLING
    assert match_credits(expected, actual) == ArtistMatch.NONE
