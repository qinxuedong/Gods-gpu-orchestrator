"""聚合 llama-swap v286 原生统计、明细、性能与硬件接口，供 :9000 全中文看板展示。"""
from __future__ import annotations

from typing import Any

import httpx
import psutil

from .config import GateConfig

_VALID_WINDOWS = {"1h", "12h", "24h", "7d", "30d"}
_TASK_LABELS = {
    "chat": "对话",
    "embedding": "向量",
    "completion": "补全",
    "audio": "音频",
    "speech": "语音",
    "image": "生图",
    "rerank": "重排",
    "upstream": "透传",
}


_VALID_PERF_WINDOWS = {
    "5m": 300,
    "15m": 900,
    "1h": 3600,
}


def _downsample_pair(t: list[int], v: list[float], max_points: int = 120) -> tuple[list[int], list[float]]:
    """均匀降采样时间序列，控制前端渲染点数并始终保留最后一个最新点。"""
    n = min(len(t), len(v))
    if n == 0:
        return [], []
    if n <= max_points:
        return t[-n:], v[-n:]
    step = (n - 1) / (max_points - 1)
    idxs = sorted({int(round(i * step)) for i in range(max_points - 1)} | {n - 1})
    return [t[i] for i in idxs], [v[i] for i in idxs]


def _slice_since(t: list[int], v: list[float], cutoff_ms: int) -> tuple[list[int], list[float]]:
    n = min(len(t), len(v))
    if n == 0:
        return [], []
    tt, vv = t[-n:], v[-n:]
    if cutoff_ms <= 0:
        return tt, vv
    start = 0
    for i, ts in enumerate(tt):
        if ts >= cutoff_ms:
            start = i
            break
    else:
        return tt[-1:], vv[-1:]
    return tt[start:], vv[start:]


