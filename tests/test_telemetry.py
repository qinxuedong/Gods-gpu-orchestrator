"""统计聚合（/api/gate/metrics & /api/gate/performance）、优雅降级与局域网鉴权测试。"""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import yaml

from gpu_gate.gpu_monitor import GpuStats
from gpu_gate.main import create_app


def _write_cfg(tmp_path: Path, *, allow_localhost: bool = True, key_file: str = "") -> Path:
    cfg = tmp_path / "gpu-gate.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "server": {
                    "host": "127.0.0.1",
                    "port": 9000,
                    "llama_swap_url": "http://mock-llama-swap",
                    "api_key_file": key_file,
                    "allow_localhost_without_key": allow_localhost,
                    "db_path": str(tmp_path / "gate.sqlite"),
                    "enable_tray": False,
                },
                "preemption": {"steam_vdf_paths": [], "extra_game_dirs": []},
                "priorities": {"default_priority": 20, "agents": {"antigravity": 100}},
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    return cfg


def test_metrics_and_performance_aggregation(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg_path = _write_cfg(tmp_path)

        async def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/metrics/overview":
                return httpx.Response(
                    200,
                    json={
                        "bucket_seconds": 3600,
                        "buckets": [
                            {
                                "start": 1798171200,
                                "requests": 4,
                                "http_errors": 1,
                                "input_tokens": 1000,
                                "output_tokens": 200,
                                "cache_tokens": 400,
                                "timed_input_tokens": 1000,
                                "timed_output_tokens": 200,
                                "prompt_ms": 500,
                                "decode_ms": 1000,
                            }
                        ],
                        "hourly_tokens": [
                            {"start": 1798178400, "requests": 4, "input_tokens": 1000, "output_tokens": 200}
                        ],
                        "models": [
                            {
                                "model": "Qwen4-35B-A3B",
                                "requests": 4,
                                "http_errors": 1,
                                "input_tokens": 1000,
                                "output_tokens": 200,
                                "cache_tokens": 400,
                            }
                        ],
                        "recorded_models": [{"id": "Qwen4-35B-A3B"}],
                    },
                )
            if req.url.path == "/api/metrics/diagnostics":
                return httpx.Response(
                    200,
                    json={
                        "models": [{"model": "Qwen4-35B-A3B", "latency": {"samples": 4, "p50_ms": 1200, "p95_ms": 3400}}],
                        "tasks": [{"label": "chat", "requests": 4}],
                    },
                )
            if req.url.path == "/api/metrics/activity":
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": 1,
                                "timestamp": "2026-12-25T14:00:00+08:00",
                                "model": "Qwen4-35B-A3B",
                                "task": "chat",
                                "resp_status_code": 200,
                                "duration_ms": 1200,
                                "tokens": {
                                    "input_tokens": 250,
                                    "output_tokens": 50,
                                    "cache_tokens": 100,
                                    "reasoning_tokens": 10,
                                    "tokens_per_second": 200.0,
                                    "prompt_per_second": 1500.0,
                                },
                            }
                        ],
                        "total": 1,
                        "page": 1,
                        "limit": 25,
                        "total_pages": 1,
                    },
                )
            if req.url.path == "/api/performance":
                return httpx.Response(
                    200,
                    json={
                        "enabled": True,
                        "now": 1798181700000,
                        "devices": [
                            {"id": "pci:00:02", "kind": "gpu", "name": "Intel Graphics"},
                            {"id": "pci:02:00", "kind": "gpu", "name": "NVIDIA GeForce GPU Model"},
                            {"id": "system", "kind": "system", "name": "system"},
                            {"id": "cpu:0", "kind": "cpu", "name": "core 0"},
                            {"id": "cpu:1", "kind": "cpu", "name": "core 1"},
                        ],
                        "series": [
                            {"device": "pci:02:00", "metric": "gpu.util", "unit": "percent", "t": [1, 2], "v": [10, 25]},
                            {"device": "pci:02:00", "metric": "gpu.temp", "unit": "celsius", "t": [1, 2], "v": [40, 42]},
                            {"device": "cpu:0", "metric": "cpu.util", "unit": "percent", "t": [1, 2], "v": [10, 20]},
                            {"device": "cpu:1", "metric": "cpu.util", "unit": "percent", "t": [1, 2], "v": [30, 40]},
                            {"device": "system", "metric": "mem.used", "unit": "bytes", "t": [1, 2], "v": [1024, 2048]},
                            {"device": "system", "metric": "mem.total", "unit": "bytes", "t": [1, 2], "v": [4096, 4096]},
                        ],
                    },
                )
            if req.url.path == "/api/hardware":
                return httpx.Response(
                    200,
                    json={
                        "operating_system": {"name": "Windows 11 Pro", "version": "26H2"},
                        "cpu": {"model": "Ultra 9 285K", "physical_core_count": 24, "logical_thread_count": 24},
                        "memory": {"capacity_bytes": 96 * 1024**3},
                        "accelerators": [{"vendor": "NVIDIA", "model": "GPU Model", "driver": {"version": "000.00"}}],
                    },
                )
            return httpx.Response(404)

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        app = create_app(
            cfg_path,
            enable_background_loops=False,
            http_client=mock_client,
            process_provider=lambda: [],
            vram_provider=lambda: {},
            gpu_stats_provider=lambda: GpuStats(used_mib=3200, free_mib=29000, total_mib=32607),
        )
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9000")

        m = (await client.get("/api/gate/metrics?window=7d")).json()
        assert m["available"] is True
        assert m["summary"]["requests"] == 4
        assert m["summary"]["cache_hit_rate"] == 40.0
        assert m["summary"]["prefill_tps"] == 2000.0
        assert m["summary"]["decode_tps"] == 200.0
        assert m["summary"]["p95_ms"] == 3400.0
        assert m["models"][0]["share_pct"] == 100.0
        assert m["tasks"][0]["label_zh"] == "对话"
        assert m["activity"]["entries"][0]["task_zh"] == "对话"

        p = (await client.get("/api/gate/performance?window=15m")).json()
        assert p["available"] is True
        assert p["window"] == "15m"
        assert p["gpu"]["name"] == "NVIDIA GeForce GPU Model"  # 锁定独显而非核显
        assert len(p["gpus"]) == 2
        assert p["gpus"][0]["is_primary"] is True
        assert p["system"]["cpu_cores"] == 2
        assert p["system"]["cpu_avg_pct"] == 30.0
        assert p["system"]["cpu_max_pct"] == 40.0
        assert len(p["system"]["cpu_core_matrix"]) == 2
        assert p["hardware"]["ram_total_gib"] == 96.0

        await client.aclose()
        await mock_client.aclose()

    asyncio.run(_run())


