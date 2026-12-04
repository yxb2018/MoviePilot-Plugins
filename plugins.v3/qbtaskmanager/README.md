# QB任务管理（QbTaskManager）· MoviePilot V3 插件

在 MoviePilot 里直接管 qBittorrent 任务，并自动给 H&R 站点的种子打标签。

MP 原生「下载管理」只展示下载中的种子，做种中 / 已暂停 / 出错的任务没有统一入口。本插件拉取
qB 全量任务，用一个页面把常用操作补齐。

---

## 功能

**任务列表**

- 统计卡：总数 / 下载中 / 做种中 / 已暂停 / 错误
- 状态筛选（全部 / 下载中 / 做种中 / 已暂停 / 错误）、分页
- 每行：任务名、大小、站点、分类、状态、进度条、上下行速度、分享率、做种时长、标签
- 底栏：当前页/总页数、条目数、全量上下行总速度

**常用操作**

- 单任务开始 / 暂停
- 单任务限速（1M / 不限）、全局限速（不限 / 1M / 5M / 10M）
- 全部开始 / 全部暂停
- 删除任务：默认关闭，需在配置里显式打开「允许页面删除任务」，且只删任务不删文件

**H&R 自动标签**

- 定时（默认每 10 分钟）扫描 qB 全量任务，按 **tracker 域名**反查 MP 已配置站点
- 命中 `hr_sites` 且尚无标签的种子，自动追加 `hr_tag` 标签
- 页面上可手动触发一次扫描
- **每个种子只打一次标签**：打过的 hash 记在插件数据目录，之后即使 H&R 助手把标签摘掉
  （种子满足做种要求后它会摘标），本插件也不会再打回去——否则会形成
  「打标 → 判定已满足 → 摘标 → 再打标」的死循环，并且每轮都重复推送通知

**为什么不靠下载事件判站点**

MP 原生 H&R 助手靠 `EventType.DownloadAdded` 里的 `TorrentInfo.site` 判站点，而 RSS 直接下载
（订阅动作设为「下载」）构造的 `TorrentInfo` 不带站点，会被判定为「站点 None，没有启用 H&R 管理，跳过处理」。
本插件改为从种子自身的 `tracker` / `magnet_uri` 反查，RSS 直下的种子同样能识别；打上标签后，
H&R 助手的「按标签补录」路径（不校验站点白名单）会在下一轮把它纳入管理。

---

## 安装

1. 把仓库加入 `PLUGIN_MARKET`：`https://github.com/yxb2018/MoviePilot-Plugins`
2. 插件市场搜索「QB任务管理」安装
3. 进插件配置，勾选启用、选站点，保存

## 配置

| 配置 | 默认 | 作用 |
|------|------|------|
| enabled | 关 | 启用插件 |
| downloader | 空=自动 | qBittorrent 下载器实例（自动读取 MP 下载器配置，只有一个时留空即可） |
| page_size | 20 | 每页任务数（5–200） |
| allow_delete | 关 | 允许页面删除任务（只删任务，不删文件） |
| hr_enabled | 开 | 启用 H&R 自动标签 |
| hr_tag | `H&R` | 追加的标签名，需与 H&R 助手识别的一致 |
| hr_sites | 空 | H&R 站点多选（取 MP 站点列表里的站点名） |
| hr_cron | `*/10 * * * *` | 扫描周期（cron，非法表达式回退每 10 分钟） |

> `hr_sites` 建议填 H&R 助手里配置的那几个站点，两边保持一致。
> 扫描只追加标签，**不会暂停、限速或删除任务**。

---

## 接口

除页面交互接口外，另有一个诊断接口（登录态）：

```http
GET /api/v1/plugin/QbTaskManager/diag
```

返回站点索引的字段名与脱敏样例、站点域名映射数量、种子字段清单、tracker host 统计。
站点识别不出东西时先看这个。**不返回 cookie / rss passkey / token 等凭据。**

---

## 站点识别规则

1. 取 `torrent["tracker"]` 的 host
2. 取 `torrent["magnet_uri"]` 里所有 `tr=` 参数的 host
3. 命中站点主域或其子域即算命中（`tracker.ptchdbits.co` → `ptchdbits.co`）
4. tracker 域名与站点主域不一致时走内置别名：

| tracker host | 归到站点域 |
|---|---|
| `tracker.cinefiles.info` | `audiences.me`（观众） |
| `chdbits.xyz` | `ptchdbits.co`（彩虹岛） |
| `rainbowisland.co` | `ptchdbits.co`（彩虹岛） |

> 坑：宿主 `SitesHelper().get_indexers()` 返回的 `domain` 字段是**完整 URL**
> （`https://ptchdbits.co/`），不是裸域名。插件内部先取 hostname 再比对，
> 直接当裸域名用会导致所有 tracker 都匹配不上。

---

## 已知限制

MP 的插件页面是 Vuetify JSON 渲染（`PageRender.vue`），没有弹窗文本输入控件，因此：

- 不能改分类、不能改保存路径
- 不能添加种子
- 没有 peer / tracker 明细
- 单任务限速只能上下行同值（qB 模块 `change_torrent` 支持分离，但页面没有输入框）

这些仍需去 qB 原生 WebUI 操作。另外，`magnet_uri` 里没有 tracker 的种子（约 1/4，多为死种）
识别不出站点，站点列显示 `-`，也不会被 H&R 扫描命中。

---

## 与其它插件的联动

- **HitAndRun（H&R助手）**：本插件打标签 → 助手按标签补录 → 纳入 H&R 管理
- **DownloadsCleaner**：`H&R` 默认就在它的保护标签里，带此标签的种子不会被清理

---

## 合规

- 只经宿主稳定 SDK 访问数据：`app.sdk.services.DownloaderHelper`、`app.sdk.network.SitesHelper`、
  `app.sdk.plugin._PluginBase`、`app.sdk.logging.logger`
- 不 import `app.db.models`，不直接改宿主数据库
- 破坏性操作（删除）默认关闭，且只删任务不删文件
- 删除类动作只走 POST，避免浏览器预取误触发
