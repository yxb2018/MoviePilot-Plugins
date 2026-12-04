"""
QB任务管理：在 MoviePilot 内管理 qBittorrent 任务，并按 tracker 自动识别 H&R 站点打标签。

设计要点：
1. 页面走 Vuetify JSON，交互通过 get_api() 注册的接口 + PageRender 的 events 触发，点完自动刷新；
2. 任务数据直接取 qB 原始字段（tracker / ratio / seeding_time / uploaded 等），
   不复用宿主 DownloaderTorrent 投影，避免字段缺失；
3. H&R 标签不依赖下载事件里的 TorrentInfo.site（RSS 直下时该字段为空），
   改为定时扫描 qB 全量任务，按 tracker 域名反查站点，命中配置站点即追加标签。
"""

import json
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from apscheduler.triggers.cron import CronTrigger

from app.sdk.logging import logger
from app.sdk.network import SitesHelper
from app.sdk.plugin import _PluginBase
from app.sdk.services import DownloaderHelper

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
    plugin_desc = "在 MoviePilot 内管理 qBittorrent 任务，并按 tracker 自动识别 H&R 站点添加标签。"
    plugin_icon = "qbittorrent.png"
    plugin_version = "1.1.0"
    plugin_author = "yxb2018"
    author_url = "https://github.com/yxb2018"
    plugin_config_prefix = "qbtaskmanager_"
    plugin_order = 30
    auth_level = 1

    _enabled: bool = False
    _downloader: str = ""
    _page_size: int = 20
    _hr_enabled: bool = True
    _hr_tag: str = "H&R"
    _hr_sites: List[str] = []
    _hr_cron: str = "*/10 * * * *"
    _allow_delete: bool = False

    _filter: str = "all"
    _page: int = 0

    # 已处理过的种子 hash（hash -> 站点名）。只打一次标签，避免与 H&R 助手互相拉扯：
    # H&R 助手在种子满足要求后会摘掉标签，若本插件每轮都按站点重新打回去，
    # 就会形成「打标 → 判定已满足 → 摘标 → 再打标」的死循环，并且每轮重复推送通知。
    _tagged: Dict[str, str] = {}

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
        self._hr_enabled = bool(config.get("hr_enabled", True))
        self._hr_tag = str(config.get("hr_tag") or "H&R").strip() or "H&R"
        sites = config.get("hr_sites") or []
        if isinstance(sites, str):
            sites = [item.strip() for item in sites.split(",") if item.strip()]
        self._hr_sites = [str(item).strip() for item in sites if str(item).strip()]
        self._hr_cron = str(config.get("hr_cron") or "*/10 * * * *").strip() or "*/10 * * * *"
        self._allow_delete = bool(config.get("allow_delete"))
        self._filter = "all"
        self._page = 0
        self._tagged = self._load_tagged()

    # ------------------------------------------------------------------ 打标记忆

    def _state_file(self):
        """打标记忆文件路径（放在插件数据目录，重装不丢）。"""
        try:
            return self.get_data_path() / "hr_tagged.json"
        except Exception:
            return None

    def _load_tagged(self) -> Dict[str, str]:
        """读取已打标 hash 记录，读取失败按空处理。"""
        path = self._state_file()
        if not path or not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception as err:
            logger.warning(f"QB任务管理：读取打标记录失败 {err}")
        return {}

    def _save_tagged(self) -> None:
        """写回已打标 hash 记录，失败只记日志不影响主流程。"""
        path = self._state_file()
        if not path:
            return
        try:
            path.write_text(
                json.dumps(self._tagged, ensure_ascii=False), encoding="utf-8"
            )
        except Exception as err:
            logger.warning(f"QB任务管理：写入打标记录失败 {err}")

    def get_state(self) -> bool:
        return self._enabled

    def stop_service(self) -> None:
        """本插件不持有长连接，无需释放资源。"""
        return None

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        return []

    def get_service(self) -> List[Dict[str, Any]]:
        """注册 H&R 扫描定时任务。"""
        if not self._enabled or not self._hr_enabled or not self._hr_sites:
            return []
        try:
            trigger = CronTrigger.from_crontab(self._hr_cron)
        except Exception:
            logger.warning(f"QB任务管理：cron 表达式无效 {self._hr_cron}，回退为每 10 分钟")
            trigger = CronTrigger.from_crontab("*/10 * * * *")
        return [
            {
                "id": "QbTaskManager.HrScan",
                "name": "QB任务管理 H&R 标签扫描",
                "trigger": trigger,
                "func": self.hr_scan,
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

    def _resolve_site(self, torrent: Any, site_map: Dict[str, str]) -> Optional[str]:
        """按 tracker 域名反查站点名。"""
        for host in self._tracker_hosts(torrent):
            alias = _TRACKER_ALIAS.get(host)
            if alias and alias in site_map:
                return site_map[alias]
            if host in site_map:
                return site_map[host]
            for domain, name in site_map.items():
                if host.endswith("." + domain):
                    return name
        return None

    # ------------------------------------------------------------------ H&R 扫描

    def hr_scan(self) -> Dict[str, Any]:
        """扫描 qB 全量任务，给命中站点追加 H&R 标签。"""
        if not self._hr_enabled or not self._hr_sites:
            return {"success": False, "message": "未启用 H&R 或未配置站点"}
        client = self._client()
        if not client:
            return {"success": False, "message": "下载器不可用"}

        site_map = self._site_map()
        if not site_map:
            return {"success": False, "message": "站点列表为空"}

        torrents, error = client.get_torrents()
        if error:
            return {"success": False, "message": "读取任务失败"}

        added = 0
        matched = 0
        skipped = 0
        by_site: Dict[str, Dict[str, int]] = {}
        dirty = False
        with self._lock:
            live_hashes = set()
            for torrent in torrents:
                torrent_hash = str(torrent.get("hash") or "")
                if torrent_hash:
                    live_hashes.add(torrent_hash)
                site = self._resolve_site(torrent, site_map)
                if not site or site not in self._hr_sites:
                    continue
                matched += 1
                bucket = by_site.setdefault(site, {"matched": 0, "added": 0, "skipped": 0})
                bucket["matched"] += 1
                tags = [item.strip() for item in str(torrent.get("tags") or "").split(",") if item.strip()]
                if self._hr_tag in tags:
                    # 已带标签：记入记忆，避免 H&R 助手摘标后又被本插件打回去
                    if torrent_hash and torrent_hash not in self._tagged:
                        self._tagged[torrent_hash] = site
                        dirty = True
                    continue
                if not torrent_hash:
                    continue
                if torrent_hash in self._tagged:
                    # 处理过且标签已被摘掉（通常是 H&R 已满足），不再重复打
                    skipped += 1
                    bucket["skipped"] += 1
                    continue
                if client.set_torrents_tag(ids=torrent_hash, tags=[self._hr_tag]):
                    added += 1
                    bucket["added"] += 1
                    self._tagged[torrent_hash] = site
                    dirty = True
                    logger.info(f"QB任务管理：{site} 任务已添加 {self._hr_tag} 标签 - {torrent.get('name')}")

            # 清理 qB 中已不存在的 hash，避免记录无限增长
            stale = [key for key in self._tagged if key not in live_hashes]
            for key in stale:
                self._tagged.pop(key, None)
                dirty = True
            if dirty:
                self._save_tagged()

        logger.info(
            f"QB任务管理：H&R 扫描完成，命中 {matched} 个任务，新增标签 {added} 个，"
            f"已处理过跳过 {skipped} 个"
        )
        return {
            "success": True,
            "matched": matched,
            "added": added,
            "skipped": skipped,
            "by_site": by_site,
        }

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
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSwitch",
                                    "props": {"model": "hr_enabled", "label": "启用 H&R 自动标签"},
                                }],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 4},
                                "content": [{
                                    "component": "VSelect",
                                    "props": {
                                        "model": "hr_sites",
                                        "label": "H&R 站点",
                                        "items": site_items,
                                        "multiple": True,
                                        "chips": True,
                                        "closable-chips": True,
                                        "hint": "命中这些站点的任务会自动追加 H&R 标签",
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
                                        "label": "扫描周期",
                                        "placeholder": "*/10 * * * *",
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
                            "text": "扫描会读取 qB 全量任务，按 tracker 域名反查站点；命中后仅追加标签，不会暂停或删除任务。",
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
            "hr_cron": "*/10 * * * *",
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
            {"path": "/hr/scan", "endpoint": self.api_hr_scan, "methods": ["POST"], "auth": "bear", "summary": "扫描 H&R 标签"},
            {"path": "/diag", "endpoint": self.api_diag, "methods": ["GET"], "auth": "bear", "summary": "站点识别诊断"},
            {"path": "/view/filter/{status}", "endpoint": self.api_filter, "methods": ["POST"], "auth": "bear", "summary": "切换筛选"},
            {"path": "/view/page/{page}", "endpoint": self.api_page, "methods": ["POST"], "auth": "bear", "summary": "切换分页"},
            {"path": "/ping", "endpoint": self.api_ping, "methods": ["GET"], "auth": "bear", "summary": "刷新页面"},
        ]

    def api_ping(self) -> dict:
        return {"success": True}

    def api_start(self, torrent_hash: str) -> dict:
        client = self._client()
        ok = bool(client and client.start_torrents(ids=torrent_hash))
        return {"success": ok}

    def api_stop(self, torrent_hash: str) -> dict:
        client = self._client()
        ok = bool(client and client.stop_torrents(ids=torrent_hash))
        return {"success": ok}

    def api_delete(self, torrent_hash: str) -> dict:
        if not self._allow_delete:
            return {"success": False, "message": "未开启删除权限"}
        client = self._client()
        ok = bool(client and client.delete_torrents(delete_file=False, ids=torrent_hash))
        return {"success": ok}

    def api_limit(self, torrent_hash: str, limit: int) -> dict:
        client = self._client()
        if not client:
            return {"success": False}
        value = max(0, int(limit))
        ok = bool(client.change_torrent(hash_string=torrent_hash, download_limit=value, upload_limit=value))
        return {"success": ok}

    def api_start_all(self) -> dict:
        client = self._client()
        if not client:
            return {"success": False}
        torrents, error = client.get_torrents()
        if error:
            return {"success": False}
        hashes = [
            item.get("hash") for item in torrents
            if item.get("hash") and _state_group(item.get("state")) == "paused"
        ]
        if not hashes:
            return {"success": True, "count": 0}
        return {"success": bool(client.start_torrents(ids=hashes)), "count": len(hashes)}

    def api_stop_all(self) -> dict:
        client = self._client()
        if not client:
            return {"success": False}
        torrents, error = client.get_torrents()
        if error:
            return {"success": False}
        hashes = [
            item.get("hash") for item in torrents
            if item.get("hash") and _state_group(item.get("state")) in ("downloading", "seeding")
        ]
        if not hashes:
            return {"success": True, "count": 0}
        return {"success": bool(client.stop_torrents(ids=hashes)), "count": len(hashes)}

    def api_hr_scan(self) -> dict:
        return self.hr_scan()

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
            return info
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
        return info

    def api_speed(self, limit: int) -> dict:
        """设置全局下载/上传限速，0 表示不限速。"""
        client = self._client()
        if not client:
            return {"success": False}
        value = max(0, int(limit))
        return {"success": bool(client.set_speed_limit(download_limit=value, upload_limit=value))}

    def api_filter(self, status: str) -> dict:
        self._filter = status if status in ("all", "downloading", "seeding", "paused", "error") else "all"
        self._page = 0
        return {"success": True}

    def api_page(self, page: int) -> dict:
        self._page = max(0, int(page))
        return {"success": True}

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

    def get_page(self) -> List[dict]:
        """任务管理页面。"""
        if not self._enabled:
            return [{
                "component": "VAlert",
                "props": {"type": "warning", "variant": "tonal", "text": "插件未启用，请先在配置页启用。"},
            }]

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
