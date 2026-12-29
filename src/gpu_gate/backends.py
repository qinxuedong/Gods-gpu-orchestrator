"""统一后端显存快卸控制器（ComfyUI interrupt + llama-swap /unload + lms unload + 定向兜底）。"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import time
from typing import Any

import httpx

from .config import GateConfig
from .gpu_monitor import list_processes, query_gpu_stats


class BackendController:
    """秒级清空全部本平台受管 AI 引擎显存，严禁触碰训练/游戏/DCC 进程。"""

    def __init__(self, config: GateConfig, http_client: httpx.AsyncClient | None = None):
        self.config = config
        self._http = http_client

    async def get_running_models(self) -> list[dict[str, Any]]:
        base = self.config.server.get("llama_swap_url", "http://127.0.0.1:9001").rstrip("/")
        client = self._http or httpx.AsyncClient(timeout=3.0)
        own = self._http is None
        try:
            r = await client.get(f"{base}/running", timeout=3.0)
            if r.status_code == 200:
                return (r.json() or {}).get("running") or []
        except Exception:
            pass
        finally:
            if own:
                await client.aclose()
        return []

    async def _interrupt_comfyui(self, client: httpx.AsyncClient, base: str) -> bool:
        try:
            r = await client.post(f"{base}/comfyui/interrupt", timeout=1.0)
            return r.status_code < 500
        except Exception:
            return False

    async def _unload_llama_swap(self, client: httpx.AsyncClient, base: str, timeout: float) -> bool:
        try:
            r = await client.get(f"{base}/unload", timeout=timeout)
            return r.status_code == 200
        except Exception:
            return False

    async def _unload_lm_studio(self) -> bool:
        lms_path = shutil.which("lms") or os.environ.get("LMS_EXE", "")
        if not lms_path:
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                lms_path,
                "unload",
                "--all",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            await asyncio.wait_for(proc.wait(), timeout=2.5)
            return proc.returncode == 0
        except Exception:
            return False

    def _force_kill_leftover_managed(self) -> list[int]:
        """仅定向清理明确列入 managed_cleanup_* 且确认由 llama-swap 托管的遗留进程，绝不碰外部 ComfyUI/训练/游戏/DCC。"""
        from .watcher import has_ancestor_exe

        cfg_pre = self.config.preemption
        exes = {x.lower() for x in (cfg_pre.get("managed_cleanup_exes") or [])}
        cmds = [x.lower().replace("/", "\\") for x in (cfg_pre.get("managed_cleanup_cmdline_substrings") or []) if x]
        managed_parents = {
            x.lower() for x in (cfg_pre.get("managed_parent_exes") or ["llama-swap.exe", "llama-swap"])
        }
        procs = list_processes()
        procs_by_pid = {p.pid: p for p in procs}
        killed: list[int] = []
        for p in procs:
            name_l = p.name.lower()
            cmd_l = p.cmdline.lower().replace("/", "\\")
            if not (name_l in exes or (name_l.startswith("python") and any(s in cmd_l for s in cmds))):
                continue
            if not has_ancestor_exe(p.pid, procs_by_pid, managed_parents):
                continue
            try:
                subprocess.run(
                    ["taskkill.exe", "/PID", str(p.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
                killed.append(p.pid)
            except Exception:
                continue
        return killed

    async def unload_all(self, *, force_fallback: bool = True) -> dict[str, Any]:
        """并发执行卸载路径，返回耗时与释放前后显存快照。"""
        t0 = time.monotonic()
        before = query_gpu_stats().used_mib
        base = self.config.server.get("llama_swap_url", "http://127.0.0.1:9001").rstrip("/")
        timeout = float(self.config.preemption.get("unload_timeout_seconds", 5.0))

        client = self._http or httpx.AsyncClient(timeout=timeout)
        own = self._http is None
        try:
            running = await self.get_running_models()
            has_comfy = any(m.get("model") == "comfyui_auto" for m in running)
            if has_comfy:
                await self._interrupt_comfyui(client, base)
            ls_ok, lms_ok = await asyncio.gather(
                self._unload_llama_swap(client, base, timeout),
                self._unload_lm_studio(),
            )
        finally:
            if own:
                await client.aclose()

        killed: list[int] = []
        if force_fallback and not ls_ok:
            killed = await asyncio.to_thread(self._force_kill_leftover_managed)

        after = query_gpu_stats().used_mib
        return {
            "elapsed_s": round(time.monotonic() - t0, 2),
            "vram_before_mib": before,
            "vram_after_mib": after,
            "llama_swap_ok": ls_ok,
            "lm_studio_ok": lms_ok,
            "killed_fallback_pids": killed,
        }

    async def get_external_comfyui_queue(self, port: int) -> tuple[bool, int, int]:
        """查询外部 ComfyUI /queue 状态，返回 (reachable, running_count, pending_count)。"""
        ok, running, pending = await self.fetch_external_comfyui_queue_items(port)
        return ok, len(running), len(pending)

    async def fetch_external_comfyui_queue_items(self, port: int) -> tuple[bool, list[dict[str, Any]], list[dict[str, Any]]]:
        """读取外部 ComfyUI /queue 完整条目，用于让路暂存与自动重提。"""
        def _parse(raw_list: Any) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for entry in raw_list or []:
                if not isinstance(entry, (list, tuple)) or len(entry) < 3 or not isinstance(entry[2], dict):
                    continue
                extra = entry[3] if len(entry) >= 4 and isinstance(entry[3], dict) else {}
                out.append(
                    {
                        "number": entry[0],
                        "prompt_id": str(entry[1]),
                        "prompt": entry[2],
                        "extra_data": extra,
                        "client_id": str(extra.get("client_id") or ""),
                    }
                )
            return out

        client = self._http or httpx.AsyncClient(timeout=2.0)
        own = self._http is None
        try:
            r = await client.get(f"http://127.0.0.1:{port}/queue", timeout=2.0)
            if r.status_code == 200:
                data = r.json() or {}
                return True, _parse(data.get("queue_running")), _parse(data.get("queue_pending"))
        except Exception:
            pass
        finally:
            if own:
                await client.aclose()
        return False, [], []

    async def interrupt_and_clear_external_comfyui(self, port: int, *, clear_pending: bool = True) -> bool:
        """清空待执行队列、打断当前渲染并释放显存（保留网页与工作流，绝不杀进程）。"""
        client = self._http or httpx.AsyncClient(timeout=3.0)
        own = self._http is None
        try:
            if clear_pending:
                r_q = await client.post(f"http://127.0.0.1:{port}/queue", json={"clear": True}, timeout=3.0)
                if r_q.status_code >= 400:
                    return False
            await client.post(f"http://127.0.0.1:{port}/interrupt", timeout=3.0)
            r_f = await client.post(
                f"http://127.0.0.1:{port}/free",
                json={"unload_models": True, "free_memory": True},
                timeout=3.0,
            )
            return r_f.status_code < 400
        except Exception:
            return False
        finally:
            if own:
                await client.aclose()

    async def submit_external_comfyui_prompt(self, port: int, item: dict[str, Any]) -> bool:
        """将暂存的外部 ComfyUI 任务按原工作流与 client_id 重新提交回原端口。"""
        body: dict[str, Any] = {"prompt": item["prompt"]}
        if item.get("extra_data"):
            body["extra_data"] = item["extra_data"]
        if item.get("client_id"):
            body["client_id"] = item["client_id"]
        client = self._http or httpx.AsyncClient(timeout=5.0)
        own = self._http is None
        try:
            r = await client.post(f"http://127.0.0.1:{port}/prompt", json=body, timeout=5.0)
            return r.status_code < 400
        except Exception:
            return False
        finally:
            if own:
                await client.aclose()

    async def free_external_comfyui(self, port: int) -> bool:
        """无损通知外部 ComfyUI 卸载闲置模型缓存并释放显存（保留网页与工作流，绝不杀进程）。"""
        client = self._http or httpx.AsyncClient(timeout=3.0)
        own = self._http is None
        try:
            r = await client.post(
                f"http://127.0.0.1:{port}/free",
                json={"unload_models": True, "free_memory": True},
                timeout=3.0,
            )
            return r.status_code < 400
        except Exception:
            return False
        finally:
            if own:
                await client.aclose()
