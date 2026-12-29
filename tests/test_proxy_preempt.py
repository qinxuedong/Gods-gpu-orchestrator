"""端到端代理测试：非流式抢占重放、SSE 心跳+断点续写、ComfyUI workflow 抢占自动重提交与动态规则 API。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import AsyncIterator

import httpx
import yaml

from gpu_gate.gpu_monitor import GpuStats
from gpu_gate.main import create_app, create_comfyui_compat_app, create_llm_compat_app


def _write_test_cfg(tmp_path: Path) -> Path:
    cfg = tmp_path / "gpu-gate.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "server": {
                    "host": "127.0.0.1",
                    "port": 9000,
                    "llama_swap_url": "http://mock-llama-swap",
                    "allow_localhost_without_key": True,
                    "db_path": str(tmp_path / "gate.sqlite"),
                    "sse_keepalive_seconds": 0.05,
                    "enable_tray": False,
                },
                "preemption": {
                    "poll_seconds": 10.0,
                    "cooldown_seconds": 0.1,
                    "unload_timeout_seconds": 1.0,
                    "steam_vdf_paths": [],
                    "extra_game_dirs": [],
                },
                "priorities": {
                    "active_preset": "coding",
                    "default_priority": 20,
                    "agents": {"antigravity": 100, "comfyui": 60, "n8n": 20},
                    "models": {},
                    "presets": {
                        "coding": {"label": "编码优先", "agents": {"antigravity": 100, "comfyui": 60}},
                        "creative": {"label": "生图优先", "agents": {"comfyui": 120, "antigravity": 70}},
                    },
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    return cfg


class _SlowPreemptStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], trigger_event: asyncio.Event | None = None, delay_s: float = 0.0):
        self._chunks = chunks
        self._trigger = trigger_event
        self._delay = delay_s

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for idx, ch in enumerate(self._chunks):
            yield ch
            if idx == 0 and self._trigger is not None:
                self._trigger.set()
            if self._delay > 0:
                await asyncio.sleep(self._delay)


def test_non_stream_preempt_and_replay(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg_path = _write_test_cfg(tmp_path)
        calls = {"chat": 0, "unload": 0}
        first_started = asyncio.Event()

        async def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/running":
                return httpx.Response(200, json={"running": []})
            if req.url.path == "/unload":
                calls["unload"] += 1
                return httpx.Response(200, text="OK")
            if req.url.path == "/v1/chat/completions":
                calls["chat"] += 1
                if calls["chat"] == 1:
                    first_started.set()
                    await asyncio.sleep(5.0)
                return httpx.Response(200, json={"choices": [{"message": {"content": "replayed-ok"}}]})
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
        gate_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9000")

        req_task = asyncio.create_task(
            gate_client.post(
                "/v1/chat/completions",
                headers={"X-Agent-Id": "antigravity"},
                json={"model": "Qwen4-35B-A3B", "messages": [{"role": "user", "content": "hi"}], "stream": False},
            )
        )
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        # 触发硬抢占暂停 -> 应立即中断第 1 次上游请求并卸载
        p_resp = await gate_client.post("/api/gate/pause")
        assert p_resp.status_code == 200
        await asyncio.sleep(0.1)
        assert not req_task.done()
        assert calls["unload"] >= 1

        # 恢复调度 -> 挂起的任务应自动重放并返回 200
        r_resp = await gate_client.post("/api/gate/resume")
        assert r_resp.status_code == 200
        final = await asyncio.wait_for(req_task, timeout=3.0)
        assert final.status_code == 200
        assert final.json()["choices"][0]["message"]["content"] == "replayed-ok"
        assert calls["chat"] == 2

        await gate_client.aclose()
        await mock_client.aclose()

    asyncio.run(_run())


def test_sse_stream_keepalive_and_continuation(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg_path = _write_test_cfg(tmp_path)
        calls = {"chat": 0}
        sent_bodies: list[dict] = []
        first_chunk_sent = asyncio.Event()

        async def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/running":
                return httpx.Response(200, json={"running": []})
            if req.url.path == "/unload":
                return httpx.Response(200, text="OK")
            if req.url.path == "/v1/chat/completions":
                calls["chat"] += 1
                sent_bodies.append(json.loads(req.content.decode("utf-8")))
                if calls["chat"] == 1:
                    chunks = [
                        b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n',
                        b'data: {"choices":[{"delta":{"content":"SHOULD_STOP"}}]}\n\n',
                    ]
                    return httpx.Response(
                        200,
                        headers={"content-type": "text/event-stream"},
                        stream=_SlowPreemptStream(chunks, trigger_event=first_chunk_sent, delay_s=0.4),
                    )
                chunks = [
                    b'data: {"choices":[{"delta":{"content":"World!"}}]}\n\n',
                    b"data: [DONE]\n\n",
                ]
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_SlowPreemptStream(chunks))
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
        gate_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9000")

        async def _consume() -> str:
            out: list[str] = []
            async with gate_client.stream(
                "POST",
                "/v1/chat/completions",
                headers={"X-Agent-Id": "antigravity"},
                json={"model": "Qwen4-35B-A3B", "messages": [{"role": "user", "content": "greet"}], "stream": True},
            ) as resp:
                async for line in resp.aiter_lines():
                    out.append(line)
            return "\n".join(out)

        stream_task = asyncio.create_task(_consume())
        await asyncio.wait_for(first_chunk_sent.wait(), timeout=2.0)

        # 吐出第一段后立刻触发硬抢占，等待心跳发出后再恢复
        await gate_client.post("/api/gate/pause")
        await asyncio.sleep(0.18)
        await gate_client.post("/api/gate/resume")

        text = await asyncio.wait_for(stream_task, timeout=3.0)
        assert "Hello " in text
        assert "World!" in text
        assert ": gpu-orchestrator" in text  # 确认心跳/抢占注释已保活送出
        # 确认第 2 次续写请求带上了已输出的 assistant 前缀
        assert calls["chat"] == 2
        assert sent_bodies[1]["messages"][-1] == {"role": "assistant", "content": "Hello "}

        await gate_client.aclose()
        await mock_client.aclose()

    asyncio.run(_run())


def test_comfyui_prompt_resubmit_after_preempt(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg_path = _write_test_cfg(tmp_path)
        submit_count = {"n": 0}
        history_done = {"ready": False}

        async def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/running":
                return httpx.Response(200, json={"running": [{"model": "comfyui_auto"}]})
            if req.url.path in ("/comfyui/interrupt", "/unload"):
                return httpx.Response(200, text="OK")
            if req.url.path == "/comfyui/prompt":
                submit_count["n"] += 1
                return httpx.Response(200, json={"prompt_id": f"pid-{submit_count['n']}"})
            if req.url.path.startswith("/comfyui/history/"):
                pid = req.url.path.split("/")[-1]
                if history_done["ready"] and pid == "pid-2":
                    return httpx.Response(200, json={pid: {"outputs": {}}})
                return httpx.Response(200, json={})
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
        gate_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9000")

        resp = await gate_client.post("/comfyui/prompt", json={"prompt": {"1": {"class_type": "KSampler"}}})
        assert resp.status_code == 200
        assert submit_count["n"] == 1

        # 渲染尚未完成时发生硬抢占 -> 应暂停并准备重提交
        await gate_client.post("/api/gate/pause")
        await asyncio.sleep(0.1)
        # 恢复并让第 2 次提交完成
        history_done["ready"] = True
        await gate_client.post("/api/gate/resume")
        for _ in range(30):
            if submit_count["n"] >= 2 and not app.state.scheduler.snapshot()["running"]:
                break
            await asyncio.sleep(0.15)
        assert submit_count["n"] == 2
        assert app.state.scheduler.snapshot()["running"] == []

        await gate_client.aclose()
        await mock_client.aclose()

    asyncio.run(_run())


def test_dynamic_priority_api_and_dashboard(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg_path = _write_test_cfg(tmp_path)
        mock_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"running": []}))
        )
        app = create_app(
            cfg_path,
            enable_background_loops=False,
            http_client=mock_client,
            process_provider=lambda: [],
            vram_provider=lambda: {},
            gpu_stats_provider=lambda: GpuStats(used_mib=3200, free_mib=29000, total_mib=32607),
        )
        gate_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9000")

        # 看板首页 HTML 正常返回
        idx = await gate_client.get("/")
        assert idx.status_code == 200
        assert "Gods GPU Orchestrator" in idx.text

        # 切换预设 -> 生图优先
        pr = await gate_client.post("/api/gate/preset/creative")
        assert pr.status_code == 200
        assert pr.json()["priorities"]["agents"]["comfyui"] == 120

        # 更新规则 & 查看 state
        ur = await gate_client.post("/api/gate/rules", json={"agents": {"custom-cli": 135}})
        assert ur.status_code == 200
        st = (await gate_client.get("/api/gate/state")).json()
        assert st["priorities"]["agents"]["custom-cli"] == 135

        await gate_client.aclose()
        await mock_client.aclose()

    asyncio.run(_run())


def test_compat_apps_forward_to_gateway_proxy(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg_path = _write_test_cfg(tmp_path)
        seen_paths: list[str] = []

        async def handler(req: httpx.Request) -> httpx.Response:
            seen_paths.append(req.url.path)
            if req.url.path == "/v1/chat/completions":
                return httpx.Response(200, json={"choices": [{"message": {"content": "compat-ok"}}]})
            if req.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": "Qwen4-35B-A3B"}]})
            if req.url.path == "/comfyui/prompt":
                return httpx.Response(200, json={"prompt_id": "compat-p1"})
            if req.url.path.startswith("/comfyui/history/"):
                return httpx.Response(200, json={"compat-p1": {"outputs": {}}})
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
        llm_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_llm_compat_app(app.state.proxy)),
            base_url="http://127.0.0.1:8088",
        )
        comfy_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_comfyui_compat_app(app.state.proxy)),
            base_url="http://127.0.0.1:8188",
        )

        r_models = await llm_client.get("/v1/models")
        assert r_models.status_code == 200
        r_chat = await llm_client.post(
            "/v1/chat/completions",
            headers={"X-Agent-Id": "cursor"},
            json={"model": "Qwen4-35B-A3B", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_chat.status_code == 200
        assert r_chat.json()["choices"][0]["message"]["content"] == "compat-ok"
        assert app.state.store.list_recent_jobs(5)[0]["agent_id"] == "cursor"

        r_comfy = await comfy_client.post("/prompt", json={"prompt": {"1": {"class_type": "KSampler"}}})
        assert r_comfy.status_code == 200
        assert r_comfy.json()["prompt_id"] == "compat-p1"
        assert "/comfyui/prompt" in seen_paths
        assert "/v1/chat/completions" in seen_paths

        await llm_client.aclose()
        await comfy_client.aclose()
        await mock_client.aclose()

    asyncio.run(_run())


def test_stream_preempt_unblocks_and_reports_specific_error(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg_path = _write_test_cfg(tmp_path)
        calls = {"n": 0}
        gate_open = asyncio.Event()

        class _HangingThenFailStream(httpx.AsyncByteStream):
            def __init__(self, idx: int):
                self._idx = idx

            async def __aiter__(self):
                if self._idx == 1:
                    # 模拟上游吐出半句后长时间静默阻塞，抢占应立即唤醒退出而非等下一行
                    yield b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n'
                    await gate_open.wait()
                else:
                    raise httpx.RemoteProtocolError("peer closed prematurely")

            async def aclose(self) -> None:
                pass

        async def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/running":
                return httpx.Response(200, json={"running": []})
            if req.url.path in ("/unload", "/comfyui/interrupt"):
                return httpx.Response(200, text="OK")
            if req.url.path == "/v1/chat/completions":
                calls["n"] += 1
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_HangingThenFailStream(calls["n"]),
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
        gate_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:9000")

        async def _consume() -> str:
            out = ""
            async with gate_client.stream(
                "POST",
                "/v1/chat/completions",
                json={"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
            ) as resp:
                async for chunk in resp.aiter_text():
                    out += chunk
            return out

        task = asyncio.create_task(_consume())
        for _ in range(40):
            if app.state.scheduler.snapshot()["running"]:
                break
            await asyncio.sleep(0.02)
        assert len(app.state.scheduler.snapshot()["running"]) == 1

        # 立即触发抢占：即使上游仍阻塞在 gate_open.wait()，running 必须在 0.5s 内清空
        await gate_client.post("/api/gate/pause")
        for _ in range(25):
            if not app.state.scheduler.snapshot()["running"]:
                break
            await asyncio.sleep(0.02)
        assert app.state.scheduler.snapshot()["running"] == []

        # 恢复后第 2 次遇到 RemoteProtocolError，应记录具体异常类名而非笼统提示
        await gate_client.post("/api/gate/resume")
        text = await asyncio.wait_for(task, timeout=3.0)
        assert "RemoteProtocolError" in text
        top = app.state.store.list_recent_jobs(5)[0]
        assert top["status"] == "failed"
        assert "RemoteProtocolError: peer closed prematurely" in top["error"]

        gate_open.set()
        await gate_client.aclose()
        await mock_client.aclose()

    asyncio.run(_run())
