"""
QB任务管理：在 MoviePilot 内管理 qBittorrent 任务，并内置 H&R 管理（承接 H&R 助手的职责）。

设计要点：
1. 页面走 Vuetify JSON，交互通过 get_api() 注册的接口 + PageRender 的 events 触发，点完自动刷新；
2. 任务数据直接取 qB 原始字段（tracker / ratio / seeding_time / uploaded 等），
   不复用宿主 DownloaderTorrent 投影，避免字段缺失；
3. H&R 判定不依赖下载事件里的 TorrentInfo.site（RSS 直下时该字段为空），
   改为按 tracker 域名反查站点；
4. H&R 管理状态（进行中/已满足/需要做种/已过期）由本插件自己维护，不再依赖 H&R 助手：
   打标与摘标、期限判定、删除告警、记录清理、通知都在本插件内闭环，
   因此不存在「本插件打标 / 助手摘标」互相拉扯的问题。
"""

import json
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from apscheduler.triggers.cron import CronTrigger

from app.schemas.types import MessageType, NotificationChannel
from app.sdk.logging import logger
from app.sdk.network import SitesHelper
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper, ServiceConfigHelper

# qB 状态归一：不同版本 paused/stopped 命名并存
_STATE_DOWNLOADING = {
    "downloading", "stalleddl", "metadl", "forceddl", "forcedmetadl",
    "queueddl", "checkingdl", "checkingresumedata", "allocating",
}
_STATE_SEEDING = {
    "uploading", "stalledup", "forcedup", "queuedup", "checkingup",
}
_STATE_PAUSED = {
    "pauseddl", "pausedup", "stoppeddl", "stoppedup",
}
_STATE_ERROR = {"error", "missingfiles"}

_STATE_LABEL = {
    "downloading": "下载中",
    "seeding": "做种中",
    "paused": "已暂停",
    "error": "错误",
    "other": "其他",
}

# tracker 域名与站点主域不一致时的别名映射
_TRACKER_ALIAS = {
    "tracker.cinefiles.info": "audiences.me",
    "chdbits.xyz": "ptchdbits.co",
    "rainbowisland.co": "ptchdbits.co",
}

# H&R 任务状态（对齐 H&R 助手的语义，去掉本插件用不到的封禁/警告类）
_HR_PENDING = "pending"
_HR_IN_PROGRESS = "in_progress"
_HR_COMPLIANT = "compliant"
_HR_NEEDS_SEEDING = "needs_seeding"
_HR_OVERDUE = "overdue"

_HR_LABEL = {
    _HR_PENDING: "待确认",
    _HR_IN_PROGRESS: "进行中",
    _HR_COMPLIANT: "已满足",
    _HR_NEEDS_SEEDING: "需要做种",
    _HR_OVERDUE: "已过期",
}
_HR_COLOR = {
    _HR_PENDING: "secondary",
    _HR_IN_PROGRESS: "info",
    _HR_COMPLIANT: "success",
    _HR_NEEDS_SEEDING: "warning",
    _HR_OVERDUE: "error",
}

# 通知模式
_NOTIFY_MODES = ("always", "on_error", "none")

_NOTIFY_LABEL = {
    "always": "全部通知",
    "on_error": "仅异常通知",
    "none": "不通知",
}



def _seed_since_of(torrent: Any, fallback: float) -> float:
    """H&R 期限起算点：下载完成（开始做种）的时刻。

    qB 对尚未下载完成的种子 completion_on 返回 -1（部分版本 -3600），非 0 真值会
    骗过 or 回退链，导致 seed_since=-1、截止时间落在 1970 年、种子被立即判已过期。
    因此这里只接受 > 0 的值：completion_on -> added_on -> fallback。
    """
    for key in ("completion_on", "added_on"):
        value = _to_float(torrent.get(key))
        if value > 0:
            return value
    fb = _to_float(fallback)
    return fb if fb > 0 else time.time()


def _ok(data: Any = None, message: str = "") -> Dict[str, Any]:
    """插件接口的成功信封。

    宿主前端（PageRender）会校验响应信封：键必须**恰好**是 success / message / data 三个，
    且 success 为 bool、message 为 str、data 存在。少一个键就弹「服务器返回了无效响应」。
    """
    return {"success": True, "message": message, "data": data}


def _fail(message: str, data: Any = None) -> Dict[str, Any]:
    """插件接口的失败信封，同上。"""
    return {"success": False, "message": message, "data": data}


def _to_float(value: Any, default: float = 0.0) -> float:
    """安全转 float，空值/非法值回退默认。"""
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_overrides(value: Any) -> Dict[str, Dict[str, Any]]:
    """解析站点覆盖配置（JSON 文本或 dict）。

    形如 {"彩虹岛": {"hr_duration": 168, "additional_seed_time": 24}}，
    解析失败按空处理并记日志，不影响主流程。
    """
    if not value:
        return {}
    data = value
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except Exception as err:
            logger.warning(f"QB任务管理：站点覆盖配置不是合法 JSON，已忽略 {err}")
            return {}
    if not isinstance(data, dict):
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    for site, conf in data.items():
        if isinstance(conf, dict):
            result[str(site).strip()] = conf
    return result


def _fmt_ts(ts: Any) -> str:
    """时间戳转 年-月-日 时:分。"""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return "-"


def _fmt_size(num: Any) -> str:
    """字节数转可读大小。"""
    try:
        value = float(num or 0)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f}{unit}" if unit != "B" else f"{int(value)}B"
        value /= 1024
    return f"{value:.1f}TB"


def _fmt_speed(num: Any) -> str:
    """速度（字节/秒）转可读文本。"""
    try:
        value = float(num or 0)
    except (TypeError, ValueError):
        return "0"
    if value <= 0:
        return "0"
    for unit in ("B/s", "KB/s", "MB/s", "GB/s"):
        if value < 1024 or unit == "GB/s":
            return f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}GB/s"


def _fmt_duration(seconds: Any) -> str:
    """秒数转 天/时/分。"""
    try:
        value = int(float(seconds or 0))
    except (TypeError, ValueError):
        return "-"
    if value <= 0:
        return "-"
    days, rem = divmod(value, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}天{hours}时"
    if hours:
        return f"{hours}时{minutes}分"
    return f"{minutes}分"


def _state_group(state: Any) -> str:
    """把 qB 原生状态归入展示分组。"""
    raw = str(state or "").lower()
    if raw in _STATE_DOWNLOADING:
        return "downloading"
    if raw in _STATE_SEEDING:
        return "seeding"
    if raw in _STATE_PAUSED:
        return "paused"
    if raw in _STATE_ERROR:
        return "error"
    return "other"