def test_metrics_graceful_fallback_when_upstream_down(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg_path = _write_cfg(tmp_path)

        async def fail_handler(req: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("upstream down")

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(fail_handler))
        app = create_app(
            cfg_path,
            enable_background_loops=False,
            http_client=mock_client,
            process_provider=lambda: [],
            vram_provider=lambda: {},
            gpu_stats_provider=lambda: GpuStats(),
        )
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9000")
        m = (await client.get("/api/gate/metrics")).json()
        assert m["available"] is False
        assert m["summary"]["requests"] == 0
        p = (await client.get("/api/gate/performance")).json()
        assert p["available"] is False
        await client.aclose()
        await mock_client.aclose()

    asyncio.run(_run())


def test_lan_auth_enforced_when_localhost_bypass_off(tmp_path: Path) -> None:
    async def _run() -> None:
        key_file = tmp_path / "test_key.txt"
        key_file.write_text("secret-test-key\n", encoding="utf-8")
        cfg_path = _write_cfg(tmp_path, allow_localhost=False, key_file=str(key_file))
        mock_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}))
        )
        app = create_app(
            cfg_path,
            enable_background_loops=False,
            http_client=mock_client,
            process_provider=lambda: [],
            vram_provider=lambda: {},
            gpu_stats_provider=lambda: GpuStats(),
        )
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9000")

        r1 = await client.post("/v1/chat/completions", json={"model": "Qwen4-35B-A3B", "messages": []})
        assert r1.status_code == 401
        r2 = await client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer secret-test-key"},
            json={"model": "Qwen4-35B-A3B", "messages": []},
        )
        assert r2.status_code == 200
        await client.aclose()
        await mock_client.aclose()

    asyncio.run(_run())
