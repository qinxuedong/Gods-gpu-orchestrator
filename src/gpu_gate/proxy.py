"""统一网关代理：身份识别、鉴权、非流式重放、SSE 心跳+断点续写、ComfyUI workflow 跟踪与重提交。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import Any, AsyncIterator

import httpx
from fastapi import Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .config import GateConfig
from .scheduler import PriorityScheduler, QueueJob

try:
    import websockets
except ImportError:
    websockets = None  # type: ignore[assignment]

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
}

_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}

_UA_AGENT_KEYWORDS = [
    ("antigravity", "antigravity"),
    ("cursor", "cursor"),
    ("trae", "trae"),
    ("vscode", "vscode"),
    ("visual studio code", "vscode"),
    ("qoder", "qoder"),
    ("opencode", "opencode"),
    ("t3code", "t3code"),
    ("orca", "orca"),
    ("gods-workbench", "gods-workbench"),
    ("gembridge", "gembridge"),
    ("n8n", "n8n"),
    ("workbuddy", "workbuddy"),
    ("rakazo", "rakazo"),
]


def _extract_bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def is_authorized(request: Request, config: GateConfig) -> bool:
    """校验访问权限：本机回环按配置放行，局域网校验 api_key_file 或 api_key_agents。"""
    client_host = (request.client.host if request.client else "").strip()
    if config.server.get("allow_localhost_without_key", True) and client_host in _LOCAL_HOSTS:
        return True
    provided = _extract_bearer(request)
    if not provided:
        return False
    master_key = config.read_api_key()
    key_map = config.priorities.get("api_key_agents") or {}
    if master_key and provided == master_key:
        return True
    if provided in key_map:
        return True
    # 若未配置任何密钥文件且映射为空，回退放行（避免无意锁死本机测试）
    return not master_key and not key_map


def identify_agent(request: Request, config: GateConfig) -> str:
    """识别调用方身份：Header > API Key 映射 > User-Agent 关键词 > lan/default。"""
    for hdr in ("x-agent-id", "x-source-app", "x-client-id"):
        val = request.headers.get(hdr, "").strip()
        if val:
            return val.lower()
    token = _extract_bearer(request)
    key_map = config.priorities.get("api_key_agents") or {}
    if token and token in key_map:
        return str(key_map[token]).lower()
    ua = request.headers.get("user-agent", "").lower()
    for kw, aid in _UA_AGENT_KEYWORDS:
        if kw in ua:
            return aid
    client_host = (request.client.host if request.client else "").strip()
    if client_host and client_host not in _LOCAL_HOSTS:
        return "lan"
    return "default"


def _filtered_headers(headers: Any) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in _HOP_BY_HOP}


def extract_sse_delta_text(line: str, kind: str) -> str:
    """从单行 SSE `data: ...` 中提取增量文本，用于断点续写拼装。"""
    if not line.startswith("data:"):
        return ""
    data_str = line[5:].strip()
    if not data_str or data_str == "[DONE]":
        return ""
    try:
        obj = json.loads(data_str)
    except Exception:
        return ""
    if kind == "llm_messages":
        if obj.get("type") == "content_block_delta":
            delta = obj.get("delta") or {}
            if delta.get("type") == "text_delta":
                return str(delta.get("text") or "")
        return ""
    if kind == "llm_responses":
        if obj.get("type") == "response.output_text.delta":
            return str(obj.get("delta") or "")
        return ""
    choices = obj.get("choices") or []
    if not choices:
        return ""
    c0 = choices[0] or {}
    delta = c0.get("delta") or {}
    if isinstance(delta.get("content"), str):
        return delta["content"]
    if isinstance(c0.get("text"), str):
        return c0["text"]
    return ""


def build_continuation_payload(payload: dict[str, Any], partial_text: str, kind: str) -> dict[str, Any]:
    """根据已流式输出的前缀文本构造断点续写请求体。"""
    new_payload = json.loads(json.dumps(payload, ensure_ascii=False))
    if not partial_text:
        return new_payload
    if kind == "llm_chat":
        msgs = list(new_payload.get("messages") or [])
        if msgs and msgs[-1].get("role") == "assistant":
            msgs[-1]["content"] = str(msgs[-1].get("content") or "") + partial_text
        else:
            msgs.append({"role": "assistant", "content": partial_text})
        new_payload["messages"] = msgs
        return new_payload
    if kind == "llm_messages":
        msgs = list(new_payload.get("messages") or [])
        if msgs and msgs[-1].get("role") == "assistant":
            content = msgs[-1].get("content")
            if isinstance(content, str):
                msgs[-1]["content"] = content + partial_text
            else:
                msgs.append({"role": "assistant", "content": partial_text})
        else:
            msgs.append({"role": "assistant", "content": partial_text})
        new_payload["messages"] = msgs
        return new_payload
    if kind == "llm_completions":
        new_payload["prompt"] = str(new_payload.get("prompt") or "") + partial_text
        return new_payload
    return new_payload


def _sse_comment(msg: str) -> bytes:
    clean = msg.replace("\n", " ").replace("\r", " ")
    return f": gpu-orchestrator {clean}\n\n".encode("utf-8")


async def _wait_for_slot_with_keepalive(
    scheduler: PriorityScheduler,
    job: QueueJob,
    keepalive_s: float,
) -> AsyncIterator[bytes]:
    """在 SSE 响应内挂起等待队列放行，期间每 keepalive_s 发送一次注释心跳防客户端超时。"""
    acquire_task = asyncio.create_task(scheduler.acquire(job))
    try:
        while not acquire_task.done():
            done, _ = await asyncio.wait({acquire_task}, timeout=max(0.05, keepalive_s))
            if not done:
                reason = scheduler.preempt_reason or job.preempt_reason or "queued"
                yield _sse_comment(f"waiting ({reason}, job={job.id})")
        ok = acquire_task.result()
        if not ok:
            raise asyncio.CancelledError("job cancelled while waiting")
    finally:
        if not acquire_task.done():
            acquire_task.cancel()


class GatewayProxy:
    """负责把外部 HTTP/SSE/WebSocket 请求接入优先队列并转发至 llama-swap。"""

    def __init__(
        self,
        config: GateConfig,
        scheduler: PriorityScheduler,
        http_client: httpx.AsyncClient | None = None,
    ):
        self.config = config
        self.scheduler = scheduler
        self._http = http_client
        self._comfy_tasks: dict[str, asyncio.Task[Any]] = {}

    @property
    def upstream_base(self) -> str:
        return self.config.server.get("llama_swap_url", "http://127.0.0.1:9001").rstrip("/")

    def _get_client(self) -> tuple[httpx.AsyncClient, bool]:
        if self._http is not None:
            return self._http, False
        timeout = float(self.config.server.get("upstream_timeout_seconds", 1800.0))
        return httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0)), True

    async def passthrough(self, request: Request, target_path: str) -> Response:
        """免排队直通转发（/health、/v1/models、ComfyUI 静态资源与轮询接口等）。"""
        url = f"{self.upstream_base}{target_path}"
        if request.url.query:
            url = f"{url}?{request.url.query}"
        body = await request.body()
        headers = _filtered_headers(request.headers)
        client, own = self._get_client()
        try:
            resp = await client.request(
                request.method,
                url,
                headers=headers,
                content=body if body else None,
                timeout=60.0,
            )
            resp_headers = _filtered_headers(resp.headers)
            return Response(content=resp.content, status_code=resp.status_code, headers=resp_headers)
        except httpx.HTTPError as exc:
            return JSONResponse(status_code=502, content={"error": f"llama-swap 不可达: {exc}"})
        finally:
            if own:
                await client.aclose()

    async def proxy_comfyui_ws(self, ws: WebSocket) -> None:
        """透传 /comfyui/ws WebSocket（不触发模型加载，保留 409/断连语义）。"""
        await ws.accept()
        if websockets is None:
            await ws.close(code=1011, reason="websockets library unavailable")
            return
        ws_base = self.upstream_base.replace("http://", "ws://").replace("https://", "wss://")
        qs = ws.url.query
        target = f"{ws_base}/comfyui/ws" + (f"?{qs}" if qs else "")
        try:
            async with websockets.connect(target) as upstream:
                async def _c2u() -> None:
                    while True:
                        msg = await ws.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        if msg.get("text") is not None:
                            await upstream.send(msg["text"])
                        elif msg.get("bytes") is not None:
                            await upstream.send(msg["bytes"])

                async def _u2c() -> None:
                    async for data in upstream:
                        if isinstance(data, str):
                            await ws.send_text(data)
                        else:
                            await ws.send_bytes(data)

                t1 = asyncio.create_task(_c2u())
                t2 = asyncio.create_task(_u2c())
                done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
                for p in pending:
                    p.cancel()
        except WebSocketDisconnect:
            pass
        except Exception:
            try:
                await ws.close(code=1013, reason="comfyui unavailable")
            except Exception:
                pass

    async def handle_queued_request(self, request: Request, target_path: str, kind: str) -> Response:
        """将 LLM / Embedding / Audio 请求接入优先队列，支持硬抢占重入队与 SSE 断点续写。"""
        if not is_authorized(request, self.config):
            return JSONResponse(status_code=401, content={"error": "unauthorized"})

        raw_body = await request.body()
        payload: dict[str, Any] = {}
        try:
            payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception:
            payload = {}

        model = str(payload.get("model") or "")
        is_stream = bool(payload.get("stream", False)) and kind in (
            "llm_chat",
            "llm_completions",
            "llm_messages",
            "llm_responses",
        )
        agent_id = identify_agent(request, self.config)
        job = self.scheduler.create_job(
            kind=kind,
            agent_id=agent_id,
            model=model,
            request_method=request.method,
            request_path=target_path,
            payload_json="",
            is_stream=is_stream,
        )
        headers = _filtered_headers(request.headers)
        headers["X-Gate-Job-Id"] = job.id
        headers["X-Gate-Agent-Id"] = agent_id

        if is_stream:
            return StreamingResponse(
                self._stream_with_preempt_recovery(job, target_path, headers, payload, kind),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    "X-Gate-Job-Id": job.id,
                },
            )
        return await self._non_stream_with_preempt_recovery(job, target_path, headers, raw_body)

    async def _non_stream_with_preempt_recovery(
        self,
        job: QueueJob,
        target_path: str,
        headers: dict[str, str],
        raw_body: bytes,
    ) -> Response:
        """非流式请求：遇到 P0 硬抢占立即中断上游并重入队头，GPU 空闲后无损重放。"""
        url = f"{self.upstream_base}{target_path}"
        client, own = self._get_client()
        try:
            while True:
                ok = await self.scheduler.acquire(job)
                if not ok:
                    return JSONResponse(status_code=499, content={"error": "job cancelled", "job_id": job.id})

                req_task = asyncio.create_task(
                    client.request(job.request_method, url, headers=headers, content=raw_body)
                )
                preempt_task = asyncio.create_task(job.preempt_event.wait())
                cancel_task = asyncio.create_task(job.cancel_event.wait())
                job.active_task = req_task

                done, pending = await asyncio.wait(
                    {req_task, preempt_task, cancel_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                    try:
                        await p
                    except (asyncio.CancelledError, Exception):
                        pass

                if job.cancel_event.is_set():
                    await self.scheduler.release(job, status="cancelled")
                    return JSONResponse(status_code=499, content={"error": "job cancelled", "job_id": job.id})

                if preempt_task in done or job.preempt_event.is_set():
                    # 硬抢占打断 -> 重入队头继续挂起等待恢复
                    await self.scheduler.requeue_front(job, job.preempt_reason or "preempted")
                    continue

                try:
                    resp = req_task.result()
                except httpx.HTTPError as exc:
                    if self.scheduler.is_preempted:
                        await self.scheduler.requeue_front(job, self.scheduler.preempt_reason or "preempted")
                        continue
                    await self.scheduler.release(job, status="failed", error=str(exc))
                    return JSONResponse(status_code=502, content={"error": f"上游请求失败: {exc}", "job_id": job.id})

                await self.scheduler.release(job, status="completed" if resp.status_code < 400 else "failed")
                resp_headers = _filtered_headers(resp.headers)
                resp_headers["X-Gate-Job-Id"] = job.id
                return Response(content=resp.content, status_code=resp.status_code, headers=resp_headers)
        except asyncio.CancelledError:
            await self.scheduler.release(job, status="cancelled")
            raise
        finally:
            if own:
                await client.aclose()

    async def _stream_with_preempt_recovery(
        self,
        job: QueueJob,
        target_path: str,
        headers: dict[str, str],
        original_payload: dict[str, Any],
        kind: str,
    ) -> AsyncIterator[bytes]:
        """SSE 流式请求：等待与抢占期间保持 TCP 不断并发送心跳，恢复后无缝续写剩余 token。"""
        keepalive_s = float(self.config.server.get("sse_keepalive_seconds", 15.0))
        url = f"{self.upstream_base}{target_path}"
        partial_text = ""
        attempt_idx = 0
        client, own = self._get_client()
        try:
            while True:
                # 排队 / 抢占等待期间周期性发 SSE 注释心跳
                try:
                    async for hb in _wait_for_slot_with_keepalive(self.scheduler, job, keepalive_s):
                        yield hb
                except asyncio.CancelledError:
                    return

                cur_payload = (
                    build_continuation_payload(original_payload, partial_text, kind)
                    if partial_text
                    else original_payload
                )
                cur_body = json.dumps(cur_payload, ensure_ascii=False).encode("utf-8")
                attempt_idx += 1
                if partial_text:
                    yield _sse_comment(f"resuming continuation (attempt={attempt_idx}, prefix_chars={len(partial_text)})")

                interrupted_by_preempt = False
                skip_anthropic_start = bool(partial_text and kind == "llm_messages")
                try:
                    async with client.stream("POST", url, headers=headers, content=cur_body) as resp:
                        if resp.status_code >= 400:
                            err_bytes = await resp.aread()
                            if self.scheduler.is_preempted:
                                interrupted_by_preempt = True
                            else:
                                await self.scheduler.release(
                                    job, status="failed", error=f"HTTP {resp.status_code}"
                                )
                                yield err_bytes
                                return
                        else:
                            line_iter = resp.aiter_lines().__aiter__()
                            preempt_task = asyncio.create_task(job.preempt_event.wait())
                            cancel_task = asyncio.create_task(job.cancel_event.wait())
                            next_task: asyncio.Task[str] | None = None
                            try:
                                while True:
                                    next_task = asyncio.create_task(line_iter.__anext__())
                                    done, _ = await asyncio.wait(
                                        {next_task, preempt_task, cancel_task},
                                        return_when=asyncio.FIRST_COMPLETED,
                                    )
                                    if cancel_task in done or job.cancel_event.is_set():
                                        next_task.cancel()
                                        with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                                            await next_task
                                        await self.scheduler.release(job, status="cancelled")
                                        return
                                    if preempt_task in done or job.preempt_event.is_set():
                                        next_task.cancel()
                                        with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                                            await next_task
                                        interrupted_by_preempt = True
                                        break
                                    try:
                                        line = next_task.result()
                                    except StopAsyncIteration:
                                        break
                                    finally:
                                        next_task = None
                                    # 续写 Anthropic 消息流时跳过重复的 message_start / content_block_start
                                    if skip_anthropic_start and line.startswith("data:"):
                                        if '"message_start"' in line or '"content_block_start"' in line:
                                            continue
                                    delta = extract_sse_delta_text(line, kind)
                                    if delta:
                                        partial_text += delta
                                        job.partial_text = partial_text
                                    yield (line + "\n").encode("utf-8")
                            finally:
                                for wait_t in (next_task, preempt_task, cancel_task):
                                    if wait_t is not None and not wait_t.done():
                                        wait_t.cancel()
                                        with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                                            await wait_t
                except (httpx.HTTPError, asyncio.CancelledError) as exc:
                    if job.cancel_event.is_set():
                        await self.scheduler.release(job, status="cancelled")
                        return
                    if job.preempt_event.is_set() or self.scheduler.is_preempted:
                        interrupted_by_preempt = True
                    elif isinstance(exc, asyncio.CancelledError):
                        await self.scheduler.release(job, status="cancelled", error="client disconnected")
                        raise
                    else:
                        detail = f"{type(exc).__name__}: {str(exc)[:220]}"
                        await self.scheduler.release(job, status="failed", error=detail)
                        yield _sse_comment(f"error: {detail}")
                        return

                if interrupted_by_preempt:
                    yield _sse_comment(f"preempted by {job.preempt_reason or self.scheduler.preempt_reason}, requeued")
                    await self.scheduler.requeue_front(
                        job,
                        job.preempt_reason or self.scheduler.preempt_reason or "preempted",
                        partial_text=partial_text,
                    )
                    continue

                await self.scheduler.release(job, status="completed")
                return
        finally:
            if own:
                await client.aclose()

    # =========================================================================
    # ComfyUI POST /prompt 异步提交 + 持久化 + 硬抢占自动重提交
    # =========================================================================
    async def handle_comfyui_prompt(self, request: Request, target_path: str) -> Response:
        if not is_authorized(request, self.config):
            return JSONResponse(status_code=401, content={"error": "unauthorized"})
        raw_body = await request.body()
        agent_id = identify_agent(request, self.config)
        job = self.scheduler.create_job(
            kind="comfyui_prompt",
            agent_id=agent_id,
            model="comfyui_auto",
            request_method="POST",
            request_path=target_path,
            payload_json=raw_body.decode("utf-8", errors="replace"),
            is_stream=False,
        )
        # 若当前未处于 P0 抢占且无冲突任务，立即提交并启动后台完成跟踪；否则先落盘排队等待自动提交
        if self.scheduler.is_preempted:
            self.scheduler.enqueue(job)
            task = asyncio.create_task(self._run_comfyui_job(job))
            self._comfy_tasks[job.id] = task
            return JSONResponse(
                status_code=202,
                content={
                    "prompt_id": job.id,
                    "gate_job_id": job.id,
                    "status": "preempted_waiting",
                    "message": f"当前 GPU 被 {self.scheduler.preempt_reason} 占用，workflow 已落盘，空闲后自动提交渲染",
                },
            )

        ok = await self.scheduler.acquire(job)
        if not ok:
            return JSONResponse(status_code=499, content={"error": "job cancelled", "job_id": job.id})

        prompt_id, resp_status, resp_content = await self._submit_comfyui_once(job)
        if resp_status is None:
            # 提交瞬间遇硬抢占 -> 转为后台等待重提
            await self.scheduler.requeue_front(job, job.preempt_reason or "preempted")
            task = asyncio.create_task(self._run_comfyui_job(job))
            self._comfy_tasks[job.id] = task
            return JSONResponse(
                status_code=202,
                content={
                    "prompt_id": job.id,
                    "gate_job_id": job.id,
                    "status": "preempted_waiting",
                    "message": "提交期间发生硬抢占，已保存 workflow 并等待自动重提交",
                },
            )
        if resp_status >= 400:
            await self.scheduler.release(job, status="failed", error=f"HTTP {resp_status}")
            return Response(content=resp_content, status_code=resp_status, media_type="application/json")

        job.upstream_job_id = prompt_id
        self.scheduler.store.upsert_job(job.to_record())
        # 启动后台完成跟踪：若渲染期间被 P0 抢占，自动将原始 workflow 重入队头并在空闲后重提交
        task = asyncio.create_task(self._track_comfyui_until_done(job, prompt_id))
        self._comfy_tasks[job.id] = task
        return Response(
            content=resp_content,
            status_code=resp_status,
            media_type="application/json",
            headers={"X-Gate-Job-Id": job.id},
        )

    async def _submit_comfyui_once(self, job: QueueJob) -> tuple[str, int | None, bytes]:
        url = f"{self.upstream_base}{job.request_path}"
        body = job.payload_json.encode("utf-8")
        client, own = self._get_client()
        try:
            resp = await client.post(url, content=body, headers={"Content-Type": "application/json"}, timeout=180.0)
            prompt_id = ""
            if resp.status_code < 400:
                try:
                    prompt_id = str((resp.json() or {}).get("prompt_id") or "")
                except Exception:
                    prompt_id = ""
            return prompt_id, resp.status_code, resp.content
        except httpx.HTTPError:
            if job.preempt_event.is_set() or self.scheduler.is_preempted:
                return "", None, b""
            return "", 502, b'{"error":"comfyui unreachable"}'
        finally:
            if own:
                await client.aclose()

    async def _run_comfyui_job(self, job: QueueJob) -> None:
        """后台循环：等待 GPU 空闲 -> 自动提交/重提交 workflow -> 跟踪直至完成。"""
        try:
            while not job.cancel_event.is_set():
                ok = await self.scheduler.acquire(job)
                if not ok:
                    return
                prompt_id, status_code, _ = await self._submit_comfyui_once(job)
                if status_code is None or job.preempt_event.is_set():
                    await self.scheduler.requeue_front(job, job.preempt_reason or "preempted")
                    continue
                if status_code >= 400 or not prompt_id:
                    await self.scheduler.release(job, status="failed", error=f"ComfyUI resubmit HTTP {status_code}")
                    return
                job.upstream_job_id = prompt_id
                self.scheduler.store.upsert_job(job.to_record())
                completed = await self._poll_comfyui_history(job, prompt_id)
                if completed:
                    await self.scheduler.release(job, status="completed")
                    return
                if job.cancel_event.is_set():
                    await self.scheduler.release(job, status="cancelled")
                    return
                await self.scheduler.requeue_front(job, job.preempt_reason or "preempted")
        finally:
            self._comfy_tasks.pop(job.id, None)

    async def _track_comfyui_until_done(self, job: QueueJob, prompt_id: str) -> None:
        """跟踪已即时返回 200 的 ComfyUI prompt；若中途被硬抢占则自动转入后台重提交循环。"""
        try:
            completed = await self._poll_comfyui_history(job, prompt_id)
            if completed:
                await self.scheduler.release(job, status="completed")
                return
            if job.cancel_event.is_set():
                await self.scheduler.release(job, status="cancelled")
                return
            await self.scheduler.requeue_front(job, job.preempt_reason or "preempted")
            await self._run_comfyui_job(job)
        finally:
            self._comfy_tasks.pop(job.id, None)

    async def _poll_comfyui_history(self, job: QueueJob, prompt_id: str, poll_s: float = 2.0) -> bool:
        """轮询 ComfyUI /history/{prompt_id} 直到完成；若被抢占或取消返回 False。"""
        if not prompt_id:
            return True
        url = f"{self.upstream_base}/comfyui/history/{prompt_id}"
        client, own = self._get_client()
        try:
            while True:
                if job.cancel_event.is_set() or job.preempt_event.is_set():
                    return False
                try:
                    r = await client.get(url, timeout=5.0)
                    if r.status_code == 200:
                        data = r.json() or {}
                        if prompt_id in data:
                            return True
                    elif r.status_code == 409:
                        # ComfyUI 已被卸载，需要重提
                        return False
                except Exception:
                    if job.preempt_event.is_set():
                        return False
                await asyncio.sleep(poll_s)
        finally:
            if own:
                await client.aclose()

    def recover_persisted_comfyui_jobs(self) -> int:
        """服务启动时从 SQLite 恢复未完成的 ComfyUI 异步 workflow 任务。"""
        rows = self.scheduler.store.list_pending_comfyui_jobs()
        for r in rows:
            job = self.scheduler.create_job(
                kind="comfyui_prompt",
                agent_id=r["agent_id"],
                model=r["model"] or "comfyui_auto",
                request_method="POST",
                request_path=r["request_path"] or "/comfyui/prompt",
                payload_json=r["payload_json"],
                job_id=r["id"],
            )
            job.is_requeued = True
            self.scheduler.enqueue(job)
            task = asyncio.create_task(self._run_comfyui_job(job))
            self._comfy_tasks[job.id] = task
        return len(rows)
