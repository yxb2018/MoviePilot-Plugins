# QB任务管理（QbTaskManager）· MoviePilot V3 插件

在 MoviePilot 里直接管 qBittorrent 任务，并**内置一整套 H&R 管理**——打标、判定、摘标、告警、
记录清理全部在本插件内闭环，不再需要 H&R 助手。

MP 原生「下载管理」只展示下载中的种子，做种中 / 已暂停 / 出错的任务没有统一入口。本插件拉取
qB 全量任务，用一个页面把常用操作补齐；同时接管 H&R 生命周期，避免两个插件抢同一个标签。

---

## 功能

### 任务列表

- 统计卡：总数 / 下载中 / 做种中 / 已暂停 / 错误
- 状态筛选（全部 / 下载中 / 做种中 / 已暂停 / 错误）、分页
- 每行：任务名、大小、站点、分类、状态、进度条、上下行速度、分享率、做种时长、标签
- 底栏：当前页/总页数、条目数、全量上下行总速度

### 常用操作

- 单任务开始 / 暂停
- 单任务限速（1M / 不限）、全局限速（不限 / 1M / 5M / 10M）
- 全部开始 / 全部暂停
- 删除任务：默认关闭，需在配置里显式打开「允许页面删除任务」，且只删任务不删文件

### H&R 管理（v2.0.0 新增，替代 H&R 助手）

页面顶部可切换「任务列表 / H&R 管理」两个视图。H&R 管理视图含 5 张统计卡
（总记录 / 进行中 / 已满足 / 需要做种 / 已过期）和一张明细表：种子、站点、状态、
做种（已做/所需）、分享率、截止与剩余天数。

**五种状态**

| 状态 | 含义 |
|------|------|
| 待确认 | 记录已建但尚未拿到下载器数据 |
| 进行中 | 已纳入管理，做种时长与分享率均未达标 |
| 已满足 | 做种时长达标 **或** 分享率达标签，已自动摘掉 `H&R` 标签 |
| 需要做种 | 种子已被删除，但删除时还没达标 |
| 已过期 | 超过截止天数仍未达标 |

**判定规则**（与 H&R 助手一致）

```
做种时长 > (hr_duration + hr_additional) 小时   或   分享率 > hr_ratio
```

满足其一即达标，立刻摘掉 `H&R` 标签并记下达成时间。
截止时间 = **开始做种的时间**（qB 的 `completion_on`，即下载完成时刻；缺失时回退添加时间）+ `hr_deadline_days` 天。

**记录清理**：已满足且达成时间超过 `hr_cleanup_days` 天 → 删；已删除且删除时间超过同样天数 → 删。
`hr_cleanup_days <= 0` 表示永久保留。

**通知**：每轮检查后按类别汇总推送（任务加入 / 移出 / 已完成 / 已过期 / 需要做种 / 种子已删除），
每类最多列 10 条，其余合并成「其余 N 个略」，不会逐条刷屏。

**站点级参数覆盖**：不同站点 H&R 要求不一样时，在 `hr_site_overrides` 里按站点名单独设，
未填的字段回落到全局默认：

```json
{
  "彩虹岛": {"hr_duration": 168, "hr_deadline_days": 21},
  "北洋园": {"hr_ratio": 1.5}
}
```

### 为什么不靠下载事件判站点

MP 原生 H&R 助手靠 `EventType.DownloadAdded` 里的 `TorrentInfo.site` 判站点，而 RSS 直接下载
（订阅动作设为「下载」）构造的 `TorrentInfo` 不带站点，会被判定为「站点 None，没有启用 H&R 管理，跳过处理」。
本插件改为从种子自身的 `tracker` / `magnet_uri` 反查，RSS 直下的种子同样能识别。

### 与 H&R 助手的关系

v1.x 的做法是「本插件只打标，判定与摘标交给 H&R 助手」，结果两边抢标签：助手达标摘标、本插件下一轮
按站点又打回去，形成「打标 → 已满足 → 摘标 → 再打标」死循环并重复通知。v1.1.0 用「按 hash 只打一次」
缓解，v2.0.0 直接把判定权收回来——**摘标的人就是打标的人**，冲突从根上消失。

