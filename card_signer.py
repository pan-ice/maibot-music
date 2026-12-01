"""通过可信签名接口取得可直接发送的 Ark 原文。"""

from __future__ import annotations

from typing import Any, Dict

import json

import httpx

from .music_models import MusicAPIResponseError, MusicPlatformUnavailable


class CardSigner:
    """向同一接口提交卡片请求，校验并保留服务返回的签名 Ark。"""

    def __init__(self, url: str, token: str) -> None:
        if not url.strip():
            raise MusicPlatformUnavailable("卡片签名需要配置 [card_sign].url。")
        try:
            self._url = httpx.URL(url.strip())
        except httpx.InvalidURL as exc:
            raise MusicPlatformUnavailable("[card_sign].url 不是有效的签名接口地址。") from exc
        if self._url.scheme not in {"http", "https"} or not self._url.host or self._url.userinfo or self._url.fragment:
            raise MusicPlatformUnavailable("[card_sign].url 必须是无内嵌凭据和片段的 HTTP(S) 地址。")

        token = token.strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.AsyncClient(headers=headers, timeout=10.0, trust_env=False, follow_redirects=False)

    async def close(self) -> None:
        await self._client.aclose()

    async def sign(self, payload: Dict[str, Any]) -> str:
        """签名成功后返回 Ark 原始 JSON，不重写服务生成的字段。"""
        try:
            response = await self._client.post(self._url, json=payload)
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise MusicAPIResponseError(f"卡片签名服务返回 HTTP {exc.response.status_code}。") from exc
        except httpx.RequestError as exc:
            raise MusicAPIResponseError(f"卡片签名请求失败：{type(exc).__name__}。") from exc

        raw_ark = response.text
        try:
            ark = json.loads(raw_ark)
            if isinstance(ark, str):
                raw_ark = ark
                ark = json.loads(raw_ark)
        except ValueError as exc:
            raise MusicAPIResponseError("卡片签名服务未返回有效 JSON。") from exc

        config = ark.get("config") if isinstance(ark, dict) else None
        if not (
            isinstance(ark, dict)
            and isinstance(ark.get("app"), str) and ark["app"].strip()
            and isinstance(ark.get("view"), str) and ark["view"].strip()
            and isinstance(ark.get("meta"), dict) and ark["meta"]
            and isinstance(config, dict)
            and isinstance(config.get("token"), str) and config["token"].strip()
        ):
            raise MusicAPIResponseError("卡片签名服务未返回带签名 token 的 Ark 卡片。")
        if payload.get("type") == "custom":
            music = ark["meta"].get("music")
            audio = music.get("musicUrl") if isinstance(music, dict) else None
            if ark["view"] != "music" or not isinstance(audio, str) or not audio.strip():
                raise MusicAPIResponseError("卡片签名服务未返回带播放地址的音乐 Ark。")
        return raw_ark
