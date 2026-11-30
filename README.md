# 音乐插件

MaiBot 音乐插件，支持搜索点歌、解析音乐链接，发送语音音频。

## 功能

- **搜索点歌**：通过关键词搜索歌曲，发送可播放的语音音频或音乐卡片
- **五平台支持**：网易云音乐、QQ音乐、汽水音乐、B站和酷狗音乐
- **播放模式切换**：支持语音音频（voice）和音乐卡片 / 原站链接（card）。不同平台的输出和登录要求见下表。
- **命令触发**：使用 `/点歌` 命令快速点歌，前缀符号可自定义（如 `#点歌`）
- **LLM 调用**：通过自然语言让 AI 帮你点歌
- **链接解析**：自动识别消息中的音乐链接，发送语音音频
- **网易云分享文本**：自动识别 `分享xxx的单曲《歌名》: URL (来自@网易云音乐)` 格式
- **短链接解析**：识别网易云、QQ 音乐、汽水、B站和酷狗的单曲短链，逐跳校验平台域名
- **音乐卡片解析**：自动识别音乐分享卡片（QQ音乐、网易云卡片和小程序），通过 NapCat HTTP API 获取原始消息中的 jumpUrl 精确解析歌曲 ID，回退时搜索歌名

## 命令

| 命令 | 说明 | 示例 |
|------|------|------|
| `{pfx}点歌 <歌曲名>` | 只按已添加的平台优先级点歌 | `/点歌 晴天` |
| `{pfx}点歌 163 <歌曲名>` | 使用网易云点歌 | `/点歌 163 晴天` |
| `{pfx}点歌 qq <歌曲名>` | 使用QQ音乐点歌 | `/点歌 qq 晴天` |
| `{pfx}点歌 汽水 <单曲链接或歌曲名>` | 汽水单曲链接；关键词搜索需要自建 SodaServer | `/点歌 汽水 晴天` |
| `{pfx}点歌 B站 <关键词或视频链接>` | 搜索 B 站视频，或按视频链接点歌 | `/点歌 B站 古典音乐` |
| `{pfx}点歌 酷狗 <歌曲名或单曲链接>` | 搜索酷狗，发送原站单曲链接 | `/点歌 酷狗 晴天` |
| `{pfx}选歌 <序号>` | 选择搜索结果中的歌曲 | `/选歌 1` |

搜索到多首歌曲时默认列出选择列表，使用 `{pfx}选歌 <序号>` 选择。只有一首结果时直接发送。多首结果时可以开启 `music.auto_select_first` 直接发送第一首，或者在关闭它时开启 `music.llm_select_song` 由模型选歌。
`{pfx}` 为配置的命令前缀，默认为 `/`，可在配置中修改（如 `#`）。

点歌命令和 LLM 工具的 `platform` 参数共用平台简写，英文不区分大小写：

| 平台 | 简写 |
|------|------|
| 网易云 | `163`、`wy`、`wyy`、`ncm` |
| QQ音乐 | `qq` |
| 汽水 | `qs`、`汽` |
| B站 | `bili`、`b`、`哔哩`、`哔站` |
| 酷狗 | `kg`、`酷` |

例如 `/点歌 B 古典音乐`、`/点歌 KG 晴天`、`/点歌 QS <单曲链接>`。简写须作为独立参数，与歌曲名之间留空格。

## LLM 调用

AI 通过 `search_and_play_music` 工具点歌时不需要用户输入序号。未指定平台时与 `/点歌` 使用同一份平台优先级；传入 `platform` 则只使用指定平台。默认选择排序后的第一首，也可以开启 LLM 选歌。工具会报告实际发送的平台和形式，不会把图文卡、视频或原站链接说成已播放音频。