class QbTaskManager(_PluginBase):
    """qB 任务管理与 H&R 站点标签。"""

    plugin_name = "QB任务管理"
    plugin_desc = ("在 MoviePilot 内管理 qBittorrent 任务（统计/筛选/启停/限速/删除），"
                   "并内置 H&R 管理：按 tracker 识别 H&R 站点自动打标，跟踪做种时长与分享率，"
                   "满足后摘标、超期告警、删除告警与记录自动清理。")
    plugin_icon = "qbittorrent.png"
    plugin_version = "2.0.8"
    plugin_author = "yxb2018"
    author_url = "https://github.com/yxb2018"
    plugin_config_prefix = "qbtaskmanager_"
    plugin_order = 30
    auth_level = 1

    _enabled: bool = False
    _downloader: str = ""
    _page_size: int = 20
    _allow_delete: bool = False

    # H&R 管理
    _hr_enabled: bool = True
    _hr_tag: str = "H&R"
    _hr_sites: List[str] = []
    _hr_cron: str = "*/5 * * * *"
    _hr_duration: float = 144.0
    _hr_additional: float = 24.0
    _hr_ratio: float = 99.0
    _hr_deadline_days: float = 14.0
    _hr_cleanup_days: float = 7.0
    _hr_notify: str = "always"
    _hr_notify_channels: List[str] = []
    _hr_site_overrides: Dict[str, Dict[str, Any]] = {}

    # 下载器不可用时的退避状态：连续失败后降低探测频率，
    # 避免下载器长时间离线时宿主每轮都抛一条 ERROR 刷屏
    _hr_fail_count: int = 0
    _hr_probe_after: float = 0.0
    _HR_FAIL_THRESHOLD: int = 3
    _HR_PROBE_SECONDS: float = 1800.0

    # 页面视图：tasks（任务列表）/ hr（H&R 管理）
    _filter: str = "all"
    _page: int = 0
    _view: str = "tasks"

    # 插件为单实例运行，类级锁即可满足串行化需求
    _lock = threading.Lock()

    # ------------------------------------------------------------------ 生命周期

    def init_plugin(self, config: Optional[dict] = None) -> None:
        """读取配置，允许重复调用。"""
        config = config or {}
        self._enabled = bool(config.get("enabled"))
        self._downloader = str(config.get("downloader") or "").strip()
        try:
            self._page_size = max(5, min(int(config.get("page_size") or 20), 200))
        except (TypeError, ValueError):
            self._page_size = 20
        self._allow_delete = bool(config.get("allow_delete"))

        self._hr_enabled = bool(config.get("hr_enabled", True))
        self._hr_tag = str(config.get("hr_tag") or "H&R").strip() or "H&R"
        sites = config.get("hr_sites") or []
        if isinstance(sites, str):
            sites = [item.strip() for item in sites.split(",") if item.strip()]
        self._hr_sites = [str(item).strip() for item in sites if str(item).strip()]
        self._hr_cron = str(config.get("hr_cron") or "*/5 * * * *").strip() or "*/5 * * * *"
        self._hr_duration = _to_float(config.get("hr_duration"), 144.0)
        self._hr_additional = _to_float(config.get("hr_additional"), 24.0)
        self._hr_ratio = _to_float(config.get("hr_ratio"), 99.0)
        self._hr_deadline_days = _to_float(config.get("hr_deadline_days"), 14.0)
        self._hr_cleanup_days = _to_float(config.get("hr_cleanup_days"), 7.0)
        notify = str(config.get("hr_notify") or "always").strip()
        self._hr_notify = notify if notify in _NOTIFY_MODES else "always"
        channels = config.get("hr_notify_channels") or []
        if isinstance(channels, str):
            channels = [item.strip() for item in channels.split(",") if item.strip()]
        self._hr_notify_channels = [str(item).strip() for item in channels if str(item).strip()]
        self._hr_site_overrides = _parse_overrides(config.get("hr_site_overrides"))

        self._filter = "all"
        self._page = 0
        self._view = "tasks"

    # ------------------------------------------------------------------ H&R 记录存取

    def _data_file(self, name: str):
        """插件数据文件路径（重装不丢）。"""
        try:
            return self.get_data_path() / name
        except Exception:
            return None

    def _load_tasks(self) -> Dict[str, Dict[str, Any]]:
        """读取 H&R 任务记录，读取失败按空处理。"""
        path = self._data_file("hr_tasks.json")
        if not path or not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    str(key): value
                    for key, value in data.items()
                    if isinstance(value, dict)
                }
        except Exception as err:
            logger.warning(f"QB任务管理：读取 H&R 记录失败 {err}")
        return {}

    def _save_tasks(self, tasks: Dict[str, Dict[str, Any]]) -> None:
        """写回 H&R 任务记录。"""
        path = self._data_file("hr_tasks.json")
        if not path:
            return
        try:
            path.write_text(
                json.dumps(tasks, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except Exception as err:
            logger.warning(f"QB任务管理：写入 H&R 记录失败 {err}")

    def _site_conf(self, site: str) -> Dict[str, Any]:
        """站点生效的 H&R 参数：全局默认 + 站点覆盖。"""
        conf = {
            "hr_duration": self._hr_duration,
            "additional_seed_time": self._hr_additional,
            "hr_ratio": self._hr_ratio,
            "hr_deadline_days": self._hr_deadline_days,
        }
        override = self._hr_site_overrides.get(site) or {}
        for key in ("hr_duration", "additional_seed_time", "hr_ratio", "hr_deadline_days"):
            if key in override:
                conf[key] = _to_float(override.get(key), conf[key])
        return conf

    def get_state(self) -> bool:
        return self._enabled

    def stop_service(self) -> None:
        """本插件不持有长连接，无需释放资源。"""
        return None

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_service(self) -> List[Dict[str, Any]]:
        """注册 H&R 检查定时任务（打标 + 状态判定 + 清理都在这一轮完成）。"""
        if not self._enabled or not self._hr_enabled:
            return []
        try:
            trigger = CronTrigger.from_crontab(self._hr_cron)
        except Exception:
            logger.warning(f"QB任务管理：cron 表达式无效 {self._hr_cron}，回退为每 5 分钟")
            trigger = CronTrigger.from_crontab("*/5 * * * *")
        return [
            {
                "id": "QbTaskManager.HrCheck",
                "name": "QB任务管理 H&R 检查",
                "trigger": trigger,
                "func": self.hr_check,
                "kwargs": {},
            }
        ]

    # ------------------------------------------------------------------ 下载器与站点

    def _client(self):
        """获取 qB 客户端实例，失败返回 None。"""
        try:
            helper = DownloaderHelper()
            if self._downloader:
                info = helper.get_service(name=self._downloader, type_filter="qbittorrent")
            else:
                services = helper.get_services(type_filter="qbittorrent")
                info = next(iter(services.values()), None)
            return info.instance if info else None
        except Exception as err:
            logger.error(f"QB任务管理：获取下载器失败 {err}")
            return None

    @staticmethod
    def _indexer_field(indexer: Any, key: str) -> str:
        """兼容站点索引项为 dict 或对象两种形态（宿主为 Cython 扩展，版本间有差异）。"""
        value = None
        if isinstance(indexer, dict):
            value = indexer.get(key)
        else:
            value = getattr(indexer, key, None)
        return str(value or "").strip()

    def _site_map(self) -> Dict[str, str]:
        """构建 站点域名 -> 站点名 的映射。

        注意：宿主 get_indexers() 的 domain 字段实测是完整 URL（如
        https://ptchdbits.co/），不是裸域名，必须先取 hostname 再比对，
        否则任何 tracker 都匹配不上。
        """
        mapping: Dict[str, str] = {}
        try:
            for indexer in SitesHelper().get_indexers() or []:
                raw = self._indexer_field(indexer, "domain") or self._indexer_field(indexer, "url")
                name = self._indexer_field(indexer, "name")
                domain = self._domain_of(raw)
                if domain and name:
                    mapping[domain] = name
        except Exception as err:
            logger.error(f"QB任务管理：读取站点列表失败 {err}")
        return mapping

    @staticmethod
    def _domain_of(value: str) -> str:
        """把站点 domain 字段归一为裸域名，兼容 URL 与裸域名两种写法。"""
        text = str(value or "").strip().lower()
        if not text:
            return ""
        if "://" in text:
            text = urlparse(text).hostname or ""
        else:
            text = text.split("/")[0].split(":")[0]
        return text.strip(".")

    @staticmethod
    def _tracker_hosts(torrent: Any) -> List[str]:
        """从任务 tracker / magnet 中提取 host 列表。"""
        hosts: List[str] = []
        tracker = torrent.get("tracker") or ""
        if tracker:
            host = urlparse(tracker).hostname
            if host:
                hosts.append(host.lower())
        magnet = torrent.get("magnet_uri") or ""
        if magnet:
            try:
                query = parse_qs(urlparse(magnet).query)
                for item in query.get("tr", []) or []:
                    host = urlparse(item).hostname
                    if host:
                        hosts.append(host.lower())
            except Exception:
                pass
        return hosts

    @staticmethod
    def _match_alias(host: str) -> Optional[str]:
        """把 tracker 子域名（如 tracker.rainbowisland.co）归一到已知别名域名。"""
        for key, value in _TRACKER_ALIAS.items():
            if host == key or host.endswith("." + key):
                return value
        return None

    def _resolve_site(self, torrent: Any, site_map: Dict[str, str]) -> Optional[str]:
        """按 tracker 域名反查站点名。"""
        # 长域名优先，避免 abc.com 抢在 sub.abc.com 前面命中
        domains = sorted(site_map.keys(), key=len, reverse=True)
        for host in self._tracker_hosts(torrent):
            alias = self._match_alias(host)
            if alias and alias in site_map:
                return site_map[alias]
            if host in site_map:
                return site_map[host]
            for domain in domains:
                if host == domain or host.endswith("." + domain):
                    return site_map[domain]
        return None

    # ------------------------------------------------------------------ H&R 管理

    def hr_scan(self) -> Dict[str, Any]:
        """兼容旧接口名（页面上「H&R扫描」按钮），等同于一次完整检查。"""
        return self.hr_check(force=True)

    def _new_task(self, torrent_hash: str, torrent: Any, site: str, now: float) -> Dict[str, Any]:
        """新建一条 H&R 任务记录，参数按当前站点配置快照。"""
        conf = self._site_conf(site)
        return {
            "hash": torrent_hash,
            "site": site,
            "title": str(torrent.get("name") or ""),
            "added_time": now,
            # H&R 期限起算点：下载完成（开始做种）的时刻，拿不到再回退添加时间
            "seed_since": _seed_since_of(torrent, now),
            "hr_status": _HR_IN_PROGRESS,
            "hr_duration": conf["hr_duration"],
            "additional_seed_time": conf["additional_seed_time"],
            "hr_ratio": conf["hr_ratio"],
            "hr_deadline_days": conf["hr_deadline_days"],
            "ratio": _to_float(torrent.get("ratio")),
            "seeding_time": _to_float(torrent.get("seeding_time")),
            "uploaded": _to_float(torrent.get("uploaded")),
            "downloaded": _to_float(torrent.get("downloaded")),
            "deleted": False,
            "deleted_time": None,
            "met_time": None,
        }

    @staticmethod
    def _refresh_metrics(task: Dict[str, Any], torrent: Any) -> None:
        """把 qB 最新数值刷进任务记录。"""
        name = str(torrent.get("name") or "")
        if name:
            task["title"] = name
        task["ratio"] = _to_float(torrent.get("ratio"))
        task["seeding_time"] = _to_float(torrent.get("seeding_time"))
        task["uploaded"] = _to_float(torrent.get("uploaded"))
        task["downloaded"] = _to_float(torrent.get("downloaded"))
        # 兼容旧记录：首次见到时补做种起始时间，之后保持稳定不再变
        if _to_float(task.get("seed_since")) <= 0:
            task["seed_since"] = _seed_since_of(torrent, _to_float(task.get("added_time")))

    def _deadline_of(self, task: Dict[str, Any]) -> float:
        """H&R 截止时间戳 = 开始做种时间 + 期限天数。"""
        base = _to_float(task.get("seed_since"))
        if base <= 0:
            base = _to_float(task.get("added_time"))
        if base <= 0:
            base = time.time()
        return base + _to_float(task.get("hr_deadline_days"), 14.0) * 86400

    def _need_hours(self, task: Dict[str, Any]) -> float:
        """所需做种时长（小时）= H&R时间 + 附加做种时间。"""
        return _to_float(task.get("hr_duration")) + _to_float(task.get("additional_seed_time"))

    def _meets(self, task: Dict[str, Any]) -> bool:
        """做种时长达标或分享率达标，两者满足其一即视为完成 H&R。"""
        if _to_float(task.get("seeding_time")) > self._need_hours(task) * 3600:
            return True
        return _to_float(task.get("ratio")) > _to_float(task.get("hr_ratio"))

    def _tag(self, client: Any, torrent_hash: str, title: Any = "") -> bool:
        """给单个种子追加 H&R 标签。"""
        try:
            ok = client.set_torrents_tag(ids=[torrent_hash], tags=[self._hr_tag])
        except Exception as err:
            logger.warning(f"QB任务管理：添加 {self._hr_tag} 标签失败 [{torrent_hash[:8]}]：{err}")
            return False
        if ok:
            logger.info(f"QB任务管理：任务已添加 {self._hr_tag} 标签 - {title or torrent_hash[:8]}")
        return bool(ok)

    def _untag(self, client: Any, torrent_hash: str) -> bool:
        """移除单个种子的 H&R 标签。

        注意：不能用 delete_torrents_tag —— 它对应 qB 的 deleteTags，会把标签从**全局**
        删掉（连同其它进行中种子的标签一起消失），只能整批重打。这里用 removeTags 语义的
        remove_torrents_tag，只摘这一个种子。
        """
        remover = getattr(client, "remove_torrents_tag", None)
        try:
            if callable(remover):
                return bool(remover(ids=[torrent_hash], tag=self._hr_tag))
            logger.warning("QB任务管理：当前下载器模块不支持 remove_torrents_tag，跳过摘标")
        except Exception as err:
            logger.warning(f"QB任务管理：移除 {self._hr_tag} 标签失败 [{torrent_hash[:8]}]：{err}")
        return False

    def _cleanup(self, tasks: Dict[str, Dict[str, Any]], now: float) -> int:
        """清理满足条件或已删除且超出保留天数的记录。"""
        if self._hr_cleanup_days <= 0:
            return 0
        threshold = self._hr_cleanup_days * 86400
        removed = 0
        for key, task in list(tasks.items()):
            status = task.get("hr_status")
            met_time = task.get("met_time")
            deleted_time = task.get("deleted_time")
            drop = False
            if status == _HR_COMPLIANT:
                drop = bool(met_time) and (now - _to_float(met_time)) > threshold
                if not met_time:
                    drop = True
            elif task.get("deleted"):
                drop = (not deleted_time) or (now - _to_float(deleted_time)) > threshold
            if drop:
                tasks.pop(key, None)
                removed += 1
        return removed

    @staticmethod
    def _hr_stats(tasks: Dict[str, Dict[str, Any]]) -> Dict[str, int]:
        """H&R 记录统计。"""
        stats = {
            "total": 0, "in_progress": 0, "compliant": 0,
            "needs_seeding": 0, "overdue": 0, "deleted": 0,
        }
        for task in tasks.values():
            stats["total"] += 1
            status = task.get("hr_status")
            if status in stats:
                stats[status] += 1
            if task.get("deleted"):
                stats["deleted"] += 1
        return stats

    def hr_check(self, force: bool = False) -> Dict[str, Any]:
        """H&R 主流程：纳入/打标 → 刷新数值 → 判定状态 → 摘标 → 清理 → 通知。

        下载器不可用时进入退避：连续失败达到阈值后按固定间隔探测，
        避免离线期间每次调度都去打扰下载器（宿主每次都会抛 ERROR）。
        """
        if not self._hr_enabled:
            return {"success": False, "message": "未启用 H&R 管理"}
        now = time.time()
        if not force and self._hr_fail_count >= self._HR_FAIL_THRESHOLD and now < self._hr_probe_after:
            logger.debug(
                f"QB任务管理：下载器不可用，退避中（连续失败 {self._hr_fail_count} 次），"
                f"{int(self._hr_probe_after - now)} 秒后再探测"
            )
            return {"success": False, "message": f"下载器不可用，退避中（连续失败 {self._hr_fail_count} 次）"}
        client = self._client()
        if not client:
            self._hr_fail_count += 1
            if self._hr_fail_count >= self._HR_FAIL_THRESHOLD:
                self._hr_probe_after = now + self._HR_PROBE_SECONDS
            logger.warning(
                f"QB任务管理：下载器不可用，连续失败 {self._hr_fail_count} 次"
                + (f"，{int(self._HR_PROBE_SECONDS)} 秒内降频探测" if self._hr_fail_count >= self._HR_FAIL_THRESHOLD else "")
            )
            return {"success": False, "message": "下载器不可用"}
        torrents, error = client.get_torrents()
        if error:
            self._hr_fail_count += 1
            if self._hr_fail_count >= self._HR_FAIL_THRESHOLD:
                self._hr_probe_after = now + self._HR_PROBE_SECONDS
            logger.warning(
                f"QB任务管理：读取任务失败，连续失败 {self._hr_fail_count} 次"
                + (f"，{int(self._HR_PROBE_SECONDS)} 秒内降频探测" if self._hr_fail_count >= self._HR_FAIL_THRESHOLD else "")
            )
            return {"success": False, "message": "读取任务失败"}
        if self._hr_fail_count:
            logger.info(f"QB任务管理：下载器已恢复（此前连续失败 {self._hr_fail_count} 次）")
            self._hr_fail_count = 0
            self._hr_probe_after = 0.0

        site_map = self._site_map()
        now = time.time()
        result: Dict[str, Any] = {
            "success": True, "added": 0, "removed": 0, "tagged": 0, "untagged": 0,
            "compliant": 0, "overdue": 0, "needs_seeding": 0, "deleted": 0,
            "cleaned": 0, "total": 0,
        }

        with self._lock:
            tasks = self._load_tasks()
            live: Dict[str, Any] = {}
            for torrent in torrents:
                torrent_hash = str(torrent.get("hash") or "")
                if torrent_hash:
                    live[torrent_hash] = torrent

            added_tasks: List[Dict[str, Any]] = []
            removed_tasks: List[Dict[str, Any]] = []
            compliant_tasks: List[Dict[str, Any]] = []
            overdue_tasks: List[Dict[str, Any]] = []
            seeding_tasks: List[Dict[str, Any]] = []
            deleted_tasks: List[Dict[str, Any]] = []

            # 1) 纳入管理与补打标签
            for torrent_hash, torrent in live.items():
                task = tasks.get(torrent_hash)
                site = self._resolve_site(torrent, site_map) or ""
                tags = [
                    item.strip()
                    for item in str(torrent.get("tags") or "").split(",")
                    if item.strip()
                ]
                has_tag = self._hr_tag in tags
                is_hr_site = bool(site and site in self._hr_sites)

                if task is None:
                    if not (is_hr_site or has_tag):
                        continue
                    task = self._new_task(torrent_hash, torrent, site, now)
                    tasks[torrent_hash] = task
                    added_tasks.append(task)
                    result["added"] += 1
                elif site and site != task.get("site"):
                    task["site"] = site
                    is_hr_site = site in self._hr_sites

                # 已满足的不再打标，避免「打标-摘标」来回
                if task.get("hr_status") == _HR_COMPLIANT:
                    task["deleted"] = False
                    task["deleted_time"] = None
                    self._refresh_metrics(task, torrent)
                    continue

                # 既不是 H&R 站点、也没有标签 -> 移出管理
                if not is_hr_site and not has_tag:
                    tasks.pop(torrent_hash, None)
                    removed_tasks.append(task)
                    result["removed"] += 1
                    continue

                task["deleted"] = False
                task["deleted_time"] = None
                self._refresh_metrics(task, torrent)

                # 已经达标的种子没必要打标（否则下一轮立刻又被摘掉）
                if self._meets(task):
                    continue

                if not has_tag and self._tag(client, torrent_hash, task.get("title")):
                    result["tagged"] += 1

            # 2) 下载器里已经没有的种子 -> 标记已删除
            for torrent_hash, task in list(tasks.items()):
                if torrent_hash in live or task.get("deleted"):
                    continue
                task["deleted"] = True
                task["deleted_time"] = now
                result["deleted"] += 1
                deleted_tasks.append(task)

            # 3) 状态判定
            for torrent_hash, task in tasks.items():
                if task.get("hr_status") != _HR_IN_PROGRESS:
                    continue
                if self._meets(task):
                    task["hr_status"] = _HR_COMPLIANT
                    task["met_time"] = now
                    result["compliant"] += 1
                    compliant_tasks.append(task)
                    if self._untag(client, torrent_hash):
                        result["untagged"] += 1
                elif now > self._deadline_of(task):
                    task["hr_status"] = _HR_OVERDUE
                    result["overdue"] += 1
                    overdue_tasks.append(task)
                elif task.get("deleted"):
                    task["hr_status"] = _HR_NEEDS_SEEDING
                    result["needs_seeding"] += 1
                    seeding_tasks.append(task)

            # 4) 清理历史记录
            result["cleaned"] = self._cleanup(tasks, now)

            # 5) 落盘
            self._save_tasks(tasks)
            result["total"] = len(tasks)
            result["stats"] = self._hr_stats(tasks)

        # 6) 通知放到后台线程：渠道异常/重试不阻塞页面请求（否则手动检查会超时）
        threading.Thread(
            target=self._notify_hr_result,
            args=(added_tasks, removed_tasks, compliant_tasks,
                  overdue_tasks, seeding_tasks, deleted_tasks),
            daemon=True,
        ).start()

        summary = (
            f"QB任务管理：H&R 检查完成，共 {result['total']} 条记录，"
            f"新增 {result['added']}，打标 {result['tagged']}，"
            f"已满足 {result['compliant']}，已过期 {result['overdue']}，"
            f"需要做种 {result['needs_seeding']}，已删除 {result['deleted']}"
        )
        changed = any(
            result.get(key)
            for key in ("added", "removed", "tagged", "untagged", "compliant",
                        "overdue", "needs_seeding", "deleted")
        )
        # 无变化时降为 debug：默认 5 分钟一轮，全天 288 条 INFO 会把日志冲垮
        logger.info(summary) if changed else logger.debug(summary)
        return result

    @staticmethod
    def _channel_of(name: str) -> Optional["NotificationChannel"]:
        """按配置值解析通知渠道，大小写不敏感。

        ServiceConfigHelper 返回的 type 是小写（如 telegram），而枚举成员名是大写
        （NotificationChannel.Telegram），硬编码映射表会静默查不到、回落默认路由。
        """
        target = str(name or "").strip().lower()
        if not target:
            return None
        for attr in dir(NotificationChannel):
            if attr.startswith("_"):
                continue
            value = getattr(NotificationChannel, attr)
            if attr.lower() == target or str(value).lower() == target:
                return value
        return None

    def _notify(self, title: str, text: str, warn: bool = False) -> None:
        """发送插件通知，结构对齐 DownloadsCleaner._notify。

        - 标题统一由这里加【插件名】前缀，调用方正文不要再重复前缀；
        - 渠道为多选，需要逐个发送；未选渠道时传 None 交给宿主默认路由；
        - 发送放在线程里：通知渠道可能阻塞（网络/渠道不可用），不能拖累检查流程。
        """
        if self._hr_notify == "none":
            return
        if self._hr_notify == "on_error" and not warn:
            return
        channels = [c for c in (self._channel_of(ch) for ch in self._hr_notify_channels) if c]
        # channels 为空 -> [None]，表示按宿主默认渠道发送
        targets = list(dict.fromkeys(channels)) if channels else [None]

        def _send():
            for target in targets:
                try:
                    self.post_message(
                        channel=target,
                        mtype=MessageType.Plugin,
                        title=f"【{self.plugin_name}】{title}",
                        text=text,
                    )
                except Exception as err:
                    logger.debug(f"QB任务管理：通知发送失败（{target}）：{err}")

        threading.Thread(target=_send, name="QbTaskManagerNotify", daemon=True).start()

    def _notify_hr_result(
            self,
            added: List[Dict[str, Any]],
            removed: List[Dict[str, Any]],
            compliant: List[Dict[str, Any]],
            overdue: List[Dict[str, Any]],
            seeding: List[Dict[str, Any]],
            deleted: List[Dict[str, Any]],
    ) -> None:
        """按汇总方式推送 H&R 变化，避免逐条刷屏。"""
        def lines(items: List[Dict[str, Any]], limit: int = 10) -> str:
            shown = []
            for task in items[:limit]:
                shown.append(f"· [{task.get('site') or '未知'}] {task.get('title') or task.get('hash')}")
            if len(items) > limit:
                shown.append(f"· 其余 {len(items) - limit} 个略")
            return "\n".join(shown)

        if added:
            self._notify("H&R任务加入", f"新纳入 {len(added)} 个种子\n{lines(added)}")
        if removed:
            self._notify("H&R任务移除", f"移出 {len(removed)} 个种子（站点不在 H&R 列表且无标签）\n{lines(removed)}")
        if compliant:
            self._notify("H&R任务已完成", f"{len(compliant)} 个种子已满足做种要求，标签已摘除\n{lines(compliant)}")
        if overdue:
            self._notify("H&R任务已过期", f"{len(overdue)} 个种子超过期限仍未满足要求\n{lines(overdue)}", warn=True)
        if seeding:
            self._notify("H&R任务需要做种", f"{len(seeding)} 个种子已从下载器删除但未满足要求\n{lines(seeding)}", warn=True)
        if deleted:
            warn_tasks = [t for t in deleted if t.get("hr_status") != _HR_COMPLIANT]
            if warn_tasks:
                self._notify("H&R种子已删除", f"{len(deleted)} 个种子已从下载器删除，其中 {len(warn_tasks)} 个未满足要求\n"
                     f"{lines(warn_tasks)}", warn=True)

    # ------------------------------------------------------------------ 配置页

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """配置页面与默认模型。"""
        downloader_items: List[dict] = []
        try:
            for conf in (DownloaderHelper().get_configs() or {}).values():
                if str(getattr(conf, "type", "")) == "qbittorrent":
                    downloader_items.append({"title": conf.name, "value": conf.name})
        except Exception:
            pass

        site_items: List[dict] = []
        try:
            for indexer in SitesHelper().get_indexers() or []:
                name = self._indexer_field(indexer, "name")
                if name:
                    site_items.append({"title": name, "value": name})
        except Exception:
            pass

        notify_items: List[dict] = []
        try:
            for conf in ServiceConfigHelper.get_notification_configs() or []:
                conf_type = getattr(conf, "type", "") or ""
                conf_name = getattr(conf, "name", "") or conf_type
                if conf_type and {"title": conf_name, "value": conf_type} not in notify_items:
                    notify_items.append({"title": conf_name, "value": conf_type})
        except Exception as err:
            logger.warning(f"QB任务管理：读取通知配置失败：{err}")

        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "enabled", "label": "启用插件"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "allow_delete", "label": "允许页面删除任务"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "page_size",
                                        "label": "每页任务数",
                                        "type": "number",
                                        "placeholder": "20",
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VSelect",
                                    "props": {
                                        "model": "downloader",
                                        "label": "下载器",
                                        "items": downloader_items,
                                        "clearable": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "hr_tag",
                                        "label": "H&R 标签名",
                                        "placeholder": "H&R",
                                    },
                                }],
                            },
                        ],
                    },
                    {"component": "VDivider", "props": {"class": "my-2"}},
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "hr_enabled", "label": "启用 H&R 管理"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 5},
                                "content": [{
                                    "component": "VSelect",
                                    "props": {
                                        "model": "hr_sites",
                                        "label": "H&R 站点",
                                        "items": site_items,
                                        "multiple": True,
                                        "chips": True,
                                        "closable-chips": True,
                                        "hint": "这些站点的种子全部纳入 H&R 管理（等价于原助手的「全站H&R」）",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VCronField",
                                    "props": {
                                        "model": "hr_cron",
                                        "label": "检查周期",
                                        "placeholder": "*/5 * * * *",
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "hr_tag",
                                        "label": "H&R 标签名",
                                        "placeholder": "H&R",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 2},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "hr_duration",
                                        "label": "H&R 时长(小时)",
                                        "type": "number",
                                        "placeholder": "144",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 2},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "hr_additional",
                                        "label": "附加做种(小时)",
                                        "type": "number",
                                        "placeholder": "24",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 2},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "hr_ratio",
                                        "label": "要求分享率",
                                        "type": "number",
                                        "placeholder": "99",
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "hr_deadline_days",
                                        "label": "期限(天)",
                                        "type": "number",
                                        "placeholder": "14",
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 3},
                                "content": [{
                                    "component": "VTextField",
                                    "props": {
                                        "model": "hr_cleanup_days",
                                        "label": "记录保留(天)",
                                        "type": "number",
                                        "placeholder": "7",
                                        "hint": "已满足/已删除的记录超过该天数后清理，0 表示不清理",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 3},
                                "content": [{
                                    "component": "VSelect",
                                    "props": {
                                        "model": "hr_notify",
                                        "label": "通知",
                                        "items": [
                                            {"title": "全部通知", "value": "always"},
                                            {"title": "仅异常通知", "value": "on_error"},
                                            {"title": "不通知", "value": "none"},
                                        ],
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 6, "md": 3},
                                "content": [{
                                    "component": "VSelect",
                                    "props": {
                                        "model": "hr_notify_channels",
                                        "label": "通知渠道（多选，空=系统默认）",
                                        "items": notify_items,
                                        "multiple": True,
                                        "chips": True,
                                        "clearable": True,
                                        "hint": "自动读取 MoviePilot 已启用的通知渠道",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [{
                                    "component": "VTextarea",
                                    "props": {
                                        "model": "hr_site_overrides",
                                        "label": "站点覆盖配置（可选，JSON）",
                                        "rows": 2,
                                        "placeholder": "{\"彩虹岛\": {\"hr_duration\": 168, \"additional_seed_time\": 0}}",
                                        "hint": "按站点覆盖 H&R 时长 / 附加做种 / 分享率 / 期限，留空用上面的全局值",
                                        "persistent-hint": True,
                                    },
                                }],
                            },
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "class": "mt-2",
                            "text": "检查周期内会：按 tracker 反查站点 → 命中站点打 H&R 标签并纳入管理 → "
                                    "做种时长或分享率达标后摘标标记「已满足」→ 超期标记「已过期」→ 种子被删标记「需要做种」并告警。",
                        },
                    },
                ],
            }
        ], {
            "enabled": False,
            "allow_delete": False,
            "page_size": 20,
            "downloader": "",
            "hr_enabled": True,
            "hr_tag": "H&R",
            "hr_sites": [],
            "hr_cron": "*/5 * * * *",
            "hr_duration": 144,
            "hr_additional": 24,
            "hr_ratio": 99,
            "hr_deadline_days": 14,
            "hr_cleanup_days": 7,
            "hr_notify": "always",
            "hr_notify_channels": [],
            "hr_site_overrides": "",
        }

    # ------------------------------------------------------------------ API

    def get_api(self) -> List[Dict[str, Any]]:
        """页面交互接口。"""
        return [
            {"path": "/task/{torrent_hash}/start", "endpoint": self.api_start, "methods": ["POST"], "auth": "bear", "summary": "启动任务"},
            {"path": "/task/{torrent_hash}/stop", "endpoint": self.api_stop, "methods": ["POST"], "auth": "bear", "summary": "暂停任务"},
            {"path": "/task/{torrent_hash}/delete", "endpoint": self.api_delete, "methods": ["POST"], "auth": "bear", "summary": "删除任务"},
            {"path": "/task/{torrent_hash}/limit/{limit}", "endpoint": self.api_limit, "methods": ["POST"], "auth": "bear", "summary": "设置限速"},
            {"path": "/tasks/start", "endpoint": self.api_start_all, "methods": ["POST"], "auth": "bear", "summary": "全部启动"},
            {"path": "/tasks/stop", "endpoint": self.api_stop_all, "methods": ["POST"], "auth": "bear", "summary": "全部暂停"},
            {"path": "/speed/{limit}", "endpoint": self.api_speed, "methods": ["POST"], "auth": "bear", "summary": "全局限速"},
            {"path": "/hr/scan", "endpoint": self.api_hr_scan, "methods": ["POST"], "auth": "bear", "summary": "执行一次 H&R 检查"},
            {"path": "/hr/check", "endpoint": self.api_hr_scan, "methods": ["POST"], "auth": "bear", "summary": "执行一次 H&R 检查"},
            {"path": "/diag", "endpoint": self.api_diag, "methods": ["GET"], "auth": "bear", "summary": "站点识别诊断"},
            {"path": "/view/mode/{mode}", "endpoint": self.api_mode, "methods": ["POST"], "auth": "bear", "summary": "切换视图"},
            {"path": "/view/filter/{status}", "endpoint": self.api_filter, "methods": ["POST"], "auth": "bear", "summary": "切换筛选"},
            {"path": "/view/page/{page}", "endpoint": self.api_page, "methods": ["POST"], "auth": "bear", "summary": "切换分页"},
            {"path": "/ping", "endpoint": self.api_ping, "methods": ["GET"], "auth": "bear", "summary": "刷新页面"},
        ]

    def api_ping(self) -> dict:
        return _ok()

    def api_start(self, torrent_hash: str) -> dict:
        client = self._client()
        ok = bool(client and client.start_torrents(ids=torrent_hash))
        return _ok({"ok": ok}) if ok else _fail("启动失败")

    def api_stop(self, torrent_hash: str) -> dict:
        client = self._client()
        ok = bool(client and client.stop_torrents(ids=torrent_hash))
        return _ok({"ok": ok}) if ok else _fail("暂停失败")

    def api_delete(self, torrent_hash: str) -> dict:
        if not self._allow_delete:
            return _fail("未开启删除权限")
        client = self._client()
        ok = bool(client and client.delete_torrents(delete_file=False, ids=torrent_hash))
        return _ok({"ok": ok}) if ok else _fail("删除失败")

    def api_limit(self, torrent_hash: str, limit: int) -> dict:
        client = self._client()
        if not client:
            return _fail("下载器不可用")
        value = max(0, int(limit))
        ok = bool(client.change_torrent(hash_string=torrent_hash, download_limit=value, upload_limit=value))
        return _ok({"ok": ok}) if ok else _fail("限速设置失败")

    def api_start_all(self) -> dict:
        client = self._client()
        if not client:
            return _fail("下载器不可用")
        torrents, error = client.get_torrents()
        if error:
            return _fail("读取任务失败")
        hashes = [
            item.get("hash") for item in torrents
            if item.get("hash") and _state_group(item.get("state")) == "paused"
        ]
        if not hashes:
            return _ok({"count": 0})
        ok = bool(client.start_torrents(ids=hashes))
        return _ok({"count": len(hashes)}) if ok else _fail("批量启动失败")

    def api_stop_all(self) -> dict:
        client = self._client()
        if not client:
            return _fail("下载器不可用")
        torrents, error = client.get_torrents()
        if error:
            return _fail("读取任务失败")
        hashes = [
            item.get("hash") for item in torrents
            if item.get("hash") and _state_group(item.get("state")) in ("downloading", "seeding")
        ]
        if not hashes:
            return _ok({"count": 0})
        ok = bool(client.stop_torrents(ids=hashes))
        return _ok({"count": len(hashes)}) if ok else _fail("批量暂停失败")

    def api_hr_scan(self) -> dict:
        result = self.hr_scan() or {}
        if result.get("success"):
            return _ok(result)
        return _fail(result.get("message") or "H&R 检查失败", result)

    def api_diag(self) -> dict:
        """诊断接口：返回站点索引与种子字段的实际形态，便于排查站点识别失效。

        只输出字段名与脱敏样例，绝不返回 cookie / rss passkey / token 等凭据。
        """
        info: Dict[str, Any] = {}
        safe_keys = ("id", "name", "domain", "url", "public", "is_active")
        try:
            indexers = SitesHelper().get_indexers() or []
            info["indexer_count"] = len(indexers)
            if indexers:
                first = indexers[0]
                if isinstance(first, dict):
                    info["indexer_keys"] = sorted(str(k) for k in first.keys())
                    info["indexer_sample"] = {
                        key: str(first.get(key))[:120]
                        for key in safe_keys if key in first
                    }
                else:
                    info["indexer_type"] = type(first).__name__
                    info["indexer_keys"] = sorted(
                        name for name in dir(first) if not name.startswith("_")
                    )
        except Exception as err:
            info["indexer_error"] = str(err)

        site_map = self._site_map()
        info["site_map_size"] = len(site_map)
        info["site_map_sample"] = dict(list(site_map.items())[:5])

        client = self._client()
        if not client:
            info["client"] = "unavailable"
            return _ok(info)
        torrents, error = client.get_torrents()
        info["torrent_error"] = error
        info["torrent_count"] = len(torrents or [])
        if torrents:
            sample = torrents[0]
            info["torrent_keys"] = sorted(str(k) for k in sample.keys())
            info["sample_tracker"] = str(sample.get("tracker") or "")[:200]
            info["sample_hosts"] = self._tracker_hosts(sample)
            hosts: Dict[str, int] = {}
            for item in torrents[:50]:
                for host in self._tracker_hosts(item):
                    hosts[host] = hosts.get(host, 0) + 1
            info["hosts_top"] = dict(
                sorted(hosts.items(), key=lambda kv: -kv[1])[:15]
            )
        return _ok(info)

    def api_speed(self, limit: int) -> dict:
        """设置全局下载/上传限速，0 表示不限速。"""
        client = self._client()
        if not client:
            return _fail("下载器不可用")
        value = max(0, int(limit))
        ok = bool(client.set_speed_limit(download_limit=value, upload_limit=value))
        return _ok({"limit": value}) if ok else _fail("限速设置失败")

    def api_filter(self, status: str) -> dict:
        self._filter = status if status in ("all", "downloading", "seeding", "paused", "error") else "all"
        self._page = 0
        return _ok({"filter": self._filter})

    def api_mode(self, mode: str) -> dict:
        """切换视图：tasks 任务列表 / hr H&R 管理。"""
        self._view = mode if mode in ("tasks", "hr") else "tasks"
        self._page = 0
        return _ok({"view": self._view})

    def api_page(self, page: int) -> dict:
        self._page = max(0, int(page))
        return _ok({"page": self._page})

    # ------------------------------------------------------------------ 页面

    def _load_torrents(self) -> Tuple[List[Any], List[Any], Optional[str]]:
        """一次读取全量任务，返回（全量、当前筛选结果、错误）。"""
        client = self._client()
        if not client:
            return [], [], "下载器不可用，请检查配置"
        torrents, error = client.get_torrents()
        if error:
            return [], [], "读取任务失败"
        all_rows = list(torrents or [])
        rows = all_rows
        if self._filter != "all":
            rows = [item for item in all_rows if _state_group(item.get("state")) == self._filter]
        rows = sorted(rows, key=lambda item: item.get("added_on") or 0, reverse=True)
        return all_rows, rows, None

    def _mode_bar(self) -> dict:
        """任务列表 / H&R 管理 视图切换。"""
        def mode_btn(text: str, mode: str, color: str):
            return {
                "component": "VBtn",
                "props": {
                    "size": "small",
                    "color": color,
                    "variant": "flat" if self._view == mode else "tonal",
                    "class": "mr-2",
                },
                "text": text,
                "events": {"click": {"api": f"plugin/QbTaskManager/view/mode/{mode}", "method": "POST"}},
            }

        return {
            "component": "VRow",
            "props": {"class": "align-center mb-2"},
            "content": [
                {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 6},
                    "content": [
                        mode_btn("任务列表", "tasks", "primary"),
                        mode_btn("H&R 管理", "hr", "deep-purple"),
                    ],
                },
                {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 6, "class": "text-md-end"},
                    "content": [{
                        "component": "VBtn",
                        "props": {"size": "small", "color": "secondary", "variant": "tonal", "class": "mr-2"},
                        "text": "刷新",
                        "events": {"click": {"api": "plugin/QbTaskManager/ping", "method": "GET"}},
                    }],
                },
            ],
        }

    def _hr_page(self) -> List[dict]:
        """H&R 管理视图。"""
        tasks = self._load_tasks()
        stats = self._hr_stats(tasks)
        now = time.time()

        stat_cards = []
        for label, key, color in (
            ("总记录", "total", "primary"),
            ("进行中", "in_progress", "info"),
            ("已满足", "compliant", "success"),
            ("需要做种", "needs_seeding", "warning"),
            ("已过期", "overdue", "error"),
        ):
            stat_cards.append({
                "component": "VCol",
                "props": {"cols": 6, "md": 2},
                "content": [{
                    "component": "VCard",
                    "props": {"variant": "tonal", "color": color},
                    "content": [{
                        "component": "VCardText",
                        "props": {"class": "text-center py-2"},
                        "content": [
                            {"component": "div", "props": {"class": "text-h6"}, "text": str(stats.get(key, 0))},
                            {"component": "div", "props": {"class": "text-caption"}, "text": label},
                        ],
                    }],
                }],
            })

        order = {_HR_IN_PROGRESS: 0, _HR_NEEDS_SEEDING: 1, _HR_OVERDUE: 2, _HR_PENDING: 3, _HR_COMPLIANT: 4}
        rows = sorted(
            tasks.values(),
            key=lambda item: (
                order.get(item.get("hr_status"), 9),
                -_to_float(item.get("added_time")),
            ),
        )

        headers = [
            ("种子", "min-width:240px"),
            ("站点", "min-width:66px"),
            ("状态", "min-width:70px"),
            ("做种 已/需", "min-width:112px"),
            ("分享率", "min-width:58px"),
            ("截止 / 剩余", "min-width:112px"),
        ]
        header_row = {
            "component": "tr",
            "content": [
                {
                    "component": "th",
                    "props": {"class": "text-start", "style": f"white-space:nowrap;{style}"},
                    "text": name,
                }
                for name, style in headers
            ],
        }

        body_rows = []
        for task in rows[:200]:
            status = task.get("hr_status") or _HR_PENDING
            status_text = _HR_LABEL.get(status, status)
            status_color = _HR_COLOR.get(status, "secondary")
            need_hours = self._need_hours(task)
            seed_hours = _to_float(task.get("seeding_time")) / 3600
            percent = min(100.0, (seed_hours / need_hours * 100) if need_hours > 0 else 0.0)
            deadline = self._deadline_of(task)
            remain_hours = max(0.0, (deadline - now) / 3600)

            if status == _HR_COMPLIANT:
                remain_text = "已满足"
            elif status == _HR_OVERDUE:
                remain_text = "已超期"
            else:
                remain_text = f"剩 {remain_hours:.0f} 小时"

            title = str(task.get("title") or task.get("hash") or "")
            if len(title) > 46:
                title = title[:44] + "…"

            body_rows.append({
                "component": "tr",
                "content": [
                    {
                        "component": "td",
                        "content": [
                            {
                                "component": "div",
                                "props": {"class": "text-body-2 text-truncate", "style": "max-width:250px"},
                                "text": title,
                            },
                            {
                                "component": "div",
                                "props": {"class": "text-caption text-medium-emphasis"},
                                "text": f"{_fmt_ts(task.get('added_time'))} 纳入"
                                        + ("（已删除）" if task.get("deleted") else ""),
                            },
                        ],
                    },
                    {"component": "td", "props": {"class": "text-caption", "style": "white-space:nowrap"},
                     "text": task.get("site") or "-"},
                    {
                        "component": "td",
                        "content": [{
                            "component": "VChip",
                            "props": {"size": "x-small", "color": status_color, "variant": "tonal"},
                            "text": status_text,
                        }],
                    },
                    {
                        "component": "td",
                        "props": {"style": "white-space:nowrap"},
                        "content": [
                            {
                                "component": "div",
                                "props": {"class": "text-caption"},
                                "text": f"{seed_hours:.1f} / {need_hours:.0f} 小时",
                            },
                            {
                                "component": "VProgressLinear",
                                "props": {
                                    "model-value": round(percent, 1),
                                    "height": 6,
                                    "color": status_color,
                                    "rounded": True,
                                },
                            },
                        ],
                    },
                    {"component": "td", "props": {"class": "text-caption", "style": "white-space:nowrap"},
                     "text": f"{_to_float(task.get('ratio')):.2f}"},
                    {
                        "component": "td",
                        "props": {"style": "white-space:nowrap"},
                        "content": [
                            {"component": "div", "props": {"class": "text-caption"}, "text": _fmt_ts(deadline)},
                            {"component": "div", "props": {"class": "text-caption text-medium-emphasis"},
                             "text": remain_text},
                        ],
                    },
                ],
            })

        table = {
            "component": "VTable",
            "props": {"class": "text-sm mt-2", "hover": True},
            "content": [
                {"component": "thead", "content": [header_row]},
                {"component": "tbody", "content": body_rows},
            ],
        }

        if not body_rows:
            table = {
                "component": "VAlert",
                "props": {
                    "type": "info",
                    "variant": "tonal",
                    "class": "mt-2",
                    "text": "还没有 H&R 记录。检查周期到点后会自动按站点纳入；也可点下面的「立即检查」。",
                },
            }

        action_bar = {
            "component": "VRow",
            "props": {"class": "align-center mt-2"},
            "content": [{
                "component": "VCol",
                "props": {"cols": 12},
                "content": [
                    {
                        "component": "VBtn",
                        "props": {"size": "small", "color": "primary", "variant": "flat", "class": "mr-2"},
                        "text": "立即检查",
                        "events": {"click": {"api": "plugin/QbTaskManager/hr/check", "method": "POST"}},
                    },
                    {
                        "component": "span",
                        "props": {"class": "text-caption text-medium-emphasis"},
                        "text": f"周期 {self._hr_cron} · 要求做种 {self._hr_duration:.0f}"
                                f" + {self._hr_additional:.0f} 小时或分享率 > {self._hr_ratio:.1f}"
                                f" · 期限 {self._hr_deadline_days:.0f} 天 · 记录保留 {self._hr_cleanup_days:.0f} 天",
                    },
                ],
            }],
        }

        return [{
            "component": "VCard",
            "props": {"variant": "flat"},
            "content": [{
                "component": "VCardText",
                "content": [
                    self._mode_bar(),
                    {"component": "VRow", "content": stat_cards},
                    action_bar,
                    {"component": "VDivider", "props": {"class": "my-2"}},
                    table,
                ],
            }],
        }]

    def get_page(self) -> List[dict]:
        """详情页：任务列表 / H&R 管理 两个视图。"""
        if not self._enabled:
            return [{
                "component": "VAlert",
                "props": {"type": "warning", "variant": "tonal", "text": "插件未启用，请先在配置页启用。"},
            }]
        if self._view == "hr":
            return self._hr_page()
        return self._tasks_page()

    def _tasks_page(self) -> List[dict]:
        """qB 任务列表视图。"""
        full_rows, rows, error = self._load_torrents()
        if error:
            return [{
                "component": "VAlert",
                "props": {"type": "error", "variant": "tonal", "text": error},
            }]

        # 统计与总速度基于全量任务
        stats = {"total": 0, "downloading": 0, "seeding": 0, "paused": 0, "error": 0}
        dl_speed = up_speed = 0
        for item in full_rows:
            stats["total"] += 1
            group = _state_group(item.get("state"))
            if group in stats:
                stats[group] += 1
            dl_speed += int(item.get("dlspeed") or 0)
            up_speed += int(item.get("upspeed") or 0)

        site_map = self._site_map()
        total_pages = max(1, (len(rows) + self._page_size - 1) // self._page_size)
        page = min(self._page, total_pages - 1)
        start = page * self._page_size
        page_rows = rows[start:start + self._page_size]

        def btn(text: str, api: str, method: str = "POST", color: str = "primary", variant: str = "tonal", size: str = "x-small"):
            return {
                "component": "VBtn",
                "props": {"size": size, "color": color, "variant": variant, "class": "mr-1"},
                "text": text,
                "events": {"click": {"api": api, "method": method}},
            }

        # 顶部统计
        stat_cards = []
        for label, key, color in (
            ("总数", "total", "primary"),
            ("下载中", "downloading", "info"),
            ("做种中", "seeding", "success"),
            ("已暂停", "paused", "warning"),
            ("错误", "error", "error"),
        ):
            stat_cards.append({
                "component": "VCol",
                "props": {"cols": 6, "md": 2},
                "content": [{
                    "component": "VCard",
                    "props": {"variant": "tonal", "color": color},
                    "content": [{
                        "component": "VCardText",
                        "props": {"class": "text-center py-2"},
                        "content": [
                            {"component": "div", "props": {"class": "text-h6"}, "text": str(stats.get(key, 0))},
                            {"component": "div", "props": {"class": "text-caption"}, "text": label},
                        ],
                    }],
                }],
            })

        # 筛选与操作
        filter_bar = {
            "component": "VRow",
            "props": {"class": "mt-2 align-center"},
            "content": [
                {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 7},
                    "content": [
                        btn("全部", "plugin/QbTaskManager/view/filter/all", color="primary",
                            variant="flat" if self._filter == "all" else "tonal"),
                        btn("下载中", "plugin/QbTaskManager/view/filter/downloading", color="info",
                            variant="flat" if self._filter == "downloading" else "tonal"),
                        btn("做种中", "plugin/QbTaskManager/view/filter/seeding", color="success",
                            variant="flat" if self._filter == "seeding" else "tonal"),
                        btn("已暂停", "plugin/QbTaskManager/view/filter/paused", color="warning",
                            variant="flat" if self._filter == "paused" else "tonal"),
                        btn("错误", "plugin/QbTaskManager/view/filter/error", color="error",
                            variant="flat" if self._filter == "error" else "tonal"),
                    ],
                },
                {
                    "component": "VCol",
                    "props": {"cols": 12, "md": 5, "class": "text-md-end"},
                    "content": [
                        btn("刷新", "plugin/QbTaskManager/ping", method="GET", color="secondary"),
                        btn("全部开始", "plugin/QbTaskManager/tasks/start", color="success"),
                        btn("全部暂停", "plugin/QbTaskManager/tasks/stop", color="warning"),
                        btn("H&R扫描", "plugin/QbTaskManager/hr/scan", color="primary"),
                    ],
                },
            ],
        }

        # 表头（显式给最小宽度，避免窄屏下文字被压成竖排）
        headers = [
            ("任务", "min-width:230px"),
            ("状态", "min-width:66px"),
            ("进度", "min-width:92px"),
            ("速度", "min-width:78px"),
            ("分享/做种", "min-width:88px"),
            ("标签", "min-width:120px"),
            ("操作", "min-width:168px"),
        ]
        header_row = {
            "component": "tr",
            "content": [
                {
                    "component": "th",
                    "props": {"class": "text-start", "style": f"white-space:nowrap;{style}"},
                    "text": name,
                }
                for name, style in headers
            ],
        }

        body_rows = []
        for item in page_rows:
            torrent_hash = item.get("hash") or ""
            group = _state_group(item.get("state"))
            state_text = _STATE_LABEL.get(group, "其他")
            state_color = {
                "downloading": "info", "seeding": "success",
                "paused": "warning", "error": "error",
            }.get(group, "secondary")

            name = str(item.get("name") or "")
            if len(name) > 52:
                name = name[:50] + "…"
            site = self._resolve_site(item, site_map) or "-"
            category = str(item.get("category") or "").strip()
            sub_text = f"{_fmt_size(item.get('total_size'))} · {site}"
            if category:
                sub_text = f"{sub_text} · {category}"
            tags = str(item.get("tags") or "").strip() or "-"
            progress = float(item.get("progress") or 0) * 100
            ratio = item.get("ratio")
            try:
                ratio_value = float(ratio) if ratio is not None else -1.0
            except (TypeError, ValueError):
                ratio_value = -1.0
            ratio_text = f"{ratio_value:.2f}" if ratio_value >= 0 else "-"
            seeding_time = item.get("seeding_time") or 0

            actions = []
            if group in ("paused",):
                actions.append(btn("开始", f"plugin/QbTaskManager/task/{torrent_hash}/start", color="success"))
            else:
                actions.append(btn("暂停", f"plugin/QbTaskManager/task/{torrent_hash}/stop", color="warning"))
            actions.append(btn("1M", f"plugin/QbTaskManager/task/{torrent_hash}/limit/1024", color="secondary"))
            actions.append(btn("∞", f"plugin/QbTaskManager/task/{torrent_hash}/limit/0", color="secondary"))
            if self._allow_delete:
                actions.append(btn("删", f"plugin/QbTaskManager/task/{torrent_hash}/delete", color="error", variant="text"))

            body_rows.append({
                "component": "tr",
                "content": [
                    {
                        "component": "td",
                        "content": [
                            {
                                "component": "div",
                                "props": {"class": "text-body-2 text-truncate", "style": "max-width:240px"},
                                "text": name,
                            },
                            {
                                "component": "div",
                                "props": {"class": "text-caption text-medium-emphasis text-truncate"},
                                "text": sub_text,
                            },
                        ],
                    },
                    {
                        "component": "td",
                        "content": [{
                            "component": "VChip",
                            "props": {"size": "x-small", "color": state_color, "variant": "tonal"},
                            "text": state_text,
                        }],
                    },
                    {
                        "component": "td",
                        "props": {"style": "min-width:110px"},
                        "content": [
                            {"component": "div", "props": {"class": "text-caption"}, "text": f"{progress:.1f}%"},
                            {
                                "component": "VProgressLinear",
                                "props": {
                                    "model-value": round(progress, 1),
                                    "height": 6,
                                    "color": state_color,
                                    "rounded": True,
                                },
                            },
                        ],
                    },
                    {
                        "component": "td",
                        "props": {"style": "white-space:nowrap"},
                        "content": [
                            {"component": "div", "props": {"class": "text-caption"}, "text": f"↓ {_fmt_speed(item.get('dlspeed'))}"},
                            {"component": "div", "props": {"class": "text-caption"}, "text": f"↑ {_fmt_speed(item.get('upspeed'))}"},
                        ],
                    },
                    {
                        "component": "td",
                        "props": {"style": "white-space:nowrap"},
                        "content": [
                            {"component": "div", "props": {"class": "text-caption"}, "text": ratio_text},
                            {"component": "div", "props": {"class": "text-caption text-medium-emphasis"}, "text": _fmt_duration(seeding_time)},
                        ],
                    },
                    {
                        "component": "td",
                        "props": {"style": "max-width:130px"},
                        "content": [{
                            "component": "div",
                            "props": {"class": "text-caption text-truncate"},
                            "text": tags,
                        }],
                    },
                    {
                        "component": "td",
                        "props": {"style": "white-space:nowrap"},
                        "content": actions,
                    },
                ],
            })

        # 全局限速
        speed_bar = {
            "component": "VRow",
            "props": {"class": "align-center"},
            "content": [{
                "component": "VCol",
                "props": {"cols": 12},
                "content": [
                    {"component": "span", "props": {"class": "text-caption mr-2"}, "text": "全局限速："},
                    btn("不限", "plugin/QbTaskManager/speed/0", color="secondary"),
                    btn("1M", "plugin/QbTaskManager/speed/1024", color="secondary"),
                    btn("5M", "plugin/QbTaskManager/speed/5120", color="secondary"),
                    btn("10M", "plugin/QbTaskManager/speed/10240", color="secondary"),
                ],
            }],
        }

        table = {
            "component": "VTable",
            "props": {"class": "text-sm mt-2", "hover": True},
            "content": [
                {"component": "thead", "content": [header_row]},
                {"component": "tbody", "content": body_rows},
            ],
        }

        # 分页
        pager = {
            "component": "VRow",
            "props": {"class": "mt-2 align-center"},
            "content": [
                {
                    "component": "VCol",
                    "props": {"cols": 6},
                    "content": [{
                        "component": "div",
                        "props": {"class": "text-caption"},
                        "text": f"第 {page + 1}/{total_pages} 页，共 {len(rows)} 条 · ↓ {_fmt_speed(dl_speed)} ↑ {_fmt_speed(up_speed)}",
                    }],
                },
                {
                    "component": "VCol",
                    "props": {"cols": 6, "class": "text-right"},
                    "content": [
                        btn("上一页", f"plugin/QbTaskManager/view/page/{max(page - 1, 0)}", color="secondary"),
                        btn("下一页", f"plugin/QbTaskManager/view/page/{min(page + 1, total_pages - 1)}", color="secondary"),
                    ],
                },
            ],
        }

        return [
            {
                "component": "VCard",
                "props": {"variant": "flat"},
                "content": [{
                "component": "VCardText",
                "content": [
                    self._mode_bar(),
                    {"component": "VRow", "content": stat_cards},
                    filter_bar,
                    speed_bar,
                    {"component": "VDivider", "props": {"class": "my-2"}},
                    table,
                    pager,
                ],
                }],
            }
        ]
