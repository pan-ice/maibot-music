# 音乐平台登录态续期调查

网易云音乐、QQ 音乐、B 站和酷狗音乐的 Cookie 自动续期均为**测试项**，配置见 [README](../README.md)。本文基于 2026-12-07 的接入调查和插件实现，四个平台的续期流程尚未完成真实账号验证，平台也可能调整接口。

## B 站

插件参照 [bili-sync 的网页凭证实现](https://github.com/amtoaer/bili-sync/blob/main/crates/bili_sync/src/bilibili/credential.rs)，使用同一会话的 `SESSDATA`、`bili_jct` 和 `ac_time_value`。`/cookie/info` 返回需要刷新后，向官网取 `refresh_csrf`，经 `/cookie/refresh` 换发 Cookie 和刷新令牌。先安装并保存新凭证，再使用新会话向 `/confirm/refresh` 确认旧令牌；下一次使用换发后的整组字段。只填 `SESSDATA` 仍可照常取源，不会启动续期任务。

## QQ 音乐

插件参照 [QQMusicApi 的刷新实现](https://github.com/L-1124/QQMusicApi/blob/main/qqmusic_api/modules/login.py)，按登录类型向 `music.login.LoginServer.Login` 发送同次登录的刷新字段。仅接受与配置账号一致的新 `musickey`，并替换搜索和取源所用的凭证。只填 `uin` 和 `qqmusic_key` 不会启动续期任务。搜索返回 `module_code=2001` 不单独触发续期，也不能据此断言 Cookie 一定已过期。

## 网易云音乐

插件直接向网易云发送 `/eapi/login/token/refresh`，从响应 Cookie 中读取新 `MUSIC_U`。参考 [API Enhanced 的刷新实现](https://github.com/NeteaseCloudMusicApiEnhanced/api-enhanced/blob/main/module/login_refresh.js)，但不依赖该项目作为运行时服务。该项目的[登录文档](https://github.com/NeteaseCloudMusicApiEnhanced/api-enhanced/blob/main/public/docs/home.md#刷新登录)注明这一入口不支持二维码登录的 Cookie；插件没有承诺所有登录方式均可续期。

## 酷狗音乐

插件参照[酷狗官网登录脚本](https://staticssl.kugou.com/common/js/min/login/kguser.v2.min.js?20190111)，用网页 `KuGoo` 向 `/v1/autologin` 尝试自动登录。官网脚本里的 24 小时是触发阈值，不是 Cookie 有效期。插件只接受官网在响应 Cookie 中实际换发，且账号匹配、包含令牌的 `KuGoo`；不从成功状态或空响应推断已经续期。真实账号能否取得新 `KuGoo` 尚未验证。

[官网用户信息脚本](https://staticssl.kugou.com/common/js/min/npm/getBaseInfo.min.js)读取 `KuGoo` 内的账号和令牌，`kg_mid`、`kg_dfid` 是单独的设备标识。插件不要求额外填写 App 的 `userid`、`token`，也不将 App 凭证当作网页 `KuGoo`。

## 存储与验证

平台续期独立调度，换发的凭证保存到对应的插件数据文件，不回写配置。会话记录与手填配置的完整来源指纹绑定。控制台补充同一次登录的信息时，会先登记补充后配置的指纹和应合并的字段名。热重载或重启时，只有精确匹配的配置才能恢复该记录，平台已换发的值优先。更换登录不会建立这样的绑定。

会话文件不存在时，插件从当前配置开始续期。文件无法读取或匹配的记录格式错误时，控制台显示错误，插件暂停该平台的续期并定时重试读取，避免用旧配置覆盖已换发的凭证。

写盘失败会重试保存本次换发的凭证，保留原换发时间。重载或卸载时，插件会等待正在进行的写入结束，处于重试等待中的记录会再保存一次。只有保存成功才会确认 B 站旧令牌。确认超时会重试确认，下一轮检查若无需换发，仍保留未确认状态。旧令牌不会另行写入会话文件，停止任务后无法恢复未完成的确认。

所有续期请求直连平台官方接口。登录失效、内容权益不足和临时接口错误是不同情况，不把单曲取源失败当作登录过期。

自动化验证使用模拟凭证和响应，不代表真实账号一定会换发。实测需使用自己的账号，分别确认平台实际返回的新凭证、插件重启后能继续使用，以及点歌或取源是否识别更新后的登录态。不要分享凭证、会话文件或含凭证的截图。
