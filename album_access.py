"""使用已配置的音乐账号核验数字专辑的购买权限。"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping

import asyncio
import logging

import httpx

from .music_models import AlbumOwnership, SongInfo

logger = logging.getLogger("maibot-music.api.album")

_ALBUM_LOOKUP_LIMIT = 5


def positive_price(value: Any) -> bool:
    return type(value) in (int, float) and value > 0


async def netease_album_ownership(client: httpx.AsyncClient, songs: List[SongInfo]) -> Dict[str, AlbumOwnership]:
    semaphore = asyncio.Semaphore(_ALBUM_LOOKUP_LIMIT)

    async def check(album_id: str) -> AlbumOwnership | None:
        async with semaphore:
            try:
                response = await client.get(
                    "https://music.163.com/api/vipmall/albumproduct/detail",
                    params={"id": album_id},
                    follow_redirects=False,
                )
                response.raise_for_status()
                body = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("网易云数字专辑核验失败: album_id=%s error=%s", album_id, type(exc).__name__)
                return None
        if not isinstance(body, dict) or body.get("code") != 200:
            if not isinstance(body, dict) or body.get("code") != 404:
                logger.warning("网易云数字专辑状态无法确认: album_id=%s", album_id)
            return None
        album = body.get("album")
        if not isinstance(album, dict) or str(album.get("albumId")) != album_id:
            logger.warning("网易云数字专辑响应 ID 不匹配: album_id=%s", album_id)
            return None
        visitor = body.get("visitorId")
        if type(visitor) is not int or visitor <= 0:
            logger.warning("网易云数字专辑核验未获得登录态: album_id=%s", album_id)
            return None
        has_album = body.get("hasAlbum")
        if has_album is True:
            return AlbumOwnership.OWNED
        product = body.get("product")
        if (
            has_album is False
            and isinstance(product, dict)
            and product.get("isFree") is not True
            and product.get("albumfee") == 4
            and positive_price(product.get("price"))
        ):
            return AlbumOwnership.UNOWNED
        return None

    album_ids = list(dict.fromkeys(song.album_id for song in songs if song.album_id.isdecimal()))
    states = dict(zip(album_ids, await asyncio.gather(*(check(album_id) for album_id in album_ids)), strict=True))
    return {song.song_id: state for song in songs if (state := states.get(song.album_id)) is not None}


async def _qq_has_order_session(client: httpx.AsyncClient, uin: str) -> bool:
    try:
        response = await client.get(
            "https://c.y.qq.com/shop/fcgi-bin/fcg_get_order",
            params={
                "from": 1,
                "cmd": "sales_album",
                "type": 1,
                "uin": uin,
                "start": 0,
                "num": 1,
                "platform": "yqq",
                "format": "json",
            },
        )
        response.raise_for_status()
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("QQ 音乐已购专辑会话核验失败: %s", type(exc).__name__)
        return False
    order_data = body.get("data") if isinstance(body, dict) and body.get("code") == 0 else None
    order_count = order_data.get("total") if isinstance(order_data, dict) else None
    if type(order_count) is int and order_count >= 0:
        return True
    logger.warning("QQ 音乐专辑订单接口未确认登录态")
    return False


async def qq_album_ownership(
    client: httpx.AsyncClient,
    songs: List[SongInfo],
    cookies: Mapping[str, str],
) -> Dict[str, AlbumOwnership]:
    album_queries = {
        song.album_mid or song.album_id: {
            "albummid": song.album_mid,
            "albumid": 0 if song.album_mid else int(song.album_id),
        }
        for song in songs
        if song.album_mid or song.album_id.isdecimal()
    }
    if not album_queries:
        return {}
    priced_albums = {song.album_mid or song.album_id for song in songs if song.priced_album}
    uin = cookies["uin"]
    states: Dict[str, AlbumOwnership] = {}
    unowned = set()
    albums = list(album_queries)
    for begin in range(0, len(albums), _ALBUM_LOOKUP_LIMIT):
        batch = albums[begin : begin + _ALBUM_LOOKUP_LIMIT]
        requests = {
            f"req_{index}": {
                "module": "mall.MusicMallSvr",
                "method": "QueryAlbumDetail",
                "param": album_queries[album],
            }
            for index, album in enumerate(batch)
        }
        try:
            response = await client.post(
                "https://u.y.qq.com/cgi-bin/musicu.fcg",
                json={
                    **requests,
                    "loginUin": uin,
                    "comm": {"uin": uin, "format": "json", "ct": 19, "cv": 0, "authst": cookies["qqmusic_key"]},
                },
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("QQ 音乐数字专辑核验失败: %s", type(exc).__name__)
            continue
        if not isinstance(body, dict) or body.get("code") != 0:
            logger.warning("QQ 音乐数字专辑响应状态无法确认")
            continue
        for index, album in enumerate(batch):
            item = body.get(f"req_{index}")
            if not isinstance(item, dict) or item.get("code") != 0 or not isinstance(item.get("data"), dict):
                logger.warning("QQ 音乐数字专辑状态无法确认: album=%s", album)
                continue
            detail = item["data"]
            if detail.get("buy") == 1:
                states[album] = AlbumOwnership.OWNED
            elif detail.get("buy") == 0 and (positive_price(detail.get("price")) or album in priced_albums):
                unowned.add(album)

    if unowned and await _qq_has_order_session(client, uin):
        states.update(dict.fromkeys(unowned, AlbumOwnership.UNOWNED))
    return {song.song_id: state for song in songs if (state := states.get(song.album_mid or song.album_id)) is not None}
