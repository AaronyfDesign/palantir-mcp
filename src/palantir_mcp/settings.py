"""Startup-only settings: no tool can mutate the permission level."""

import math
import shutil
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path


class Level(StrEnum):
    READ = "read"
    PATCH = "patch"
    FULL = "full"


@dataclass(frozen=True)
class Settings:
    level: Level = Level.READ
    exiftool: str = field(default_factory=lambda: shutil.which("exiftool") or "exiftool")
    log_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parents[2] / "logs")
    allow_roots: tuple[Path, ...] = ()
    timeout_seconds: float = 30.0
    max_xmp_bytes: int = 16 * 1024 * 1024
    max_image_bytes: int = 512 * 1024 * 1024
    max_thumbnail_size: int = 4096
    transport: str = "stdio"
    port: int = 8765
    bridge_port: int = 8766
    nx_bridge_port: int = 8769
    ps_bridge_port: int = 8770
    auto_reread: bool = True
    reread_delay: float = 3.0
    reread_poll: float = 0.5

    def __post_init__(self) -> None:
        if self.transport not in {"stdio", "http"}:
            raise ValueError("transport 必须是 stdio 或 http")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("port 必须是 1..65535 的整数")
        if type(self.bridge_port) is not int or not 1 <= self.bridge_port <= 65535:
            raise ValueError("bridge_port 必须是 1..65535 的整数")
        if type(self.nx_bridge_port) is not int or not 1 <= self.nx_bridge_port <= 65535:
            raise ValueError("nx_bridge_port 必须是 1..65535 的整数")
        if type(self.ps_bridge_port) is not int or not 1 <= self.ps_bridge_port <= 65535:
            raise ValueError("ps_bridge_port 必须是 1..65535 的整数")
        if type(self.auto_reread) is not bool:
            raise ValueError("auto_reread 必须是 bool")
        for name, minimum, maximum in (("reread_delay", 0, 30), ("reread_poll", 0.1, 5)):
            value = getattr(self, name)
            if (type(value) not in (int, float) or not minimum <= value <= maximum
                    or not math.isfinite(value)):
                raise ValueError(f"{name} 必须是 {minimum}..{maximum} 的有限数字，不接受 bool")
        level = Level(self.level)
        object.__setattr__(self, "level", level)
        object.__setattr__(self, "log_dir", self.log_dir.expanduser().absolute())
        object.__setattr__(self, "allow_roots", tuple(p.resolve() for p in self.allow_roots))

    def public(self) -> dict:
        return {
            "level": self.level.value,
            "level_locked_by_client": True,
            "transport": self.transport,
            "http": {"host": "127.0.0.1", "port": self.port, "mcp_path": "/mcp",
                     "stateless": True, "json_response": True},
            "exiftool": self.exiftool,
            "log_dir": str(self.log_dir),
            "allow_roots": [str(p) for p in self.allow_roots],
            "path_policy": "allowed roots" if self.allow_roots else "all local absolute paths",
            "timeout_seconds": self.timeout_seconds,
            "max_xmp_bytes": self.max_xmp_bytes,
            "max_image_bytes": self.max_image_bytes,
            "max_thumbnail_size": self.max_thumbnail_size,
            "writes_enabled": self.level != Level.READ and bool(self.allow_roots),
            "write_path_policy": "explicit allow_roots required; existing sidecars only",
            "batch_enabled": self.level == Level.FULL and bool(self.allow_roots),
            "bridge": {
                "host": "127.0.0.1", "port": self.bridge_port, "loopback_only": True,
                "channel": "Lightroom SDK via independent HTTP bridge", "copy_only": True,
                "permission_granted": self.level != Level.READ and bool(self.allow_roots),
                "requires_bridge_permission": True,
                "permission_policy": "intersection of MCP and independent bridge startup gates",
                "snapshot_policy": "current Lightroom selection only; path is not a lookup",
                "result_policy": "request_id and allowed photo path must match the stored job",
                "auto_replay": False, "history_verified": False, "preview_verified": False,
                "gui_verified": False, "starts_lightroom": False, "clicks_menus": False,
                "sdk_may_select_working_copy_and_switch_develop": True,
            },
            "nx_bridge": {
                "host": "127.0.0.1", "port": self.nx_bridge_port, "loopback_only": True,
                "channel": "Nikon NX Studio dylib via independent HTTP bridge & .nksc sidecar",
                "backup_policy": ".palantir.bak created before every .nksc write",
                "permission_granted": self.level != Level.READ and bool(self.allow_roots),
                "requires_bridge_permission": True,
                "permission_policy": "intersection of MCP and independent NX bridge startup gates",
                "auto_replay": False, "starts_nx_studio": False,
            },
            "ps_bridge": {
                "host": "127.0.0.1", "port": self.ps_bridge_port, "loopback_only": True,
                "channel": "Adobe Photoshop UXP via independent HTTP bridge",
                "non_destructive_default": True,
                "permission_granted": self.level != Level.READ and bool(self.allow_roots),
                "requires_bridge_permission": True,
                "permission_policy": "intersection of MCP and independent PS bridge startup gates",
                "auto_replay": False, "starts_photoshop": False,
            },
            "auto_sync": {
                "auto_reread": self.auto_reread,
                "reread_delay": self.reread_delay, "reread_poll": self.reread_poll,
                "startup_only": True, "deadline_seconds": 60.0,
                "deadline_policy": "MCP includes file writes; HTTP starts at route entry "
                                   "including body transfer and validation; monotonic time",
                "delay_note": "默认 3s 为临时值，尚未实测校准；并非 GUI 完成等待保证",
                "permission_granted": self.level != Level.READ and bool(self.allow_roots),
                "plugin_path": "/sidecar/sync",
                "plugin_context_policy": "必须提供 expected_context 的 catalog_id、photo_id、"
                                         "settings；不自动认可首次 SDK 状态",
                "preflight_policy": "preflight 仅能核验可映射标量，未知/结构设置拒绝重读，"
                                    "不宣称消冲突",
                "disconnect_policy": "HTTP 每 0.1s 检查断连并取消后续同步；"
                                     "已进入的线程等待退出，不放弃等待或自动重试",
                "selection_policy": "依赖只读 SDK 当前完整选区，"
                                    "必须恰好等于全部成功且 changed 的目标；"
                                    "整批只派发一次菜单，不逐张选择或重读",
                "result_policy": "parameters_verified 必须同时具有 catalog_verified、"
                                 "sidecar_verified、dispatched 全 true 的证据；仅参数核验，"
                                 "不是 completed；冲突图标和 Develop GUI 仍需人工核对",
                "disabled_policy": "--no-auto-reread 关闭默认自动后续，仅写侧载，不触发 UI；"
                                   "请手动从文件读取元数据，勿重新应用方案",
                "auto_replay": False, "gui_verified": False, "completion_verified": False,
            },
            "reread": {
                "channel": "applescript", "default_dry_run": True,
                "permission_granted": self.level != Level.READ and bool(self.allow_roots),
                "requires": ["macOS", "existing Lightroom process", "Accessibility permission",
                             "foreground and human-confirmed single original for actual dispatch"],
                "selection_verified": False, "completion_verified": False,
                "starts_or_activates_lightroom": False,
            },
        }
