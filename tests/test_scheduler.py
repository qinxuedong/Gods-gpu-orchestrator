"""优先队列、动态优先级调整、预设切换、重入队头与 SQLite 持久化测试。"""
from __future__ import annotations

import asyncio
from pathlib import Path

import yaml

from gpu_gate.config import GateConfig
from gpu_gate.scheduler import PriorityScheduler
from gpu_gate.store import JobStore


def _make_cfg(tmp_path: Path) -> GateConfig:
    cfg_path = tmp_path / "gpu-gate.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "server": {"db_path": str(tmp_path / "gate.sqlite")},
                "preemption": {},
                "priorities": {
                    "active_preset": "coding",
                    "default_priority": 20,
                    "agents": {"antigravity": 100, "comfyui": 60, "n8n": 20},
                    "models": {"Qwen4-35B-A3B": 0},
                    "presets": {
                        "coding": {"label": "编码优先", "agents": {"antigravity": 100, "comfyui": 60}},
                        "creative": {"label": "生图优先", "agents": {"comfyui": 110, "antigravity": 70}},
                    },
                },
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    return GateConfig(cfg_path)


def test_priority_order_boost_and_requeue(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = _make_cfg(tmp_path)
        store = JobStore(cfg.get_db_path())
        sched = PriorityScheduler(cfg, store)

        # 先占住 GPU 槽位
        j_hold = sched.create_job(kind="llm_chat", agent_id="antigravity", model="Qwen4-35B-A3B")
        assert await sched.acquire(j_hold) is True

        # 依次入队：P3(20) -> P2(60) -> P1(100)
        j_p3 = sched.create_job(kind="llm_chat", agent_id="n8n", model="Qwen4-35B-A3B")
        j_p2 = sched.create_job(kind="comfyui_prompt", agent_id="comfyui", model="comfyui_auto")
        j_p1 = sched.create_job(kind="llm_chat", agent_id="antigravity", model="Qwen4-35B-A3B")
        sched.enqueue(j_p3)
        sched.enqueue(j_p2)
        sched.enqueue(j_p1)

        assert [j["id"] for j in sched.snapshot()["waiting"]] == [j_p1.id, j_p2.id, j_p3.id]

        # 人工置顶 P3 任务
        assert await sched.boost_to_top(j_p3.id) is True
        assert sched.snapshot()["waiting"][0]["id"] == j_p3.id

        # 模拟硬抢占打断在途任务 -> j_hold 重入队头并优先于其他普通等待任务
        running = await sched.enter_preempt("game:cyberpunk 2077")
        assert [j.id for j in running] == [j_hold.id]
        await sched.requeue_front(j_hold, "game:cyberpunk 2077", partial_text="已输出一半")
        assert sched.snapshot()["waiting"][0]["id"] in (j_p3.id, j_hold.id)
        # 恢复后验证暂停/取消动作
        assert await sched.pause_job(j_p2.id) is True
        assert await sched.cancel_job(j_p1.id) is True
        assert await sched.resume_job(j_p2.id) is True

        # 校验 SQLite 持久化记录存在
        recent = store.list_recent_jobs(20)
        assert any(r["id"] == j_hold.id and r["preempt_count"] == 1 for r in recent)
        store.close()

    asyncio.run(_run())


def test_dynamic_rules_and_preset_persist(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = _make_cfg(tmp_path)
        store = JobStore(cfg.get_db_path())
        sched = PriorityScheduler(cfg, store)

        j_hold = sched.create_job(kind="llm_chat", agent_id="antigravity")
        assert await sched.acquire(j_hold) is True

        j_a = sched.create_job(kind="llm_chat", agent_id="antigravity")
        j_c = sched.create_job(kind="comfyui_prompt", agent_id="comfyui")
        sched.enqueue(j_a)
        sched.enqueue(j_c)
        assert sched.snapshot()["waiting"][0]["id"] == j_a.id

        # 切换为生图优先预设 -> 队列立即重排且落盘
        cfg.apply_preset("creative", persist=True)
        await sched.reapply_rules()
        assert sched.snapshot()["waiting"][0]["id"] == j_c.id

        # 重载配置确认持久化生效
        cfg2 = GateConfig(cfg.path)
        assert cfg2.priorities["active_preset"] == "creative"
        assert cfg2.resolve_agent_priority("comfyui") == 110

        # 动态新增自定义客户端并删除
        cfg.update_priorities(agents={"my-bot": 150}, persist=True)
        assert GateConfig(cfg.path).resolve_agent_priority("my-bot") == 150
        cfg.delete_agent_rule("my-bot", persist=True)
        assert GateConfig(cfg.path).resolve_agent_priority("my-bot") == 20
        store.close()

    asyncio.run(_run())


def test_preset_drag_order_and_delete_cleanup(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    # 拖拽非当前生效列（creative），不应抢切 active_preset，但必须保存独立排序
    cfg.set_preset_order("creative", ["n8n", "antigravity", "comfyui"], persist=True)
    reloaded = GateConfig(cfg.path)
    assert reloaded.priorities["active_preset"] == "coding"
    cr = reloaded.priorities["presets"]["creative"]["agents"]
    assert cr["n8n"] > cr["antigravity"] > cr["comfyui"] >= 20

    # 拖拽当前生效列（coding），立即生效并写盘
    reloaded.set_preset_order("coding", ["comfyui", "n8n", "antigravity"], persist=True)
    assert reloaded.resolve_agent_priority("comfyui") > reloaded.resolve_agent_priority("n8n") > reloaded.resolve_agent_priority("antigravity")

    # 删除规则应同步从所有预设列移除
    reloaded.delete_agent_rule("n8n", persist=True)
    after_del = GateConfig(cfg.path).priorities
    assert "n8n" not in after_del["agents"]
    assert "n8n" not in after_del["presets"]["coding"]["agents"]
    assert "n8n" not in after_del["presets"]["creative"]["agents"]

    # 切换到另一预设时，不应被前一个预设的 150 权重泄漏压制
    reloaded.update_priorities(agents={"solo-high": 150}, persist=True)
    switched = reloaded.apply_preset("creative", persist=True)
    assert switched["agents"]["solo-high"] == 20
    assert switched["agents"]["antigravity"] > switched["agents"]["comfyui"]


def test_preset_groups_dedup_cross_move_and_rename(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    # 故意传入重复项 comfyui（同时在 coding 和 creative），验证全局去重且高亮列整组绝对优先
    updated = cfg.set_preset_groups(
        {"coding": ["comfyui", "antigravity"], "creative": ["comfyui", "n8n"]},
        active_preset="creative",
        persist=True,
    )
    assert updated["presets"]["coding"]["agents"].keys() == {"comfyui", "antigravity"}
    assert "comfyui" not in updated["presets"]["creative"]["agents"]
    assert list(updated["presets"]["creative"]["agents"].keys()) == ["n8n"]
    # 高亮列 creative 中的 n8n 必须严格高于非高亮列 coding 中的 comfyui 与 antigravity
    assert updated["agents"]["n8n"] > updated["agents"]["comfyui"] > updated["agents"]["antigravity"]

    # 双击重命名持久化
    cfg.rename_preset("creative", "视觉生成", persist=True)
    assert GateConfig(cfg.path).priorities["presets"]["creative"]["label"] == "视觉生成"