class TelemetryAggregator:
    """无侵入通过 HTTP 聚合 llama-swap 的 /api/metrics/*、/api/performance 与 /api/hardware。"""

    def __init__(self, config: GateConfig, http_client: httpx.AsyncClient | None = None):
        self.config = config
        self._http = http_client

    @property
    def base_url(self) -> str:
        return self.config.server.get("llama_swap_url", "http://127.0.0.1:9001").rstrip("/")

    def _get_client(self) -> tuple[httpx.AsyncClient, bool]:
        if self._http is not None:
            return self._http, False
        return httpx.AsyncClient(timeout=5.0), True

    async def _get_json(self, client: httpx.AsyncClient, path: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        try:
            r = await client.get(f"{self.base_url}{path}", params=params, timeout=5.0)
            if r.status_code == 200:
                return r.json()
        except Exception:
            return None
        return None

    async def fetch_metrics(
        self,
        *,
        window: str = "7d",
        model: str = "",
        timezone: str = "Asia/Shanghai",
        page: int = 1,
        limit: int = 25,
    ) -> dict[str, Any]:
        win = window if window in _VALID_WINDOWS else "7d"
        q_common: dict[str, Any] = {"window": win, "timezone": timezone}
        if model:
            q_common["model"] = model
        q_act: dict[str, Any] = {"page": max(1, page), "limit": min(100, max(1, limit))}
        if model:
            q_act["model"] = model

        client, own = self._get_client()
        try:
            overview = await self._get_json(client, "/api/metrics/overview", q_common)
            diagnostics = await self._get_json(client, "/api/metrics/diagnostics", q_common)
            activity = await self._get_json(client, "/api/metrics/activity", q_act)
        finally:
            if own:
                await client.aclose()

        if overview is None:
            return {
                "available": False,
                "window": win,
                "summary": {
                    "requests": 0,
                    "http_errors": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_tokens": 0,
                    "cache_hit_rate": 0.0,
                    "prefill_tps": 0.0,
                    "decode_tps": 0.0,
                    "p50_ms": 0.0,
                    "p95_ms": 0.0,
                },
                "buckets": [],
                "hourly_tokens": [],
                "models": [],
                "recorded_models": [],
                "tasks": [],
                "activity": {"entries": [], "total": 0, "page": page, "limit": limit, "total_pages": 0},
            }

        buckets = overview.get("buckets") or []
        models = overview.get("models") or []
        total_req = sum(int(b.get("requests") or 0) for b in buckets)
        total_err = sum(int(b.get("http_errors") or 0) for b in buckets)
        total_in = sum(int(b.get("input_tokens") or 0) for b in buckets)
        total_out = sum(int(b.get("output_tokens") or 0) for b in buckets)
        total_cache = sum(int(b.get("cache_tokens") or 0) for b in buckets)
        timed_in = sum(int(b.get("timed_input_tokens") or 0) for b in buckets)
        timed_out = sum(int(b.get("timed_output_tokens") or 0) for b in buckets)
        prompt_ms = sum(float(b.get("prompt_ms") or 0) for b in buckets)
        decode_ms = sum(float(b.get("decode_ms") or 0) for b in buckets)

        cache_hit_rate = round((total_cache / total_in) * 100.0, 1) if total_in > 0 else 0.0
        prefill_tps = round(timed_in / (prompt_ms / 1000.0), 1) if prompt_ms > 0 else 0.0
        decode_tps = round(timed_out / (decode_ms / 1000.0), 1) if decode_ms > 0 else 0.0

        # 从 diagnostics 提取延迟与任务分布
        p50_ms = 0.0
        p95_ms = 0.0
        tasks: list[dict[str, Any]] = []
        if diagnostics:
            diag_models = diagnostics.get("models") or []
            p50_vals = [float((m.get("latency") or {}).get("p50_ms") or 0) for m in diag_models if (m.get("latency") or {}).get("samples", 0) > 0]
            p95_vals = [float((m.get("latency") or {}).get("p95_ms") or 0) for m in diag_models if (m.get("latency") or {}).get("samples", 0) > 0]
            if p50_vals:
                p50_ms = round(sum(p50_vals) / len(p50_vals), 0)
            if p95_vals:
                p95_ms = round(max(p95_vals), 0)
            for t in diagnostics.get("tasks") or []:
                lbl = str(t.get("label") or "")
                tasks.append(
                    {
                        "label": lbl,
                        "label_zh": _TASK_LABELS.get(lbl.lower(), lbl),
                        "requests": int(t.get("requests") or 0),
                    }
                )

        # 规整模型统计并附带占比
        total_tok = total_in + total_out
        norm_models = []
        for m in models:
            mi = int(m.get("input_tokens") or 0)
            mo = int(m.get("output_tokens") or 0)
            mt = mi + mo
            norm_models.append(
                {
                    "model": m.get("model") or "",
                    "requests": int(m.get("requests") or 0),
                    "http_errors": int(m.get("http_errors") or 0),
                    "input_tokens": mi,
                    "output_tokens": mo,
                    "cache_tokens": int(m.get("cache_tokens") or 0),
                    "total_tokens": mt,
                    "share_pct": round((mt / total_tok) * 100.0, 1) if total_tok > 0 else 0.0,
                }
            )
        norm_models.sort(key=lambda x: (-x["total_tokens"], -x["requests"]))

        # 规整明细列表（字段容错，兼容不同版本的 llama-swap）
        act_entries = []
        raw_entries = (
            (activity or {}).get("data")
            or (activity or {}).get("entries")
            or (activity or {}).get("items")
            or []
        )
        for e in raw_entries:
            tk = e.get("tokens") or {}
            task_raw = str(e.get("task") or "")
            act_entries.append(
                {
                    "id": e.get("id"),
                    "timestamp": e.get("timestamp") or "",
                    "model": e.get("model") or "",
                    "task": task_raw,
                    "task_zh": _TASK_LABELS.get(task_raw.lower(), task_raw or "-"),
                    "req_path": e.get("req_path") or "",
                    "status": int(e.get("resp_status_code") or 0),
                    "input_tokens": max(0, int(tk.get("input_tokens") or 0)),
                    "output_tokens": max(0, int(tk.get("output_tokens") or 0)),
                    "cache_tokens": max(0, int(tk.get("cache_tokens") or 0)),
                    "reasoning_tokens": max(0, int(tk.get("reasoning_tokens") or 0)),
                    "tokens_per_second": round(float(tk.get("tokens_per_second") or 0), 1)
                    if float(tk.get("tokens_per_second") or -1) >= 0
                    else None,
                    "prompt_per_second": round(float(tk.get("prompt_per_second") or 0), 1)
                    if float(tk.get("prompt_per_second") or -1) >= 0
                    else None,
                    "duration_ms": int(e.get("duration_ms") or 0),
                    "error_msg": e.get("error_msg") or "",
                }
            )

        return {
            "available": True,
            "window": win,
            "bucket_seconds": int(overview.get("bucket_seconds") or 3600),
            "summary": {
                "requests": total_req,
                "http_errors": total_err,
                "input_tokens": total_in,
                "output_tokens": total_out,
                "cache_tokens": total_cache,
                "cache_hit_rate": cache_hit_rate,
                "prefill_tps": prefill_tps,
                "decode_tps": decode_tps,
                "p50_ms": p50_ms,
                "p95_ms": p95_ms,
            },
            "buckets": buckets,
            "hourly_tokens": overview.get("hourly_tokens") or [],
            "models": norm_models,
            "recorded_models": [m.get("id") for m in (overview.get("recorded_models") or []) if m.get("id")],
            "tasks": tasks,
            "activity": {
                "entries": act_entries,
                "total": int((activity or {}).get("total") or len(act_entries)),
                "page": int((activity or {}).get("page") or page),
                "limit": int((activity or {}).get("limit") or limit),
                "total_pages": int((activity or {}).get("total_pages") or 1),
            },
        }

    async def fetch_performance(self, *, window: str = "15m", max_points: int = 120) -> dict[str, Any]:
        win = window if window in _VALID_PERF_WINDOWS else "15m"
        win_s = _VALID_PERF_WINDOWS[win]

        client, own = self._get_client()
        try:
            perf = await self._get_json(client, "/api/performance")
            hw = await self._get_json(client, "/api/hardware")
        finally:
            if own:
                await client.aclose()

        if not perf or not perf.get("enabled"):
            return {"available": False, "window": win, "gpu": None, "gpus": [], "system": None, "network": None, "hardware": None}

        now_ms = int(perf.get("now") or 0)
        cutoff_ms = (now_ms - win_s * 1000) if now_ms > 0 else 0
        devices = perf.get("devices") or []
        series = perf.get("series") or []

        def _series_map(dev_id: str) -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            for s in series:
                if s.get("device") == dev_id:
                    t_raw = s.get("t") or []
                    v_raw = [float(x) for x in (s.get("v") or [])]
                    t_sl, v_sl = _slice_since(t_raw, v_raw, cutoff_ms)
                    t_ds, v_ds = _downsample_pair(t_sl, v_sl, max_points=max_points)
                    out[str(s.get("metric"))] = {
                        "unit": s.get("unit") or "",
                        "t": t_ds,
                        "v": [round(x, 2) for x in v_ds],
                        "last": round(v_raw[-1], 2) if v_raw else None,
                    }
            return out

        # 全量 GPU 列表（核显 + 独显），标记主力 NVIDIA/RTX 独显
        gpu_devs = [d for d in devices if d.get("kind") == "gpu"]
        primary_gpu = next(
            (d for d in gpu_devs if "nvidia" in str(d.get("name", "")).lower() or "rtx" in str(d.get("name", "")).lower()),
            gpu_devs[0] if gpu_devs else None,
        )
        primary_id = primary_gpu.get("id") if primary_gpu else ""

        gpus_list = []
        for d in gpu_devs:
            did = str(d.get("id") or "")
            gpus_list.append(
                {
                    "id": did,
                    "name": d.get("name") or did,
                    "index": int(d.get("index") or 0),
                    "is_primary": did == primary_id,
                    "metrics": _series_map(did),
                }
            )
        # 主力独显排在最前，其余 GPU（如核显）随后
        gpus_list.sort(key=lambda g: (0 if g["is_primary"] else 1, g["index"], g["id"]))

        # CPU 逐核矩阵（用于热力图）与平均 / 最忙核心曲线
        cpu_series = [s for s in series if str(s.get("device", "")).startswith("cpu:") and s.get("v")]

        def _core_index(s: dict[str, Any]) -> int:
            try:
                return int(str(s.get("device", "cpu:0")).split(":", 1)[1])
            except Exception:
                return 0

        cpu_series.sort(key=_core_index)
        cpu_core_matrix: list[list[float]] = []
        cpu_avg_t: list[int] = []
        cpu_avg_v: list[float] = []
        cpu_max_v: list[float] = []
        cpu_last = 0.0
        cpu_max_last = 0.0
        if cpu_series:
            sliced_cores: list[tuple[list[int], list[float]]] = []
            for s in cpu_series:
                t_raw = s.get("t") or []
                v_raw = [float(x) for x in (s.get("v") or [])]
                t_sl, v_sl = _slice_since(t_raw, v_raw, cutoff_ms)
                t_ds, v_ds = _downsample_pair(t_sl, v_sl, max_points=min(max_points, 120))
                sliced_cores.append((t_ds, [round(max(0.0, min(100.0, x)), 1) for x in v_ds]))
            cpu_core_matrix = [v for _, v in sliced_cores]
            cpu_avg_t = sliced_cores[0][0]
            col_len = max((len(v) for v in cpu_core_matrix), default=0)
            for idx in range(col_len):
                vals = [row[idx] for row in cpu_core_matrix if idx < len(row)]
                if vals:
                    cpu_avg_v.append(round(sum(vals) / len(vals), 1))
                    cpu_max_v.append(round(max(vals), 1))
            latest_vals = [float(s["v"][-1]) for s in cpu_series if s.get("v")]
            if latest_vals:
                cpu_last = round(sum(latest_vals) / len(latest_vals), 1)
                cpu_max_last = round(max(latest_vals), 1)

        sys_metrics = _series_map("system")

        # 网络实时速率汇总（按累计字节差分计算 B/s；优先排除 mihomo 虚拟 TUN 避免与 WLAN 重复计数）
        net_devs = [d for d in devices if d.get("kind") == "net"]
        phys_nets = [d for d in net_devs if "mihomo" not in str(d.get("name", "")).lower()]
        chosen_nets = phys_nets if phys_nets else net_devs
        net_names = [str(d.get("name") or d.get("id")) for d in chosen_nets]
        net_series_by_dev: dict[str, dict[str, tuple[list[int], list[float]]]] = {}
        for s in series:
            dev_id = str(s.get("device") or "")
            metric = str(s.get("metric") or "")
            if metric in ("net.sent", "net.recv") and any(d.get("id") == dev_id for d in chosen_nets):
                t_raw = s.get("t") or []
                v_raw = [float(x) for x in (s.get("v") or [])]
                t_sl, v_sl = _slice_since(t_raw, v_raw, cutoff_ms)
                net_series_by_dev.setdefault(dev_id, {})[metric] = (t_sl, v_sl)

        def _agg_rate(metric_name: str) -> tuple[list[int], list[float]]:
            # 按采样序号对齐计算相邻时间点字节差分速率
            per_dev_rates: list[tuple[list[int], list[float]]] = []
            for dev_metrics in net_series_by_dev.values():
                if metric_name not in dev_metrics:
                    continue
                tt, vv = dev_metrics[metric_name]
                if len(tt) < 2:
                    continue
                rt: list[int] = []
                rv: list[float] = []
                for i in range(1, len(tt)):
                    dt_s = (tt[i] - tt[i - 1]) / 1000.0
                    if dt_s <= 0:
                        continue
                    dv = max(0.0, vv[i] - vv[i - 1])
                    rt.append(tt[i])
                    rv.append(dv / dt_s)
                if rt:
                    per_dev_rates.append((rt, rv))
            if not per_dev_rates:
                return [], []
            ref_t = per_dev_rates[0][0]
            sum_v = [0.0] * len(ref_t)
            for rt, rv in per_dev_rates:
                off = len(ref_t) - len(rt)
                for i, val in enumerate(rv):
                    ti = i + off
                    if 0 <= ti < len(sum_v):
                        sum_v[ti] += val
            return _downsample_pair(ref_t, [round(x, 1) for x in sum_v], max_points=max_points)

        net_t_s, sent_bps_v = _agg_rate("net.sent")
        net_t_r, recv_bps_v = _agg_rate("net.recv")
        net_t = net_t_s or net_t_r

        # 读取物理活跃网卡的协商链路速率（Mbps），跳过虚拟隧道与 Windows 4294Mbps 哨兵值
        link_speeds: dict[str, int] = {}
        try:
            if_stats = psutil.net_if_stats()
            for name in net_names:
                nl = name.lower()
                if any(k in nl for k in ("tailscale", "mihomo", "meta", "tun", "tap", "loopback", "vethernet")):
                    continue
                st = if_stats.get(name)
                if st and st.isup and 0 < st.speed < 4294:
                    link_speeds[name] = int(st.speed)
        except Exception:
            link_speeds = {}

        hw_summary = None
        if hw:
            cpu_info = hw.get("cpu") or {}
            os_info = hw.get("operating_system") or {}
            mem_info = hw.get("memory") or {}
            accs = hw.get("accelerators") or []
            hw_summary = {
                "os": f"{os_info.get('name', '')} ({os_info.get('version', '')})".strip(),
                "cpu_model": cpu_info.get("model") or "",
                "cpu_cores": cpu_info.get("physical_core_count") or 0,
                "cpu_threads": cpu_info.get("logical_thread_count") or 0,
                "ram_total_gib": round(float(mem_info.get("capacity_bytes") or 0) / (1024**3), 1),
                "primary_gpu": (primary_gpu or {}).get("name") or "",
                "accelerators": [
                    {
                        "vendor": a.get("vendor") or "",
                        "model": a.get("model") or "",
                        "driver": (a.get("driver") or {}).get("version") or "",
                    }
                    for a in accs
                    if a.get("model")
                ],
            }

        primary_entry = next((g for g in gpus_list if g["is_primary"]), gpus_list[0] if gpus_list else None)
        return {
            "available": True,
            "window": win,
            "now": now_ms,
            "gpu": {"name": primary_entry["name"], "metrics": primary_entry["metrics"]} if primary_entry else None,
            "gpus": gpus_list,
            "system": {
                "cpu_cores": len(cpu_core_matrix),
                "cpu_avg_pct": cpu_last,
                "cpu_max_pct": cpu_max_last,
                "cpu_t": cpu_avg_t,
                "cpu_avg_v": cpu_avg_v,
                "cpu_max_v": cpu_max_v,
                "cpu_v": cpu_avg_v,  # 兼容旧字段
                "cpu_core_matrix": cpu_core_matrix,
                "mem_t": (sys_metrics.get("mem.used") or {}).get("t") or [],
                "mem_used_v": (sys_metrics.get("mem.used") or {}).get("v") or [],
                "mem_used_bytes": (sys_metrics.get("mem.used") or {}).get("last") or 0,
                "mem_total_bytes": (sys_metrics.get("mem.total") or {}).get("last") or 0,
                "mem_available_bytes": (sys_metrics.get("mem.available") or {}).get("last") or 0,
                "swap_used_bytes": (sys_metrics.get("swap.used") or {}).get("last") or 0,
                "swap_total_bytes": (sys_metrics.get("swap.total") or {}).get("last") or 0,
            },
            "network": {
                "interfaces": net_names,
                "link_speeds_mbps": link_speeds,
                "t": net_t,
                "sent_bps_v": sent_bps_v,
                "recv_bps_v": recv_bps_v,
                "sent_bps_last": sent_bps_v[-1] if sent_bps_v else 0.0,
                "recv_bps_last": recv_bps_v[-1] if recv_bps_v else 0.0,
            },
            "hardware": hw_summary,
        }
