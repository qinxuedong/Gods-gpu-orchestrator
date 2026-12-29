"""FastAPI 入口：聚合优先队列网关、P0 硬抢占仲裁循环、动态优先级管理 API 与 Web 看板。"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import Body, FastAPI, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response

from .backends import BackendController
from .config import DEFAULT_CONFIG_PATH, GateConfig
from .proxy import GatewayProxy
from .scheduler import PriorityScheduler
from .store import JobStore
from .telemetry import TelemetryAggregator
from .tray import TrayController
from .watcher import PreemptionArbiter, PreemptTrigger

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_comfyui_compat_app(proxy: GatewayProxy) -> FastAPI:
    """创建 ComfyUI 默认端口兼容转发子应用（默认 127.0.0.1:8188 -> 受管 /comfyui/）。"""
    compat = FastAPI(title="Gods GPU Orchestrator (ComfyUI compat)", version="0.2.0")

    @compat.websocket("/ws")
    async def compat_ws(ws: WebSocket) -> None:
        await proxy.proxy_comfyui_ws(ws)

    @compat.post("/prompt")
    async def compat_prompt(request: Request) -> Response:
        return await proxy.handle_comfyui_prompt(request, "/comfyui/prompt")

    @compat.post("/api/prompt")
    async def compat_api_prompt(request: Request) -> Response:
        return await proxy.handle_comfyui_prompt(request, "/comfyui/api/prompt")

    @compat.api_route("/", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    @compat.api_route("/{subpath:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def compat_passthrough(request: Request, subpath: str = "") -> Response:
        target = "/comfyui" + (f"/{subpath}" if subpath else "/")
        return await proxy.passthrough(request, target)

    return compat


def create_llm_compat_app(proxy: GatewayProxy, dashboard_port: int = 9000) -> FastAPI:
    """创建 OpenAI/Anthropic 兼容端口转发子应用（如 0.0.0.0:8088 -> 同一优先队列网关）。"""
    from fastapi.responses import RedirectResponse

    compat = FastAPI(title="Gods GPU Orchestrator (LLM compat)", version="0.2.0")

    @compat.get("/", include_in_schema=False)
    async def compat_root() -> Response:
        return RedirectResponse(url=f"http://127.0.0.1:{dashboard_port}/")

    @compat.get("/health")
    async def compat_health() -> dict[str, Any]:
        return {"status": "ok", "service": "gpu-gate-llm-compat"}

    @compat.get("/running")
    async def compat_running(request: Request) -> Response:
        return await proxy.passthrough(request, "/running")

    @compat.get("/v1/models")
    async def compat_models(request: Request) -> Response:
        return await proxy.passthrough(request, "/v1/models")

    @compat.get("/models")
    async def compat_models_bare(request: Request) -> Response:
        return await proxy.passthrough(request, "/v1/models")

    @compat.post("/v1/chat/completions")
    async def compat_chat(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/chat/completions", "llm_chat")

    @compat.post("/v1/completions")
    async def compat_completions(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/completions", "llm_completions")

    @compat.post("/v1/messages")
    async def compat_messages(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/messages", "llm_messages")

    @compat.post("/v1/responses")
    async def compat_responses(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/responses", "llm_responses")

    @compat.post("/v1/embeddings")
    async def compat_embeddings(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/embeddings", "llm_embeddings")

    @compat.post("/v1/audio/speech")
    async def compat_audio_speech(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/audio/speech", "audio_speech")

    return compat


def _can_bind(host: str, port: int) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def create_app(
    config_path: Path | str = DEFAULT_CONFIG_PATH,
    *,
    enable_background_loops: bool = True,
    http_client: httpx.AsyncClient | None = None,
    process_provider: Any = None,
    vram_provider: Any = None,
    gpu_stats_provider: Any = None,
) -> FastAPI:
    config = GateConfig(config_path)
    store = JobStore(config.get_db_path())
    scheduler = PriorityScheduler(config, store)
    backends = BackendController(config, http_client=http_client)
    proxy = GatewayProxy(config, scheduler, http_client=http_client)
    telemetry = TelemetryAggregator(config, http_client=http_client)

    loop_holder: dict[str, asyncio.AbstractEventLoop | None] = {"loop": None}
    bg_tasks: list[asyncio.Task[Any]] = []
    tray_holder: dict[str, TrayController | None] = {"tray": None}
    compat_servers: list[uvicorn.Server] = []

    async def _handle_preempt(reason: str, triggers: list[PreemptTrigger], *, soft: bool = False) -> None:
        await scheduler.enter_preempt(reason, soft=soft)
        result = await backends.unload_all(force_fallback=True)
        cat = "comfyui" if soft else "unload"
        prefix = "协作卸载完成" if soft else "硬抢占卸载完成"
        store.add_event(
            cat,
            f"{prefix} ({result['elapsed_s']}s): {result['vram_before_mib']} -> {result['vram_after_mib']} MiB",
            level="info",
            detail=result,
        )

    async def _handle_recover() -> None:
        await scheduler.exit_preempt()

    def _on_preempt_sync(reason: str, triggers: list[PreemptTrigger]) -> None:
        loop = loop_holder["loop"]
        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(_handle_preempt(reason, triggers), loop)

    def _on_recover_sync() -> None:
        loop = loop_holder["loop"]
        if loop and loop.is_running():
            asyncio.run_coroutine_threadsafe(_handle_recover(), loop)

    arb_kwargs: dict[str, Any] = {
        "on_preempt": _on_preempt_sync,
        "on_recover": _on_recover_sync,
    }
    if process_provider is not None:
        arb_kwargs["process_provider"] = process_provider
    if vram_provider is not None:
        arb_kwargs["vram_provider"] = vram_provider
    if gpu_stats_provider is not None:
        arb_kwargs["gpu_stats_provider"] = gpu_stats_provider

    arbiter = PreemptionArbiter(config, **arb_kwargs)
    last_ext_free_ts: dict[int, float] = {}
    deferred_ext_comfyui: dict[int, list[dict[str, Any]]] = {}

    async def _reconcile_external_comfyui(status: Any) -> None:
        """外部 ComfyUI 协同：LLM 优先时暂存清队让路并自动重提；否则渲染中保护出图、空队列自动 /free。"""
        if not config.preemption.get("manage_external_comfyui", False):
            return
        if status.manual_paused or status.triggers:
            return
        ext_list = status.external_comfyui or []
        if not ext_list:
            _, exited = arbiter.set_external_hold("")
            if exited:
                await _handle_recover()
            arbiter.set_deferred_comfyui([])
            return

        vram_thresh = float(config.preemption.get("unknown_vram_threshold_mib", 4000))
        yield_to_llm = bool(config.preemption.get("external_comfyui_yield_to_llm", True))
        comfy_pri = config.resolve_agent_priority("comfyui")
        best_llm_pri = scheduler.top_llm_demand_priority()
        llm_wins = yield_to_llm and best_llm_pri is not None and best_llm_pri > comfy_pri
        hold_reason = ""
        now_m = time.monotonic()

        for ext in ext_list:
            port = int(ext["port"])
            vram_mib = float(ext.get("vram_mib") or 0.0)
            ok, run_items, pend_items = await backends.fetch_external_comfyui_queue_items(port)
            is_busy = bool(run_items or pend_items) if ok else (vram_mib > vram_thresh)

            if is_busy and llm_wins and ok:
                # 先暂存 running + pending 工作流（按 prompt_id 去重），再清队/中断/释放，确保不丢任务
                bucket = deferred_ext_comfyui.setdefault(port, [])
                existing_ids = {str(x.get("prompt_id") or "") for x in bucket}
                added = 0
                for item in (*run_items, *sorted(pend_items, key=lambda x: x.get("number") or 0)):
                    pid = str(item.get("prompt_id") or "")
                    if pid and pid not in existing_ids:
                        bucket.append(item)
                        existing_ids.add(pid)
                        added += 1
                if (now_m - last_ext_free_ts.get(port, -999.0)) >= 5.0:
                    last_ext_free_ts[port] = now_m
                    cleared = await backends.interrupt_and_clear_external_comfyui(port, clear_pending=True)
                    if cleared:
                        store.add_event(
                            "comfyui",
                            f"LLM 优先 ({best_llm_pri} > {comfy_pri})，外部 ComfyUI (:{port}) 已暂存 {len(bucket)} 个任务并让路释放显存",
                            level="info",
                        )
                continue

            if is_busy:
                hold_reason = f"ComfyUI :{port} 渲染中"
                break

            # 空队列但 LLM 正在需求显存 -> 无损释放缓存显存
            if vram_mib > 1000.0 and best_llm_pri is not None:
                if (now_m - last_ext_free_ts.get(port, -999.0)) >= 5.0:
                    last_ext_free_ts[port] = now_m
                    if await backends.free_external_comfyui(port):
                        store.add_event(
                            "comfyui",
                            f"外部 ComfyUI (:{port}) 空队列缓存 {vram_mib:.0f} MiB，已无损调用 /free 释放给 LLM",
                            level="info",
                        )
                if not llm_wins and vram_mib > vram_thresh:
                    hold_reason = f"ComfyUI :{port} 释放显存中"
                    break

            # LLM 已空闲或 ComfyUI 权重已恢复 >= LLM -> 自动按序重提暂存的外部 ComfyUI 任务
            bucket = deferred_ext_comfyui.get(port) or []
            if bucket and (best_llm_pri is None or comfy_pri >= best_llm_pri):
                running_models = await backends.get_running_models()
                if running_models:
                    res = await backends.unload_all(force_fallback=False)
                    store.add_event(
                        "comfyui",
                        f"恢复外部 ComfyUI (:{port}) 前已卸载 LLM ({res['elapsed_s']}s)",
                        level="info",
                    )
                restored = 0
                remaining: list[dict[str, Any]] = []
                for item in bucket:
                    if await backends.submit_external_comfyui_prompt(port, item):
                        restored += 1
                    else:
                        remaining.append(item)
                deferred_ext_comfyui[port] = remaining
                if restored:
                    store.add_event(
                        "comfyui",
                        f"已按顺序自动恢复外部 ComfyUI (:{port}) 挂起的 {restored} 个生图任务",
                        level="info",
                    )
                    hold_reason = f"ComfyUI :{port} 渲染中"
                    break

        deferred_summary = [
            {"port": port, "count": len(items)}
            for port, items in sorted(deferred_ext_comfyui.items())
            if items
        ]
        arbiter.set_deferred_comfyui(deferred_summary)

        if hold_reason:
            entered, _ = arbiter.set_external_hold(hold_reason)
            if entered:
                await _handle_preempt(hold_reason, [], soft=True)
        else:
            _, exited = arbiter.set_external_hold("")
            if exited:
                await _handle_recover()

    async def _poll_loop() -> None:
        while True:
            try:
                status = await asyncio.to_thread(arbiter.tick)
                await _reconcile_external_comfyui(status)
                tray = tray_holder["tray"]
                if tray is not None:
                    snap = scheduler.snapshot()
                    label = (
                        f"Gods GPU — {status.primary_reason}"
                        if status.preempted
                        else f"Gods GPU — {status.gpu.used_mib}/{status.gpu.total_mib} MiB | 队:{len(snap['waiting'])}"
                    )
                    tray.update_state(
                        preempted=status.preempted,
                        manual_paused=status.manual_paused,
                        busy=bool(snap["running"]),
                        title=label,
                    )
            except Exception as exc:
                store.add_event("error", f"仲裁轮询异常: {exc}", level="error")
            await asyncio.sleep(max(0.5, float(config.preemption.get("poll_seconds", 2.0))))

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        loop = asyncio.get_running_loop()
        loop_holder["loop"] = loop
        if enable_background_loops:
            recovered = proxy.recover_persisted_comfyui_jobs()
            if recovered:
                store.add_event("recover", f"启动恢复 {recovered} 个未完成 ComfyUI 任务")
            bg_tasks.append(asyncio.create_task(_poll_loop()))

            if config.server.get("enable_tray", False) and sys.platform == "win32":
                port = int(config.server.get("port", 9000))
                tray = TrayController(
                    dashboard_url=f"http://127.0.0.1:{port}/",
                    on_pause=lambda: arbiter.set_manual_paused(True),
                    on_resume=lambda: arbiter.set_manual_paused(False),
                    on_unload=lambda: asyncio.run_coroutine_threadsafe(backends.unload_all(), loop),
                    on_quit=lambda: os.kill(os.getpid(), signal.SIGTERM),
                )
                if tray.start():
                    tray_holder["tray"] = tray

            compat_port = int(config.server.get("comfyui_compat_port") or 0)
            compat_host = str(config.server.get("comfyui_compat_host", "127.0.0.1"))
            dash_port = int(config.server.get("port", 9000))
            llm_compat_port = int(config.server.get("llm_compat_port") or 0)
            llm_compat_host = str(config.server.get("llm_compat_host", "0.0.0.0"))
            compat_specs = [
                ("ComfyUI", compat_host, compat_port, "/comfyui/", lambda: create_comfyui_compat_app(proxy)),
                ("LLM", llm_compat_host, llm_compat_port, "/v1/*", lambda: create_llm_compat_app(proxy, dashboard_port=dash_port)),
            ]
            for label, host_i, port_i, target_desc, app_factory in compat_specs:
                if port_i <= 0:
                    continue
                if _can_bind(host_i, port_i):
                    c_cfg = uvicorn.Config(app_factory(), host=host_i, port=port_i, log_level="warning")
                    c_srv = uvicorn.Server(c_cfg)
                    c_srv.install_signal_handlers = lambda: None  # type: ignore[method-assign]
                    compat_servers.append(c_srv)
                    bg_tasks.append(asyncio.create_task(c_srv.serve()))
                    store.add_event("compat", f"已启用 {label} 兼容入口 {host_i}:{port_i} -> {target_desc}")
                else:
                    store.add_event(
                        "compat",
                        f"{label} 兼容端口 {host_i}:{port_i} 已被占用，跳过启动（主网关不受影响）",
                        level="warn",
                    )
        yield
        for c_srv in compat_servers:
            c_srv.should_exit = True
        for t in bg_tasks:
            t.cancel()
        for t in bg_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        if tray_holder["tray"] is not None:
            tray_holder["tray"].stop()
        arbiter.close()
        store.close()

    app = FastAPI(title="Gods GPU Orchestrator (gpu-gate)", version="0.2.0", lifespan=lifespan)
    # 挂在 app.state 上，方便测试与调试直接检查状态
    app.state.config = config
    app.state.store = store
    app.state.scheduler = scheduler
    app.state.backends = backends
    app.state.arbiter = arbiter
    app.state.reconcile_external_comfyui = _reconcile_external_comfyui
    app.state.deferred_ext_comfyui = deferred_ext_comfyui
    app.state.proxy = proxy
    app.state.telemetry = telemetry

    # =========================================================================
    # Web 看板入口 & 基础健康检查
    # =========================================================================
    @app.get("/", include_in_schema=False)
    async def index() -> Response:
        page = STATIC_DIR / "index.html"
        if page.exists():
            return FileResponse(page)
        return JSONResponse({"service": "gpu-gate", "status": "ok"})

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "service": "gpu-gate", "preempted": scheduler.is_preempted}

    # =========================================================================
    # 管理与动态优先级 API（供 Web 看板 / 外部脚本调用）
    # =========================================================================
    @app.get("/api/gate/state")
    async def gate_state() -> dict[str, Any]:
        from .proxy import _UA_AGENT_KEYWORDS

        running_models = await backends.get_running_models()
        arb_dict = arbiter.get_status().to_dict()
        recent_jobs = store.list_recent_jobs(30)
        discovered: set[str] = {aid for _, aid in _UA_AGENT_KEYWORDS}
        if arb_dict.get("external_comfyui"):
            discovered.add("comfyui")
        for j in recent_jobs:
            aid = str(j.get("agent_id") or "").strip().lower()
            if aid and aid != "default":
                discovered.add(aid)
        return {
            "arbiter": arb_dict,
            "queue": scheduler.snapshot(),
            "running_models": running_models,
            "priorities": config.priorities,
            "discovered_agents": sorted(discovered),
            "recent_jobs": recent_jobs,
            "events": store.list_events(30),
        }

    @app.get("/api/gate/metrics")
    async def gate_metrics(
        window: str = "7d",
        model: str = "",
        timezone: str = "Asia/Shanghai",
        page: int = 1,
        limit: int = 25,
    ) -> dict[str, Any]:
        return await telemetry.fetch_metrics(
            window=window,
            model=model,
            timezone=timezone,
            page=page,
            limit=limit,
        )

    @app.get("/api/gate/performance")
    async def gate_performance(window: str = "15m") -> dict[str, Any]:
        return await telemetry.fetch_performance(window=window)

    @app.post("/api/gate/pause")
    async def gate_pause() -> dict[str, Any]:
        arbiter.set_manual_paused(True, emit_callback=False)
        await _handle_preempt("manual_pause", [PreemptTrigger(kind="manual_pause", label="人工暂停")])
        return {"ok": True, "arbiter": arbiter.get_status().to_dict()}

    @app.post("/api/gate/resume")
    async def gate_resume() -> dict[str, Any]:
        arbiter.set_manual_paused(False, emit_callback=False)
        st = arbiter.get_status()
        if not st.triggers and not st.external_hold_reason:
            await _handle_recover()
        return {"ok": True, "arbiter": arbiter.get_status().to_dict()}

    @app.post("/api/gate/unload")
    async def gate_unload() -> dict[str, Any]:
        res = await backends.unload_all(force_fallback=True)
        store.add_event("manual", f"人工触发全量卸载 ({res['elapsed_s']}s)", detail=res)
        return {"ok": True, "result": res}

    @app.post("/api/gate/preempt-test")
    async def gate_preempt_once(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """受控测试端点：触发一次模拟硬抢占释放与可选恢复。"""
        reason = str(payload.get("reason") or "manual_preempt")
        await _handle_preempt(reason, [PreemptTrigger(kind="manual_pause", label=reason)])
        return {"ok": True, "reason": reason}

    @app.post("/api/gate/rules")
    async def gate_update_rules(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        updated = config.update_priorities(
            agents=payload.get("agents"),
            models=payload.get("models"),
            default_priority=payload.get("default_priority"),
            replace_agents=bool(payload.get("replace_agents", False)),
            persist=True,
        )
        await scheduler.reapply_rules()
        store.add_event("manual", "已动态更新优先级规则并即时生效", detail={"agents_count": len(updated.get("agents") or {})})
        return {"ok": True, "priorities": updated}

    @app.delete("/api/gate/rules/agent/{agent_id}")
    async def gate_delete_agent(agent_id: str) -> dict[str, Any]:
        updated = config.delete_agent_rule(agent_id, persist=True)
        await scheduler.reapply_rules()
        store.add_event("manual", f"已删除客户端规则: {agent_id}")
        return {"ok": True, "priorities": updated}

    @app.post("/api/gate/preset/{preset_name}")
    async def gate_apply_preset(preset_name: str) -> Response:
        try:
            updated = config.apply_preset(preset_name, persist=True)
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        await scheduler.reapply_rules()
        await _reconcile_external_comfyui(arbiter.get_status())
        store.add_event("manual", f"已切换场景预设: {preset_name}")
        return JSONResponse({"ok": True, "priorities": updated})

    @app.post("/api/gate/preset/{preset_name}/order")
    async def gate_preset_order(preset_name: str, payload: dict[str, Any] = Body(...)) -> Response:
        order = payload.get("order") or []
        activate = bool(payload.get("activate", False))
        if not isinstance(order, list):
            return JSONResponse(status_code=400, content={"error": "order 必须是字符串数组"})
        try:
            updated = config.set_preset_order(preset_name, order, activate=activate, persist=True)
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        if activate or updated.get("active_preset") == preset_name:
            await scheduler.reapply_rules()
        first_name = next(iter((updated.get("presets") or {}).get(preset_name, {}).get("agents") or {}), "-")
        store.add_event("manual", f"已更新预设列排序: {preset_name}（首位 {first_name}）")
        return JSONResponse({"ok": True, "priorities": updated})

    @app.post("/api/gate/presets/layout")
    async def gate_presets_layout(payload: dict[str, Any] = Body(...)) -> Response:
        groups = payload.get("groups") or {}
        active_preset = payload.get("active_preset")
        if not isinstance(groups, dict):
            return JSONResponse(status_code=400, content={"error": "groups 必须是对象"})
        try:
            updated = config.set_preset_groups(groups, active_preset=active_preset, persist=True)
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        await scheduler.reapply_rules()
        await _reconcile_external_comfyui(arbiter.get_status())
        store.add_event("manual", f"已更新三列分组与排序（生效列 {updated.get('active_preset')}）")
        return JSONResponse({"ok": True, "priorities": updated})

    @app.post("/api/gate/preset/{preset_name}/rename")
    async def gate_preset_rename(preset_name: str, payload: dict[str, Any] = Body(...)) -> Response:
        label = str(payload.get("label") or "")
        try:
            updated = config.rename_preset(preset_name, label, persist=True)
        except KeyError as exc:
            return JSONResponse(status_code=404, content={"error": str(exc)})
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": str(exc)})
        store.add_event("manual", f"已重命名预设列 {preset_name} -> {updated['presets'][preset_name]['label']}")
        return JSONResponse({"ok": True, "priorities": updated})

    @app.post("/api/gate/jobs/{job_id}/boost")
    async def job_boost(job_id: str) -> Response:
        ok = await scheduler.boost_to_top(job_id)
        return JSONResponse({"ok": ok}, status_code=200 if ok else 404)

    @app.post("/api/gate/jobs/{job_id}/priority")
    async def job_adjust(job_id: str, payload: dict[str, Any] = Body(...)) -> Response:
        ok = await scheduler.adjust_priority(job_id, int(payload.get("delta", 0)))
        return JSONResponse({"ok": ok}, status_code=200 if ok else 404)

    @app.post("/api/gate/jobs/{job_id}/pause")
    async def job_pause(job_id: str) -> Response:
        ok = await scheduler.pause_job(job_id)
        return JSONResponse({"ok": ok}, status_code=200 if ok else 404)

    @app.post("/api/gate/jobs/{job_id}/resume")
    async def job_resume(job_id: str) -> Response:
        ok = await scheduler.resume_job(job_id)
        return JSONResponse({"ok": ok}, status_code=200 if ok else 404)

    @app.post("/api/gate/jobs/{job_id}/cancel")
    async def job_cancel(job_id: str) -> Response:
        ok = await scheduler.cancel_job(job_id)
        return JSONResponse({"ok": ok}, status_code=200 if ok else 404)

    # =========================================================================
    # OpenAI / Anthropic / Audio 统一推理网关路由（排队 + 抢占重放 + SSE 续写）
    # =========================================================================
    @app.get("/v1/models")
    async def v1_models(request: Request) -> Response:
        return await proxy.passthrough(request, "/v1/models")

    @app.get("/running")
    async def upstream_running(request: Request) -> Response:
        return await proxy.passthrough(request, "/running")

    @app.post("/v1/chat/completions")
    async def v1_chat(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/chat/completions", "llm_chat")

    @app.post("/v1/completions")
    async def v1_completions(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/completions", "llm_completions")

    @app.post("/v1/messages")
    async def v1_messages(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/messages", "llm_messages")

    @app.post("/v1/responses")
    async def v1_responses(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/responses", "llm_responses")

    @app.post("/v1/embeddings")
    async def v1_embeddings(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/embeddings", "llm_embeddings")

    @app.post("/v1/audio/speech")
    async def v1_audio_speech(request: Request) -> Response:
        return await proxy.handle_queued_request(request, "/v1/audio/speech", "audio_speech")

    # =========================================================================
    # ComfyUI 路由（POST /prompt 入队落盘跟踪；静态/轮询/WS 直通保留 409 防假忙）
    # =========================================================================
    @app.websocket("/comfyui/ws")
    async def comfy_ws(ws: WebSocket) -> None:
        await proxy.proxy_comfyui_ws(ws)

    @app.post("/comfyui/prompt")
    async def comfy_prompt(request: Request) -> Response:
        return await proxy.handle_comfyui_prompt(request, "/comfyui/prompt")

    @app.post("/comfyui/api/prompt")
    async def comfy_api_prompt(request: Request) -> Response:
        return await proxy.handle_comfyui_prompt(request, "/comfyui/api/prompt")

    @app.api_route("/comfyui", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    @app.api_route("/comfyui/{subpath:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def comfy_passthrough(request: Request, subpath: str = "") -> Response:
        target = "/comfyui" + (f"/{subpath}" if subpath else "/")
        return await proxy.passthrough(request, target)

    # =========================================================================
    # 其余受管引擎透传（ace_music / gpt_sovits / voicebox）
    # =========================================================================
    @app.api_route("/upstream/{engine}/{subpath:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def upstream_passthrough(request: Request, engine: str, subpath: str = "") -> Response:
        target = f"/upstream/{engine}/{subpath}"
        return await proxy.passthrough(request, target)

    return app


def cli() -> None:
    parser = argparse.ArgumentParser(description="Gods GPU Orchestrator — gpu-gate")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="配置文件路径")
    parser.add_argument("--host", default=None, help="覆盖监听地址")
    parser.add_argument("--port", type=int, default=None, help="覆盖监听端口")
    parser.add_argument("--no-tray", action="store_true", help="禁用系统托盘")
    args = parser.parse_args()

    cfg = GateConfig(args.config)
    if args.no_tray:
        cfg.data.setdefault("server", {})["enable_tray"] = False
    host = args.host or cfg.server.get("host", "0.0.0.0")
    port = args.port or int(cfg.server.get("port", 9000))
    app = create_app(args.config)
    if args.no_tray:
        app.state.config.data.setdefault("server", {})["enable_tray"] = False
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    cli()
