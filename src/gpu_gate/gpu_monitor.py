"""GPU 显存采集（nvidia-smi + Windows PDH WDDM 进程显存）与游戏目录自动扫描。"""
from __future__ import annotations

import ctypes
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import psutil

_PID_RE = re.compile(r"^pid_(\d+)_", re.IGNORECASE)
_VDF_PATH_RE = re.compile(r'"path"\s+"([^"]+)"', re.IGNORECASE)


@dataclass
class GpuStats:
    used_mib: int = 0
    free_mib: int = 0
    total_mib: int = 0
    util_pct: int = 0
    temp_c: int = 0
    power_w: float | None = None
    power_limit_w: float | None = None
    fan_pct: int | None = None


def _opt_float(raw: str) -> float | None:
    s = (raw or "").strip()
    if not s or "n/a" in s.lower() or "not supported" in s.lower():
        return None
    try:
        return round(float(s), 2)
    except ValueError:
        return None


def _opt_int(raw: str) -> int | None:
    v = _opt_float(raw)
    return int(round(v)) if v is not None else None


def query_gpu_stats(timeout: float = 3.0) -> GpuStats:
    """读取主 GPU 的显存、利用率、温度、功耗、功耗上限与风扇转速。"""
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.free,memory.total,utilization.gpu,temperature.gpu,power.draw,power.limit,fan.speed",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=timeout,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        line = out.strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        return GpuStats(
            used_mib=int(round(float(parts[0]))),
            free_mib=int(round(float(parts[1]))),
            total_mib=int(round(float(parts[2]))),
            util_pct=int(round(float(parts[3]))),
            temp_c=int(round(float(parts[4]))),
            power_w=_opt_float(parts[5]) if len(parts) > 5 else None,
            power_limit_w=_opt_float(parts[6]) if len(parts) > 6 else None,
            fan_pct=_opt_int(parts[7]) if len(parts) > 7 else None,
        )
    except Exception:
        return GpuStats()


# =========================================================================
# Windows WDDM 单进程专用显存采集（直接调用 pdh.dll，毫秒级、零子进程开销）
# =========================================================================
_PDH_FMT_LARGE = 0x00000400
_PDH_MORE_DATA = 0x800007D2


class _PDH_FMT_COUNTERVALUE_LARGE(ctypes.Structure):
    _fields_ = [
        ("CStatus", ctypes.c_uint32),
        ("_pad", ctypes.c_uint32),
        ("largeValue", ctypes.c_int64),
    ]


class _PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [
        ("szName", ctypes.c_wchar_p),
        ("FmtValue", _PDH_FMT_COUNTERVALUE_LARGE),
    ]


class PdhProcessVramReader:
    r"""读取 Windows WDDM `\GPU Process Memory(*)\Dedicated Usage` 按 PID 汇总（单位 MiB）。"""

    def __init__(self) -> None:
        self._available = False
        self._query = ctypes.c_void_p()
        self._counter = ctypes.c_void_p()
        self._pdh = None
        if sys.platform != "win32":
            return
        try:
            pdh = ctypes.WinDLL("pdh.dll")
            pdh.PdhOpenQueryW.argtypes = [ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_void_p)]
            pdh.PdhOpenQueryW.restype = ctypes.c_uint32
            pdh.PdhAddEnglishCounterW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            pdh.PdhAddEnglishCounterW.restype = ctypes.c_uint32
            pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            pdh.PdhCollectQueryData.restype = ctypes.c_uint32
            pdh.PdhGetFormattedCounterArrayW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.POINTER(ctypes.c_uint32),
                ctypes.c_void_p,
            ]
            pdh.PdhGetFormattedCounterArrayW.restype = ctypes.c_uint32
            pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            pdh.PdhCloseQuery.restype = ctypes.c_uint32

            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(self._query)) != 0:
                return
            counter_path = r"\GPU Process Memory(*)\Dedicated Usage"
            if pdh.PdhAddEnglishCounterW(self._query, counter_path, 0, ctypes.byref(self._counter)) != 0:
                pdh.PdhCloseQuery(self._query)
                return
            pdh.PdhCollectQueryData(self._query)
            self._pdh = pdh
            self._available = True
        except Exception:
            self._available = False

    def read_pid_vram_mib(self) -> dict[int, float]:
        """返回 {pid: dedicated_vram_mib}；失败或非 Windows 返回空字典。"""
        if not self._available or self._pdh is None:
            return {}
        try:
            pdh = self._pdh
            if pdh.PdhCollectQueryData(self._query) != 0:
                return {}
            buf_size = ctypes.c_uint32(0)
            item_count = ctypes.c_uint32(0)
            status = pdh.PdhGetFormattedCounterArrayW(
                self._counter,
                _PDH_FMT_LARGE,
                ctypes.byref(buf_size),
                ctypes.byref(item_count),
                None,
            )
            if status not in (0, _PDH_MORE_DATA) or buf_size.value == 0:
                return {}
            buf = ctypes.create_string_buffer(buf_size.value)
            status = pdh.PdhGetFormattedCounterArrayW(
                self._counter,
                _PDH_FMT_LARGE,
                ctypes.byref(buf_size),
                ctypes.byref(item_count),
                buf,
            )
            if status != 0:
                return {}
            items = ctypes.cast(buf, ctypes.POINTER(_PDH_FMT_COUNTERVALUE_ITEM_W))
            result: dict[int, float] = {}
            for i in range(item_count.value):
                item = items[i]
                name = item.szName or ""
                m = _PID_RE.match(name)
                if not m or item.FmtValue.CStatus not in (0, 1):
                    continue
                val = item.FmtValue.largeValue
                if val <= 0:
                    continue
                pid = int(m.group(1))
                result[pid] = result.get(pid, 0.0) + val / (1024.0 * 1024.0)
            return result
        except Exception:
            return {}

    def close(self) -> None:
        if self._available and self._pdh is not None:
            try:
                self._pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
            self._available = False