## 配置

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `plugin.enabled` | `true` | 是否启用插件 |
| `music.platform_priority` | `[]` | 自动点歌的平台及顺序，例如 `["qq", "163"]`；不自动搜索未加入的平台 |
| `music.command_prefix` | `"/"` | 命令前缀符号，如 `/` 或 `#` |
| `music.auto_parse_url` | `true` | 是否自动解析消息中的音乐链接 |
| `music.auto_parse_bilibili_url` | `false` | 与 `auto_parse_url` 同时开启时，自动处理 B 站视频链接；显式点歌始终可用 |
| `music.auto_parse_card` | `true` | 是否自动解析音乐分享卡片（QQ音乐/网易云卡片和小程序） |
| `music.search_limit` | `5` | 搜索结果数量 |
| `music.preferred_artists` | `[]` | 优先展示和尝试播放的歌手名单 |
| `music.artist_aliases` | `[]` | 同一歌手的不同署名，每组填写一个主名和至少一个别名 |
| `music.fuzzy_artist_matching` | `true` | 歌手名模糊匹配，用于偏好排序和发送失败后的换源 |
| `music.auto_select_first` | `false` | 多首结果时跳过选歌阶段，直接发送第一首 |
| `music.llm_select_song` | `false` | 关闭自动播放第一首时，让 LLM 从多个候选中选歌 |
| `music.play_mode` | `"card"` | 发送模式：`voice`(语音)、`card`(音乐卡片 / 原站链接) 或 `link_card`(图文跳转卡) |
| `music.voice_source` | `"local"` | voice 模式的音频来源：`local`(MaiBot 下载到共享缓存) 或 `remote`(NapCat 直接下载远程 URL) |
| `music.cache_storage_dir` | `"/root/maimai/MaiBot/data/music_cache"` | MaiBot 写入音乐缓存的目录 |
| `music.cache_napcat_dir` | `"/app/music_cache"` | 同一缓存目录在 NapCat 进程内的可见路径 |
| `music.cache_max_size_mb` | `1024` | 缓存容量上限，超出后按最久未使用顺序淘汰 |
| `music.cache_expire_hours` | `24` | 删除超过此时间未使用的缓存 |
| `music.cache_cleanup_interval_hours` | `24` | 过期缓存清理间隔 |
| `music.cache_max_file_size_mb` | `50` | 单个音频或视频文件的下载大小上限 |
| `music.cache_download_timeout_seconds` | `30` | MaiBot 下载音视频的超时时间 |
| `netease.MUSIC_U` | `""` | 网易云 `MUSIC_U`（用于高音质/付费歌曲） |
| `netease.csrf_token` | `""` | 网易云 `__csrf`（与 MUSIC_U 配对） |
| `qq.uin` | `""` | QQ音乐 `uin`（登录账号，搜索必需） |
| `qq.qqmusic_key` | `""` | QQ音乐 `qqmusic_key`（登录凭证，搜索必需；账号权益影响可播放范围） |
| `qishui.search_api_url` | `""` | 自建 SodaServer 基础地址，如 `http://127.0.0.1:16690`；留空时只支持汽水单曲链接 |
| `qishui.search_api_key` | `""` | 自建搜索服务的 `X-Server-Key`；未启用鉴权可留空 |
| `bilibili.output_mode` | `"inherit"` | B 站发送方式：跟随音乐设置、音频（`voice`）或视频（`video`） |
| `bilibili.sessdata` | `""` | B 站 Cookie 中的 `SESSDATA`；留空仅取公开投稿的音视频 |
| `card_sign.url` | `""` | 卡片共用的可信签名接口完整地址 |
| `card_sign.token` | `""` | 签名接口 Bearer Token，未启用鉴权可留空 |
| `card_sign.sign_link_cards` | `false` | 签名各平台的图文跳转卡；接口支持 `type=ark` 时开启 |
| `napcat.http_url` | `"http://127.0.0.1:9999"` | NapCat 或 SnowLuma 的 OneBot HTTP API 地址，用于读取原始消息、直发卡片 |
| `napcat.http_token` | `""` | OneBot HTTP 访问令牌（未启用鉴权可留空） |

### 平台优先级与换源

先在对应平台配置中填写 Cookie：网易云填 `MUSIC_U`，QQ 音乐同时填 `uin` 和 `qqmusic_key`，B 站填 `SESSDATA`。保存并重新打开插件配置页，再到「音乐 → 点歌平台优先级」添加平台，拖动即可调整顺序。添加时不联网验证登录态；清空 Cookie 时须同时把平台移出优先级。未填 Cookie 也可显式搜索 B 站公开投稿；汽水和酷狗仍只支持显式点歌。

例如 `["qq", "163"]` 会先搜 QQ 音乐，无结果或搜索出错再搜网易云。只填 `["qq"]` 就绝不自动搜网易云。名单默认为空，升级也不会把旧默认平台自动加入：此时请先配置，或直接用 `/点歌 QQ 晴天`。

手动选歌、自动播放第一首和 LLM 选歌遵循同一条规则：发送失败先找原平台同名、全部歌手相同的其他音源，再按优先级在其他已加入平台找同一作品。不会改播翻唱、不同版本或歌手不明的结果。显式指定平台时只在该平台换源；分享链接始终按原平台和歌曲 ID 发送，不做关键词替换。

