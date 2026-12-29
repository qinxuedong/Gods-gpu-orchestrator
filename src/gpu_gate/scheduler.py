"""多级优先队列、硬抢占 Re-queue 队头重放、纯挂起等待与任务级实时干预。"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .config import GateConfig
from .store import JobStore


@dataclass
class QueueJob:
    id: str
    kind: str  # llm_chat | llm_completions | llm_messages | llm_responses | llm_embeddings | audio_speech | comfyui_prompt | generic
    agent_id: str
    model: str
    base_priority: int
    seq: int
    request_method: str = "POST"
    request_path: str = ""
    payload_json: str = ""
    is_stream: bool = False
    priority_boost: int = 0
    is_requeued: bool = False
    status: str = "queued"  # queued | running | preempted_waiting | paused | completed | failed | cancelled
    preempt_count: int = 0
    preempt_reason: str = ""
    partial_text: str = ""
    upstream_job_id: str = ""
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    # 运行时协调原语（不落盘）
    ready_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    preempt_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    active_task: asyncio.Task[Any] | None = field(default=None, repr=False)

    @property
    def effective_priority(self) -> int:
        return self.base_priority + self.priority_boost

    def sort_key(self) -> tuple[int, int, int]:
        # 被抢占重入队头的任务优先放行 -> 有效优先级高者优先 -> 先到先得
        return (0 if self.is_requeued else 1, -self.effective_priority, self.seq)

    def to_record(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "agent_id": self.agent_id,
            "model": self.model,
            "base_priority": self.base_priority,
            "priority_boost": self.priority_boost,
            "is_requeued": self.is_requeued,
            "status": self.status,
            "preempt_count": self.preempt_count,
            "preempt_reason": self.preempt_reason,
            "request_method": self.request_method,
            "request_path": self.request_path,
            "payload_json": self.payload_json,
            "partial_text": self.partial_text,
            "upstream_job_id": self.upstream_job_id,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def to_public_dict(self) -> dict[str, Any]:
        now = time.time()
        return {
            "id": self.id,
            "kind": self.kind,
            "agent_id": self.agent_id,
            "model": self.model,
            "base_priority": self.base_priority,
            "priority_boost": self.priority_boost,
            "effective_priority": self.effective_priority,
            "is_requeued": self.is_requeued,
            "status": self.status,
            "preempt_count": self.preempt_count,
            "preempt_reason": self.preempt_reason,
            "request_path": self.request_path,
            "is_stream": self.is_stream,
            "partial_len": len(self.partial_text),
            "upstream_job_id": self.upstream_job_id,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "wait_seconds": round(max(0.0, now - self.created_at), 1),
        }


class PriorityScheduler:
    """单卡 GPU 串行准入 + 多级优先队列 + P0 抢占重入队调度器。"""

    def __init__(self, config: GateConfig, store: JobStore):
        self.config = config
        self.store = store
        self._seq = 0
        self._jobs: dict[str, QueueJob] = {}
        self._waiting: list[QueueJob] = []
        self._running: dict[str, QueueJob] = {}
        self._preempted: bool = False
        self._preempt_reason: str = ""
        self._cond_event = asyncio.Event()
        self._lock = asyncio.Lock()

    @property
    def is_preempted(self) -> bool:
        return self._preempted

    @property
    def preempt_reason(self) -> str:
        return self._preempt_reason

    def create_job(
        self,
        *,
        kind: str,
        agent_id: str,
        model: str = "",
        request_method: str = "POST",
        request_path: str = "",
        payload_json: str = "",
        is_stream: bool = False,
        job_id: str | None = None,
    ) -> QueueJob:
        self._seq += 1
        jid = job_id or f"job-{uuid.uuid4().hex[:10]}"
        base_p = self.config.resolve_agent_priority(agent_id, model)
        job = QueueJob(
            id=jid,
            kind=kind,
            agent_id=agent_id,
            model=model,
            base_priority=base_p,
            seq=self._seq,
            request_method=request_method,
            request_path=request_path,
            payload_json=payload_json,
            is_stream=is_stream,
            status="preempted_waiting" if self._preempted else "queued",
            preempt_reason=self._preempt_reason if self._preempted else "",
        )
        self._jobs[jid] = job
        self.store.upsert_job(job.to_record())
        return job

    def enqueue(self, job: QueueJob) -> None:
        if job not in self._waiting:
            self._waiting.append(job)
        self._sort_waiting()
        self._dispatch_locked()

    def _sort_waiting(self) -> None:
        self._waiting.sort(key=lambda j: j.sort_key())

    def _dispatch_locked(self) -> None:
        """若未处于 P0 抢占且当前无占用 GPU 的在途任务，按队头优先级放行 1 个任务。"""
        if self._preempted or self._running:
            return
        self._sort_waiting()
        for idx, job in enumerate(self._waiting):
            if job.status in ("paused", "cancelled"):
                continue
            self._waiting.pop(idx)
            job.status = "running"
            job.preempt_event.clear()
            job.updated_at = time.time()
            self._running[job.id] = job
            self.store.upsert_job(job.to_record())
            job.ready_event.set()
            return

    async def acquire(self, job: QueueJob) -> bool:
        """挂起等待直到轮到该任务执行；若在等待中被取消则返回 False。"""
        async with self._lock:
            self.enqueue(job)
        while not job.ready_event.is_set():
            if job.cancel_event.is_set():
                return False
            await job.ready_event.wait()
        if job.cancel_event.is_set():
            await self.release(job, status="cancelled")
            return False
        return True

    async def requeue_front(self, job: QueueJob, reason: str, *, partial_text: str | None = None) -> None:
        """将被硬抢占打断的任务保留并放回队头，等待 GPU 空闲后自动继续执行。"""
        async with self._lock:
            if job.cancel_event.is_set():
                self._running.pop(job.id, None)
                job.status = "cancelled"
                self.store.upsert_job(job.to_record())
                self._dispatch_locked()
                return
            self._running.pop(job.id, None)
            if partial_text is not None:
                job.partial_text = partial_text
            job.is_requeued = True
            job.preempt_count += 1
            job.preempt_reason = reason
            job.status = "preempted_waiting" if self._preempted else "queued"
            job.ready_event = asyncio.Event()
            job.preempt_event = asyncio.Event()
            job.updated_at = time.time()
            if job not in self._waiting:
                self._waiting.append(job)
            self._sort_waiting()
            self.store.upsert_job(job.to_record())
            self.store.add_event(
                "requeue",
                f"任务 {job.id} ({job.agent_id}/{job.model}) 已重入队头等待恢复",
                level="warn",
                detail={"job_id": job.id, "reason": reason, "partial_len": len(job.partial_text)},
            )
            self._dispatch_locked()

    async def release(self, job: QueueJob, status: str = "completed", error: str = "") -> None:
        """任务结束时归还 GPU 槽位并立即放行下一最高优任务。"""
        async with self._lock:
            self._running.pop(job.id, None)
            if job in self._waiting:
                self._waiting.remove(job)
            job.status = status
            job.error = error
            job.updated_at = time.time()
            self.store.upsert_job(job.to_record())
            # 内存仅保留活跃任务及少量最近完成记录，避免长期增长
            if len(self._jobs) > 200:
                removable = [
                    jid
                    for jid, j in self._jobs.items()
                    if j.status in ("completed", "failed", "cancelled") and jid not in self._running
                ]
                for jid in removable[:50]:
                    self._jobs.pop(jid, None)
            self._dispatch_locked()

    async def enter_preempt(self, reason: str, *, soft: bool = False) -> list[QueueJob]:
        """进入抢占或协作让卡状态，标记排队任务等待，并返回需要中断的在途任务列表。"""
        async with self._lock:
            self._preempted = True
            self._preempt_reason = reason
            for job in self._waiting:
                if job.status == "queued":
                    job.status = "preempted_waiting"
                    job.preempt_reason = reason
                    job.updated_at = time.time()
                    self.store.upsert_job(job.to_record())
            running = list(self._running.values())
            for job in running:
                job.preempt_reason = reason
                job.preempt_event.set()
            self._cond_event.set()
            cat = "comfyui" if soft else "preempt"
            msg = (
                f"{reason}，已协作让卡（影响在途 {len(running)} 个，排队 {len(self._waiting)} 个）"
                if soft
                else f"触发 P0 硬抢占: {reason}（影响在途 {len(running)} 个，排队 {len(self._waiting)} 个）"
            )
            self.store.add_event(
                cat,
                msg,
                level="info" if soft else "warn",
                detail={"reason": reason, "running_ids": [j.id for j in running]},
            )
            return running

    async def exit_preempt(self) -> None:
        """退出 P0 抢占状态，恢复排队任务并放行队头。"""
        async with self._lock:
            self._preempted = False
            self._preempt_reason = ""
            for job in self._waiting:
                if job.status == "preempted_waiting":
                    job.status = "queued"
                    job.updated_at = time.time()
                    self.store.upsert_job(job.to_record())
            self._cond_event.set()
            self.store.add_event("recover", "GPU 已空闲并完成冷却，自动恢复调度队列", level="info")
            self._dispatch_locked()

    # =========================================================================
    # 人工动态干预（置顶插队 / 上下移 / 暂停 / 恢复 / 取消 / 规则热刷新）
    # =========================================================================
    async def boost_to_top(self, job_id: str) -> bool:
        async with self._lock:
            job = self._jobs.get(job_id)
            if not job or job not in self._waiting:
                return False
            max_eff = max((j.effective_priority for j in self._waiting), default=100)
            job.priority_boost = max(job.priority_boost, (max_eff - job.base_priority) + 100)
            job.is_requeued = True
            job.updated_at = time.time()
            self._sort_waiting()
            self.store.upsert_job(job.to_record())
            self.store.add_event("manual", f"人工置顶插队: {job.id} ({job.agent_id})", detail={"job_id": job.id})
            return True

    async def adjust_priority(self, job_id: str, delta: int) -> bool:
        async with self._lock:
            job = self._jobs.get(job_id)
            if not job or job not in self._waiting:
                return False
            job.priority_boost += int(delta)
            job.updated_at = time.time()
            self._sort_waiting()
            self.store.upsert_job(job.to_record())
            self.store.add_event(
                "manual",
                f"人工调整任务权重 {delta:+d}: {job.id} -> {job.effective_priority}",
                detail={"job_id": job.id, "delta": delta},
            )
            return True

    async def pause_job(self, job_id: str) -> bool:
        async with self._lock:
            job = self._jobs.get(job_id)
            if not job or job not in self._waiting:
                return False
            job.status = "paused"
            job.updated_at = time.time()
            self.store.upsert_job(job.to_record())
            self.store.add_event("manual", f"人工暂停排队任务: {job.id}", detail={"job_id": job.id})
            return True

    async def resume_job(self, job_id: str) -> bool:
        async with self._lock:
            job = self._jobs.get(job_id)
            if not job or job not in self._waiting or job.status != "paused":
                return False
            job.status = "preempted_waiting" if self._preempted else "queued"
            job.updated_at = time.time()
            self.store.upsert_job(job.to_record())
            self.store.add_event("manual", f"人工恢复排队任务: {job.id}", detail={"job_id": job.id})
            self._dispatch_locked()
            return True

    async def cancel_job(self, job_id: str) -> bool:
        async with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return False
            job.cancel_event.set()
            job.status = "cancelled"
            job.updated_at = time.time()
            if job in self._waiting:
                self._waiting.remove(job)
                job.ready_event.set()
            elif job.id in self._running:
                job.preempt_event.set()
                if job.active_task and not job.active_task.done():
                    job.active_task.cancel()
            self.store.upsert_job(job.to_record())
            self.store.add_event("manual", f"人工取消任务: {job.id}", level="warn", detail={"job_id": job.id})
            self._dispatch_locked()
            return True

    async def reapply_rules(self) -> None:
        """规则或场景预设变更后，立即重算所有等待中任务的基础优先级并重排。"""
        async with self._lock:
            for job in self._waiting:
                job.base_priority = self.config.resolve_agent_priority(job.agent_id, job.model)
                job.updated_at = time.time()
                self.store.upsert_job(job.to_record())
            self._sort_waiting()

    def has_demand(self) -> bool:
        """当前是否存在在途或等待中的受管任务。"""
        return bool(self._running or self._waiting)

    def top_llm_demand_priority(self) -> int | None:
        """返回在途或等待中非 ComfyUI 任务的最高有效权重；无需求返回 None。"""
        active = [
            j
            for j in (*self._running.values(), *self._waiting)
            if j.kind != "comfyui_prompt" and j.status not in ("paused", "cancelled")
        ]
        return max((j.effective_priority for j in active), default=None)

    def snapshot(self) -> dict[str, Any]:
        return {
            "preempted": self._preempted,
            "preempt_reason": self._preempt_reason,
            "running": [j.to_public_dict() for j in self._running.values()],
            "waiting": [j.to_public_dict() for j in sorted(self._waiting, key=lambda x: x.sort_key())],
        }