@dataclass
class ProcessSnapshot:
    pid: int
    name: str
    exe: str
    cmdline: str
    ppid: int = 0
    create_time: float = 0.0


def list_processes() -> list[ProcessSnapshot]:
    """枚举当前系统进程快照（忽略权限受限或瞬时退出的进程）。"""
    out: list[ProcessSnapshot] = []
    for proc in psutil.process_iter(["pid", "ppid", "name", "exe", "cmdline", "create_time"]):
        try:
            info = proc.info
            name = (info.get("name") or "").strip()
            exe = (info.get("exe") or "").strip()
            cmd_list = info.get("cmdline") or []
            cmdline = " ".join(cmd_list) if isinstance(cmd_list, list) else str(cmd_list)
            out.append(
                ProcessSnapshot(
                    pid=int(info["pid"]),
                    name=name,
                    exe=exe,
                    cmdline=cmdline,
                    ppid=int(info.get("ppid") or 0),
                    create_time=float(info.get("create_time") or 0.0),
                )
            )
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        except Exception:
            continue
    return out


def parse_steam_library_paths(vdf_path: Path) -> list[Path]:
    """从 Steam libraryfolders.vdf 中解析所有库根目录。"""
    if not vdf_path.exists():
        return []
    try:
        text = vdf_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return []
    paths: list[Path] = []
    for raw in _VDF_PATH_RE.findall(text):
        normalized = raw.replace("\\\\", "\\")
        paths.append(Path(normalized))
    return paths


_IGNORED_STEAM_COMMON = {
    "steam controller configs",
    "steamworks shared",
    "steamlinuxruntime",
    "proton",
}


def discover_game_dirs(steam_vdf_paths: list[str], extra_game_dirs: list[str]) -> list[str]:
    """自动扫描 Steam 全部游戏子目录 + 手动独立游戏目录，返回归一化小写路径前缀列表。"""
    found: dict[str, str] = {}

    def _add(p: Path) -> None:
        norm = str(p).replace("/", "\\").rstrip("\\").lower() + "\\"
        if norm != "\\":
            found[norm] = str(p)

    for vdf in steam_vdf_paths:
        for lib_root in parse_steam_library_paths(Path(vdf)):
            common_dir = lib_root / "steamapps" / "common"
            if not common_dir.exists():
                continue
            try:
                for child in common_dir.iterdir():
                    if child.is_dir():
                        cname = child.name.lower()
                        if any(cname == ig or cname.startswith(ig) for ig in _IGNORED_STEAM_COMMON):
                            continue
                        _add(child)
            except Exception:
                continue

    for extra in extra_game_dirs:
        p = Path(extra)
        if p.exists() and p.is_dir():
            _add(p)

    return sorted(found.keys())