换源由插件可检测到的取源或发送失败触发；消息发送成功后，插件不能感知接收方播放器里的错误。`search_limit` 限制首次选歌列表，换源查询的条数上限至少为 5，不会扩大用户看到的列表。

### 歌手偏好

在 `[music]` 中设置 `preferred_artists = ["周杰伦", "林俊杰"]`，即可让 `/点歌` 和 LLM 点歌把搜索结果中这些歌手的歌曲排在前面。合唱中命中任意一位即可。精确匹配优先，同等匹配保持平台原顺序，名单填写顺序不影响排名。该设置不改变单曲链接指向的歌曲。

WebUI「音乐 → 歌手名模糊匹配」默认开启，不需要预先填写别名。自动处理歌手名的简繁、空白、常见标点、拉丁重音和括号内的双语署名，也接受较长拉丁字母名的一处拼写差异。不会仅凭相似拼音或短名字的一字之差判断是同一位歌手。

换源时歌名（含版本标记）仍严格匹配，全部演唱者必须逐一对应。跨平台用原署名找不到精确音源时，会再按完整歌名查询。若只有模糊结果、且同等匹配程度有不同的演唱者组合，则跳过该平台，不扩大自动搜索的平台范围。

完全不同的艺名仍可在「音乐 → 歌手别名」手动归组。例如 `artist_aliases = [{name = "测试乐队", aliases = ["Example Artist"]}]`。偏好名单可填写组内任一名字；关闭模糊匹配后仍保留精确名字和已填别名的匹配。

### LLM 选歌

在 `[music]` 中设置 `auto_select_first = false` 和 `llm_select_song = true`。`/点歌` 和 `search_and_play_music` 搜到多首候选时，由 MaiBot 的通用模型任务（`utils`）根据点歌关键词和候选的歌名、歌手、专辑选择一首。同等匹配时按候选顺序优先考虑偏好歌手，明确指定的歌手或版本优先于偏好。

没有合适候选或模型调用失败时会给出提示。所选音源发送失败只查找同一作品，不让模型重选。启用 `auto_select_first`、只有一首结果或直接点歌单曲链接时不会调用模型。

### Cookie 获取方法

##### 注：当前的可以点歌的权限和与你获取cookie的账号权限一样（eg.  你的账号有vip那么就可以点vip才可以播的歌，有专辑才可以播放专辑里的）

##### 因为使用的语音的形式发送：音质会被强制降低！！！！！

##### QQ音乐搜索必须配置有效的 `uin` 和 `qqmusic_key`；登录态失效时需要重新获取 Cookie

##### 实际可播放范围仍取决于 Cookie 对应账号的会员、数字专辑购买和版权权限

### 播放模式

`music.play_mode` 控制歌曲以何种形式发送：

| 新增平台 | 关键词搜索 | `card` | `voice` |
|----------|------------|--------|---------|
| 汽水音乐 (`qishui`) | 配置自建搜索服务后可用 | 原站单曲链接 | 分享页提供未加密的公开音频时，发送语音；可能只有试听片段 |
| B站 (`bilibili`) | 匿名搜索视频 | 原站视频链接 | B 站提供指定分 P 的完整 DASH 音轨时发送语音；充电专属需要登录与观看权 |
| 酷狗 (`kugou`) | 匿名搜索歌曲 | 原站单曲链接 | 仅发送原站单曲链接，不尝试绕过播放限制 |