> 如果仍然启用 H&R 助手，两边都会给同批种子打 `H&R` 标签、各自推送通知，但不会再互相拉扯
> （都只在达标时摘标）。建议只留一个，推荐留本插件。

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
| hr_enabled | 开 | 启用 H&R 管理 |
| hr_tag | `H&R` | 使用的标签名 |
| hr_sites | 空 | 需要 H&R 管理的站点多选（取 MP 站点列表里的站点名） |
| hr_cron | `*/5 * * * *` | 检查周期（cron，非法表达式回退每 5 分钟） |
| hr_duration | 144 | 站点要求的 H&R 做种小时数 |
| hr_additional | 24 | 在 H&R 要求之上额外多做的种（小时） |
| hr_ratio | 99 | 分享率达标线，超过即算完成（99 视为「只能靠时长」） |
| hr_deadline_days | 14 | 多少天内必须达标（从开始做种起算），超期标记已过期 |
| hr_cleanup_days | 7 | 已满足 / 已删除记录保留天数，≤0 不清理 |
| hr_notify | always | 通知模式：always 全推 / on_error 只推异常 / none 关闭 |
| hr_notify_channels | 空 | 通知渠道多选（自动读取 MP 已启用的渠道），空 = 系统默认路由 |
| hr_site_overrides | 空 | 站点级参数覆盖，JSON，见上文 |

> 默认值取自 H&R 助手 `hr_duration=144 / additional_seed_time=24 / hr_ratio=99 /
> hr_deadline_days=14 / auto_cleanup_days=7`，从助手迁移过来直接沿用即可。
> 扫描只打标 / 摘标，**不会暂停、限速或删除任务**。

---

## 接口

页面交互接口之外，另有诊断接口（登录态）：

```http
GET /api/v1/plugin/QbTaskManager/diag
```

返回站点索引的字段名与脱敏样例、站点域名映射数量、种子字段清单、tracker host 统计。
站点识别不出东西时先看这个。**不返回 cookie / rss passkey / token 等凭据。**

```http
POST /api/v1/plugin/QbTaskManager/hr/check
```

手动触发一次完整 H&R 检查（等同定时任务）。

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

> 别名按**域名后缀**匹配，`tracker.rainbowisland.co`、`announce.rainbowisland.co` 都能命中。
>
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
- H&R 记录不能逐条编辑/删除，只能靠自动清理或改配置重来

这些仍需去 qB 原生 WebUI 操作。另外，`magnet_uri` 里没有 tracker 的种子（约 1/4，多为死种）
识别不出站点，站点列显示 `-`，也不会被 H&R 管理纳入。

### 下载器不可用时的退避（v2.0.8）

qB 进程没起来时，宿主每次调用下载器都会抛一条 ERROR。插件侧做了退避：

- 连续失败 3 次后进入退避，改为每 30 分钟探测一次（qB 离线 4 小时约 4 条错误，而不是 48 条）
- qB 恢复后自动重置计数，并打印一条恢复日志
- 页面上的「立即检查」始终强制执行，不受退避影响（可随时确认下载器状态）
- 退避期间的日志为 debug 级别，不刷屏

---

## 与其它插件的联动

- **DownloadsCleaner**：`H&R` 默认就在它的保护标签里，带此标签的种子不会被清理；
  达标后标签被本插件摘掉，即恢复可清理
- **HitAndRun（H&R助手）**：功能已由本插件内置，建议停用，避免重复通知

---

## 合规

- 只经宿主稳定 SDK 访问数据：`app.sdk.services.DownloaderHelper`、`app.sdk.network.SitesHelper`、
  `app.sdk.plugin._PluginBase`、`app.sdk.logging.logger`、`app.schemas.types.MessageType`
- 不 import `app.db.models`，不直接改宿主数据库
- 破坏性操作（删除）默认关闭，且只删任务不删文件
- 删除类动作只走 POST，避免浏览器预取误触发

---

## 开发踩坑（写 MP V3 插件页面时踩过的）

1. **接口响应必须是严格三键信封** `{"success": bool, "message": str, "data": any}`。
   宿主前端会校验：键必须**恰好**这三个，`success` 是 bool、`message` 是 str、`data` 存在。
   返回 `{"success": true}` 这种两键/一键结构，点任何按钮都会弹「服务器返回了无效响应」。
2. **`delete_torrents_tag` 删的是全局标签**（qB 的 `deleteTags`），会把标签从所有种子上一并摘掉。
   只摘单个种子要用 `remove_torrents_tag(ids=[hash], tag=...)`（qB 的 `removeTags`）。
3. **`SitesHelper().get_indexers()` 的 `domain` 是完整 URL**，要先取 hostname 再比对。
4. **`get_torrents()` 返回 `(list, error)` 二元组**，别当成单个列表用。
5. 通知走 `post_message` 时，若渠道异常会重试十几秒甚至更久，**不要放在 HTTP 请求线程里**，
   否则反代（Lucky/Nginx）会 504，看起来像接口挂了。
6. **通知渠道的值是小写**：`ServiceConfigHelper.get_notification_configs()` 返回的 `type`
   是 `telegram` / `wechat` 这样的小写，而 `NotificationChannel.Telegram` 枚举成员名是大写。
   硬编码一张大写键的映射表会静默查不到、回落系统默认路由（表面看像「渠道选择没生效」）。
   按枚举成员名和值做大小写不敏感匹配才稳。

