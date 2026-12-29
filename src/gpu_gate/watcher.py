"""P0 硬抢占仲裁器（LoRA 训练独占保护 / 游戏自动扫描 / 专业 DCC 双模式 / 未知大显存兜底）。"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from .config import GateConfig
from .gpu_monitor import (
    GpuStats,
    PdhProcessVramReader,
    ProcessSnapshot,
    discover_game_dirs,
    list_processes,
    query_gpu_stats,
)


@dataclass
class PreemptTrigger:
    kind: str  # train_exclusive | game | dcc_mode1 | dcc_mode2 | unknown_gpu | manual_pause
    label: str
    pid: int = 0
    vram_mib: float = 0.0
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "label": self.label,
            "pid": self.pid,
            "vram_mib": round(self.vram_mib, 1),
            "detail": self.detail,
        }


@dataclass
class ArbiterStatus:
    preempted: bool = False
    manual_paused: bool = False
    cooldown_remaining_s: float = 0.0
    triggers: list[PreemptTrigger] = field(default_factory=list)
    scanned_game_count: int = 0
    gpu: GpuStats = field(default_factory=GpuStats)
    last_check_ts: float = 0.0
    external_comfyui: list[dict] = field(default_factory=list)
    external_hold_reason: str = ""
    deferred_comfyui: list[dict] = field(default_factory=list)

    @property
    def primary_reason(self) -> str:
        if self.manual_paused:
            return "manual_pause"
        if self.triggers:
            t = self.triggers[0]
            if t.kind == "unknown_gpu" and t.label.startswith("外部 "):
                return t.label
            return f"{t.kind}:{t.label}"
        if self.external_hold_reason:
            return self.external_hold_reason
        if self.cooldown_remaining_s > 0:
            return f"cooldown:{int(self.cooldown_remaining_s)}s"
        return ""

    def to_dict(self) -> dict:
        return {
            "preempted": self.preempted,
            "manual_paused": self.manual_paused,
            "primary_reason": self.primary_reason,
            "cooldown_remaining_s": round(self.cooldown_remaining_s, 1),
            "triggers": [t.to_dict() for t in self.triggers],
            "scanned_game_count": self.scanned_game_count,
            "gpu": {
                "used_mib": self.gpu.used_mib,
                "free_mib": self.gpu.free_mib,
                "total_mib": self.gpu.total_mib,
                "util_pct": self.gpu.util_pct,
                "temp_c": self.gpu.temp_c,
                "power_w": self.gpu.power_w,
                "power_limit_w": self.gpu.power_limit_w,
                "fan_pct": self.gpu.fan_pct,
            },
            "last_check_ts": self.last_check_ts,
            "external_comfyui": self.external_comfyui,
            "external_hold_reason": self.external_hold_reason,
            "deferred_comfyui": self.deferred_comfyui,
        }


_COMFY_PORT_RE = re.compile(r"--port(?:=|\s+)(\d+)")


def parse_comfyui_port(cmdline: str) -> int:
    """从 ComfyUI 命令行解析监听端口，未显式指定时回退默认 8188。"""
    m = _COMFY_PORT_RE.search(cmdline or "")
    return int(m.group(1)) if m else 8188


def find_external_comfyui_procs(
    procs: list[ProcessSnapshot],
    pid_vram_mib: dict[int, float],
    managed_parents: set[str],
) -> list[dict]:
    """查找非 llama-swap 托管的外部 ComfyUI 实例，供原生 /queue 与 /free 协同调度。"""
    procs_by_pid = {p.pid: p for p in procs}
    found: list[dict] = []
    seen_ports: set[int] = set()
    for p in procs:
        cmd_l = _norm_path(p.cmdline)
        if "comfyui\\main.py" not in cmd_l:
            continue
        if has_ancestor_exe(p.pid, procs_by_pid, managed_parents):
            continue
        port = parse_comfyui_port(p.cmdline)
        if port in seen_ports:
            continue
        seen_ports.add(port)
        found.append(
            {
                "port": port,
                "pid": p.pid,
                "vram_mib": round(float(pid_vram_mib.get(p.pid, 0.0)), 1),
            }
        )
    return found


def _norm_path(p: str) -> str:
    return (p or "").replace("/", "\\").lower()


def _friendly_process_label(p: ProcessSnapshot, cmd_l: str, is_unmanaged_engine: bool) -> str:
    """将未托管或命令行可识别的外部进程映射为直观名称，避免只显示 python.exe。"""
    if "comfyui\\main.py" in cmd_l:
        return "外部 ComfyUI"
    if "voxcpm2" in cmd_l:
        return "外部 VoxCPM2"
    if "gpt-sovits" in cmd_l or "api_v2.py" in cmd_l:
        return "外部 GPT-SoVITS"
    if is_unmanaged_engine:
        return f"外部 {p.name}" if p.name else f"外部 pid-{p.pid}"
    return p.name or f"pid-{p.pid}"


def has_ancestor_exe(
    pid: int,
    procs_by_pid: dict[int, ProcessSnapshot],
    ancestor_exes: set[str],
    max_depth: int = 16,
) -> bool:
    """检查指定进程的祖先进程链是否包含任意托管父进程名（防环路、限深度）。"""
    if not ancestor_exes:
        return False
    cur = procs_by_pid.get(pid)
    visited: set[int] = {pid}
    for _ in range(max_depth):
        if cur is None or cur.ppid <= 0 or cur.ppid in visited:
            return False
        visited.add(cur.ppid)
        parent = procs_by_pid.get(cur.ppid)
        if parent is None:
            return False
        # 防止 Windows PID 复用：真实父进程不可能晚于子进程创建
        if cur.create_time > 0 and parent.create_time > 0 and parent.create_time > cur.create_time:
            return False
        if parent.name.lower() in ancestor_exes:
            return True
        cur = parent
    return False


def detect_triggers(
    cfg_pre: dict,
    procs: list[ProcessSnapshot],
    pid_vram_mib: dict[int, float],
    game_dirs: list[str],
) -> list[PreemptTrigger]:
    """纯函数判定当前 P0 触发源，方便 100% 确定性单元测试。"""
    train_dirs = [_norm_path(d).rstrip("\\") + "\\" for d in (cfg_pre.get("train_protect_dirs") or [])]
    dcc1 = {x.lower() for x in (cfg_pre.get("dcc_mode1_exes") or [])}
    dcc2 = {x.lower() for x in (cfg_pre.get("dcc_mode2_exes") or [])}
    dcc2_sub = [x.lower() for x in (cfg_pre.get("dcc_mode2_substrings") or [])]
    excluded_exes = {x.lower() for x in (cfg_pre.get("excluded_exes") or [])}
    managed_only_exes = {x.lower() for x in (cfg_pre.get("managed_only_excluded_exes") or [])}
    managed_only_cmd = [_norm_path(x) for x in (cfg_pre.get("managed_only_excluded_cmdline_substrings") or []) if x]
    managed_parents = {
        x.lower() for x in (cfg_pre.get("managed_parent_exes") or ["llama-swap.exe", "llama-swap"])
    }
    excluded_cmd = [x.lower() for x in (cfg_pre.get("excluded_cmdline_substrings") or [])]
    mode2_thresh = float(cfg_pre.get("mode2_vram_threshold_mib", 2500))
    unknown_thresh = float(cfg_pre.get("unknown_vram_threshold_mib", 4000))
    procs_by_pid = {p.pid: p for p in procs}

    triggers: list[PreemptTrigger] = []
    seen_keys: set[tuple[str, str]] = set()

    def _push(t: PreemptTrigger) -> None:
        key = (t.kind, t.label.lower())
        if key not in seen_keys:
            seen_keys.add(key)
            triggers.append(t)

    for p in procs:
        name_l = p.name.lower()
        exe_l = _norm_path(p.exe)
        cmd_l = _norm_path(p.cmdline)
        vram = float(pid_vram_mib.get(p.pid, 0.0))

        # 1. LoRA 本地微调训练（P0 独占保护，严禁杀训练进程）
        for td in train_dirs:
            td_bare = td.rstrip("\\")
            if (exe_l and exe_l.startswith(td)) or (td_bare and td_bare in cmd_l):
                _push(
                    PreemptTrigger(
                        kind="train_exclusive",
                        label=p.name or "TrainLora",
                        pid=p.pid,
                        vram_mib=vram,
                        detail=f"匹配训练保护目录: {td_bare}",
                    )
                )
                break

        # 排除平台自身、系统合成与启动器进程；
        # 若进程命中 managed_only_excluded_*，则仅在确认由 llama-swap 托管拉起时才放行。
        is_unmanaged_engine = False
        if name_l in managed_only_exes or any(sub in cmd_l for sub in managed_only_cmd):
            if has_ancestor_exe(p.pid, procs_by_pid, managed_parents):
                continue
            is_unmanaged_engine = True
        else:
            is_excluded = name_l in excluded_exes or any(sub in cmd_l for sub in excluded_cmd)
            if is_excluded:
                continue

        # 2. 自动扫描游戏目录（Steam / Epic / 独立游戏）
        if exe_l:
            matched_game = None
            for gd in game_dirs:
                if exe_l.startswith(gd):
                    matched_game = gd.rstrip("\\").split("\\")[-1]
                    break
            if matched_game:
                _push(
                    PreemptTrigger(
                        kind="game",
                        label=matched_game,
                        pid=p.pid,
                        vram_mib=vram,
                        detail=p.exe,
                    )
                )
                continue

        # 3. 专业 DCC 模式 I（启动即硬抢占）
        if name_l in dcc1:
            _push(
                PreemptTrigger(
                    kind="dcc_mode1",
                    label=p.name,
                    pid=p.pid,
                    vram_mib=vram,
                    detail=p.exe,
                )
            )
            continue

        # 4. 专业 DCC 模式 II（进程存在且显存 > mode2_thresh）
        if name_l in dcc2 or any(sub in name_l for sub in dcc2_sub):
            if vram > mode2_thresh:
                _push(
                    PreemptTrigger(
                        kind="dcc_mode2",
                        label=p.name,
                        pid=p.pid,
                        vram_mib=vram,
                        detail=f"显存 {vram:.0f} MiB > 阈值 {mode2_thresh:.0f} MiB",
                    )
                )
            continue

        # 5. 未知原生 GPU 程序 / 非 llama-swap 托管外部引擎兜底（单进程显存突增 > unknown_thresh）
        if vram > unknown_thresh:
            detail_msg = (
                f"非 llama-swap 托管的外部进程，显存 {vram:.0f} MiB > 阈值 {unknown_thresh:.0f} MiB"
                if is_unmanaged_engine
                else f"未知进程显存 {vram:.0f} MiB > 阈值 {unknown_thresh:.0f} MiB"
            )
            _push(
                PreemptTrigger(
                    kind="unknown_gpu",
                    label=_friendly_process_label(p, cmd_l, is_unmanaged_engine),
                    pid=p.pid,
                    vram_mib=vram,
                    detail=detail_msg,
                )
            )

    order = {"train_exclusive": 0, "game": 1, "dcc_mode1": 2, "dcc_mode2": 3, "unknown_gpu": 4}
    triggers.sort(key=lambda t: (order.get(t.kind, 9), -t.vram_mib))
    return triggers


class PreemptionArbiter:
    """周期监测 P0 抢占源与冷却恢复状态，并向调度器发出抢占/恢复回调。"""

    def __init__(
        self,
        config: GateConfig,
        *,
        on_preempt: Callable[[str, list[PreemptTrigger]], None] | None = None,
        on_recover: Callable[[], None] | None = None,
        process_provider: Callable[[], list[ProcessSnapshot]] = list_processes,
        vram_provider: Callable[[], dict[int, float]] | None = None,
        gpu_stats_provider: Callable[[], GpuStats] = query_gpu_stats,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self._on_preempt = on_preempt
        self._on_recover = on_recover
        self._process_provider = process_provider
        self._pdh_reader = PdhProcessVramReader() if vram_provider is None else None
        self._vram_provider = vram_provider or self._pdh_reader.read_pid_vram_mib  # type: ignore[union-attr]
        self._gpu_stats_provider = gpu_stats_provider
        self._clock = clock

        self._lock = threading.RLock()
        self._manual_paused = False
        self._preempted = False
        self._last_trigger_ts: float | None = None
        self._last_discovery_ts = 0.0
        self._game_dirs: list[str] = []
        self._external_hold_reason = ""
        self._status = ArbiterStatus()

    def refresh_game_dirs(self, force: bool = False) -> list[str]:
        cfg_pre = self.config.preemption
        interval = float(cfg_pre.get("discovery_seconds", 60.0))
        now = self._clock()
        if force or not self._game_dirs or (now - self._last_discovery_ts) >= interval:
            self._game_dirs = discover_game_dirs(
                cfg_pre.get("steam_vdf_paths") or [],
                cfg_pre.get("extra_game_dirs") or [],
            )
            self._last_discovery_ts = now
        return self._game_dirs

    def set_manual_paused(self, paused: bool, *, emit_callback: bool = True) -> ArbiterStatus:
        """人工一键暂停 AI 并释放显存 / 恢复运行。"""
        fire_preempt = False
        fire_recover = False
        with self._lock:
            self._manual_paused = paused
            if paused:
                if not self._preempted:
                    self._preempted = True
                    fire_preempt = True
                self._status.manual_paused = True
                self._status.preempted = True
                self._status.cooldown_remaining_s = 0.0
            else:
                self._status.manual_paused = False
                if not self._status.triggers and not self._external_hold_reason and self._preempted:
                    self._preempted = False
                    self._last_trigger_ts = None
                    self._status.preempted = False
                    self._status.cooldown_remaining_s = 0.0
                    fire_recover = True
            snap = self._status
        if emit_callback:
            if fire_preempt and self._on_preempt:
                self._on_preempt("manual_pause", [PreemptTrigger(kind="manual_pause", label="人工暂停")])
            elif fire_recover and self._on_recover:
                self._on_recover()
        return snap

    def set_external_hold(self, reason: str) -> tuple[bool, bool]:
        """更新受管外部 ComfyUI 的协作让卡状态，返回 (entered, exited)。"""
        with self._lock:
            prev = self._external_hold_reason
            self._external_hold_reason = reason
            self._status.external_hold_reason = reason
            if reason:
                self._status.preempted = True
                return (not bool(prev)), False
            if not self._manual_paused and not self._status.triggers and not self._preempted:
                self._status.preempted = False
            return False, bool(prev)

    def set_deferred_comfyui(self, items: list[dict]) -> None:
        """更新暂存挂起、等待 LLM 结束后自动重提的外部 ComfyUI 队列摘要。"""
        with self._lock:
            self._status.deferred_comfyui = items

    def tick(self) -> ArbiterStatus:
        """执行一次完整的 P0 采样与状态机推进。"""
        cfg_pre = self.config.preemption
        cooldown = float(cfg_pre.get("cooldown_seconds", 30.0))
        game_dirs = self.refresh_game_dirs()
        procs = self._process_provider()
        pid_vram = self._vram_provider()
        gpu = self._gpu_stats_provider()

        ext_comfy: list[dict] = []
        detect_procs = procs
        if cfg_pre.get("manage_external_comfyui", False):
            managed_parents = {
                x.lower() for x in (cfg_pre.get("managed_parent_exes") or ["llama-swap.exe", "llama-swap"])
            }
            ext_comfy = find_external_comfyui_procs(procs, pid_vram, managed_parents)
            if ext_comfy:
                ext_pids = {int(item["pid"]) for item in ext_comfy}
                detect_procs = [p for p in procs if p.pid not in ext_pids]

        triggers = detect_triggers(cfg_pre, detect_procs, pid_vram, game_dirs)
        now = self._clock()

        fire_preempt = False
        fire_recover = False
        preempt_reason = ""

        with self._lock:
            self._status.gpu = gpu
            self._status.triggers = triggers
            self._status.external_comfyui = ext_comfy
            self._status.scanned_game_count = len(game_dirs)
            self._status.last_check_ts = time.time()
            self._status.manual_paused = self._manual_paused

            if self._manual_paused:
                self._preempted = True
                self._status.preempted = True
                self._status.cooldown_remaining_s = 0.0
            elif triggers:
                self._last_trigger_ts = now
                self._status.cooldown_remaining_s = cooldown
                if not self._preempted:
                    self._preempted = True
                    fire_preempt = True
                    preempt_reason = self._status.primary_reason
                self._status.preempted = True
            else:
                if self._preempted and self._last_trigger_ts is not None:
                    elapsed = now - self._last_trigger_ts
                    rem = max(0.0, cooldown - elapsed)
                    self._status.cooldown_remaining_s = rem
                    if rem <= 0.0:
                        self._preempted = False
                        self._last_trigger_ts = None
                        self._status.preempted = bool(self._external_hold_reason)
                        fire_recover = not bool(self._external_hold_reason)
                else:
                    self._status.cooldown_remaining_s = 0.0
                    self._status.preempted = bool(self._external_hold_reason)
            snap = self._status

        if fire_preempt and self._on_preempt:
            self._on_preempt(preempt_reason, triggers)
        elif fire_recover and self._on_recover:
            self._on_recover()
        return snap

    def get_status(self) -> ArbiterStatus:
        with self._lock:
            return self._status

    def close(self) -> None:
        if self._pdh_reader is not None:
            self._pdh_reader.close()