汽水单曲链接不依赖自建服务。关键词搜索可使用自行部署并具备搜索能力的 [SodaServer](https://github.com/snowy-yang/SodaServer)，配置其基础地址即可。插件仅调用搜索接口，不调用登录、解密或代理取流接口，也不向公共聚合 API 发送关键词。

汽水和跟随音乐设置的 B 站语音需要 `music.voice_source = "local"`。原站链接不是 QQ 音乐卡片，也不表示歌曲已在聊天内播放。

网易云和 QQ 音乐的语音与音乐卡片模式：

| 模式 | 说明 |
|------|------|
| `voice` | 插件获取音频 URL。默认由 MaiBot 下载 MP3 到共享缓存，NapCat 读取本地文件并上传为语音消息 |
| `card` | QQ 音乐和网易云共用插件的签名接口，由 OneBot HTTP 直发签好的 Ark。不配置签名接口时，网易云继续发送 `type=163` 的 `music` 段，由协议端处理；QQ 音乐可播卡需要配置签名接口。 |

#### 卡片签名

在 WebUI 的「卡片签名」或 `[card_sign]` 中填写自有签名服务的完整地址和可选的 Bearer Token。旧版 `[qq]` 下的签名地址和令牌在配置升级时迁移；已有 `[card_sign]` 时以新配置为准。插件不内置公共签名地址，也无需修改协议端的 `musicSignUrl`。

签名接口接受 `POST` JSON，根据 `type` 处理两种请求：

- **可播卡**：`type="custom"`，另带 `url`、`audio`、`title`、`image`、`singer`，兼容原有 QQ 音乐签名请求格式。QQ 音乐搜索仍需配置 `qq.uin` 和 `qq.qqmusic_key`；网易云通过歌曲详情获取封面，使用可用的音频直链。
- **图文跳转卡**：`type="ark"`，`ark` 是待签名的完整卡片对象。仅在开启 `card_sign.sign_link_cards` 时请求该类型，已有签名服务需支持该请求格式。

签名服务须返回带 `config.token` 的完整 Ark JSON（也接受 JSON 字符串封装）。插件只向签名接口发送卡片内容和签名接口的 Bearer Token，不发送平台 Cookie 或 OneBot Token。可播卡请求包含播放直链，请只配置可信服务。

插件通过当前 QQ 账号的 OneBot HTTP 服务原样发送签好的 Ark，不写入 MaiBot 聊天历史。没有可用音源或签名、发送失败时会报错，不改发未签名卡片。卡片模式不会下载音频或写入音频缓存。

#### 图文跳转卡

设置 `music.play_mode = "link_card"` 后，网易云、QQ 音乐、汽水、B 站和酷狗均发送图文跳转卡，点击打开原站，不能在 QQ 内直接播放；单独设置 B 站语音或视频时，B 站不跟随此模式。QQ 搜索结果带专辑标识时，卡片会带上专辑封面。

默认直接发送未签名的图文跳转卡；开启「签名图文跳转卡」后，五个平台的跳转卡均先走同一签名接口。两种方式均通过 `napcat.http_url` 发送 OneBot `json` 段，不下载音频。该地址必须指向当前 QQ 账号所在的 NapCat 或 SnowLuma 的 **OneBot HTTP 服务**，并填写对应 `napcat.http_token`。直发消息不写入 MaiBot 聊天历史。此模式只改变发送方式，各平台的搜索和授权要求不变。

### B 站登录与发送方式

在 WebUI 的「B 站 → B 站发送方式」中单独选择**音频（语音）**或**视频**，也可保持**跟随音乐设置**，沿用全局发送方式。此选项只影响 B 站，适用于点歌命令、LLM 点歌和开启的自动链接解析。

单独选择音频或视频时都会使用共享缓存，不受全局音频来源设置影响。视频模式只使用完整的单段 MP4，按指定分 P 发送视频消息，而不是视频链接。适配器必须支持视频段并能读取缓存；没有可用的完整 MP4 或发送失败时会报错，不改发语音或链接。

充电专属投稿：在浏览器登录**已具有该投稿观看权限**的账号，从 `bilibili.com` 的 Cookie 中复制 `SESSDATA` 值到 WebUI「B 站 → 登录凭证（SESSDATA）」，保留原有百分号编码。不需要粘贴整段 Cookie，也不要把凭据发到聊天里。搜索没收录该投稿时，可直接使用其 BV 链接点歌。

插件只向 B 站官方投稿和取源接口使用 `SESSDATA`。没有明确观看权、只返回试看流或没有支持的完整音视频格式时不发送；付费合集等其他付费类型仍应在原站观看。原站链接和图文卡不会把机器人的登录态交给接收者。

### 音视频本地缓存

使用本地缓存时，MaiBot 会先下载到 `cache_storage_dir`（网易云和 QQ 音乐语音为 MP3，汽水和 B 站语音为 M4A，B 站视频为 MP4），再将 `cache_napcat_dir` 下的对应路径发送给适配器。请使用插件专用缓存目录。缓存命中会刷新使用时间；默认容量 1GB、有效期 24 小时。

MaiBot 和 NapCat 必须能读取同一份缓存文件：

- **同机非 Docker**：将 `cache_storage_dir` 和 `cache_napcat_dir` 配置为同一个绝对路径。
- **NapCat 使用 Docker**：给 NapCat 服务增加只读 volume：

```yaml
volumes:
  - /root/maimai/MaiBot/data/music_cache:/app/music_cache:ro
```

- **MaiBot 和 NapCat 都使用 Docker**：两个服务挂载同一个宿主机目录；MaiBot 挂载为可写，NapCat 挂载为只读。
- **远程 NapCat**：本地路径无法跨主机读取，应将 `music.voice_source` 改为 `"remote"`，或使用共享文件系统。

本地缓存只接受经过格式校验的 MP3，不会将 FLAC/M4A 内容改名为 `.mp3`。

**网易云音乐：**
1. 在浏览器中登录 [music.163.com](https://music.163.com/)
2. 打开浏览器开发者工具（F12）→ Application → Cookies
3. 找到 `MUSIC_U` 和 `__csrf` 两个字段的值
4. 填入对应配置项

**QQ音乐：**
1. 在浏览器中登录 [y.qq.com](https://y.qq.com/)
2. 打开浏览器开发者工具（F12）→ Application → Cookies
3. 找到 `uin` 和 `qqmusic_key` 两个字段的值
4. 填入对应配置项

## 支持的音乐链接格式

### 网易云音乐
- `https://music.163.com/#/song?id=12345`
- `https://music.163.com/song?id=12345`
- `https://music.163.com/m/song?id=12345`
- `https://y.music.163.com/m/song?id=12345`（卡片 jumpUrl）
- `https://163cn.tv/xxx`（短链接，自动解析）

### QQ音乐
- `https://y.qq.com/n/ryqq/songDetail/001ABC`
- `https://y.qq.com/n/m/detail/song/001ABC`
- `https://i.y.qq.com/v8/playsong.html?songmid=001ABC`（卡片 jumpUrl）
- `https://c6.y.qq.com/base/fcgi-bin/u?__=xxx`（短链接，自动解析）

### 汽水音乐、B站、酷狗音乐
- 汽水：`https://www.qishui.com/share/track?track_id=123456`、`music.douyin.com/qishui/share/track` 及汽水单曲短链（`qishui.douyin.com/s/…`）。
- B站：`https://www.bilibili.com/video/BV1GJ411x7h7/`、`av` 视频号链接和 `b23.tv` 视频短链。支持 `?p=2` 等分 P 参数。
- 酷狗：`kugou.com/song/…`、`m.kugou.com/share/song.html` 中含歌曲 hash 的链接及能跳转到单曲页的酷狗短链。
- 歌单、专辑、直播和汽水 UGC 视频链接不是单曲，不会被作为歌曲解析。

## 安装

1. 将插件目录放入 `plugins/maibot-music/`
2. 首次安装时，将 `config.example.toml` 复制为 `config.toml` 并按部署环境填写配置
3. 在 WebUI 中启用插件，或在 `config.toml` 中设置 `plugin.enabled = true`
4. 重启 MaiBot 或通过 WebUI 热加载插件

## 依赖

- `httpx >= 0.27.0`（MaiBot 已内置）
- `cryptography >= 42.0.0`（用于网易云 eapi 加密，支持付费歌曲）

## 故障排查

- **搜索无结果**：检查网络连接，部分 API 可能需要代理
- **搜索报错**：完整错误会持续追加到 `data/plugins/github.pan-ice.music/log/error.log`；该文件不会自动轮转或清理，且不记录正常运行日志
- **语音音频未发送**：音乐平台可能未返回可用音频 URL；请结合日志中的业务码确认登录态、版权限制或接口响应异常
- **链接未被识别**：确认链接格式与上述支持的格式一致
- **音乐卡片未被解析**：确认 NapCat 开启了 HTTP API，且 `napcat.http_url` 配置正确。当前配置模板使用端口 9999

## 安全说明

### 短链接解析

解析短链使用不含平台登录凭据的直连客户端。首个请求及后续每次跳转必须属于该平台的已知主机，不会跟随跨平台或非白名单跳转。B 站音视频和汽水音轨也只从各自允许的 HTTPS CDN 下载，下载请求不携带账号 Cookie。

### NapCat 数据访问

当 `napcat.http_url` 已配置且 `music.auto_parse_card` 开启时，插件会调用 NapCat 的 `/get_msg` HTTP API 获取消息的原始 JSON 结构（含 `json` 段），以从中提取音乐卡片的 `jumpUrl` 精确解析歌曲 ID。这意味着插件可以读取适配器转换后纯文本之外的完整消息结构。此行为依赖 NapCat HTTP API 的访问权限，且不在 `_manifest.json` 的 `capabilities` 声明范围内（NapCat API 不由 MaiBot Host 管控）。

## 贡献者

感谢以下贡献者为本插件提交改进：

- [Alnnt](https://github.com/Alnnt) — 自定义命令前缀、多首结果自动选择第一首、QQ音乐发送卡片
- [oversk7](https://github.com/oversk7) — 修复 Tool 调用播放失败的多个问题

欢迎通过 Pull Request 贡献代码。
