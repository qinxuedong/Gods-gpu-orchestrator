"""P0 硬抢占仲裁器判定逻辑、Steam 扫描与退出冷却测试。"""
from __future__ import annotations

from pathlib import Path

from gpu_gate.config import GateConfig
from gpu_gate.gpu_monitor import GpuStats, ProcessSnapshot, _opt_float, _opt_int, parse_steam_library_paths, query_gpu_stats
from gpu_gate.watcher import PreemptionArbiter, detect_triggers


def test_detect_all_trigger_modes_and_exclusions() -> None:
    cfg_pre = {
        "train_protect_dirs": ["/mock/train-lora"],
        "dcc_mode1_exes": ["cinema 4d.exe", "afterfx.exe"],
        "dcc_mode2_exes": ["photoshop.exe"],
        "dcc_mode2_substrings": ["filmcraft"],
        "excluded_exes": ["dwm.exe", "steam.exe", "basalt.exe"],
        "excluded_cmdline_substrings": ["comfyui\\main.py"],
        "mode2_vram_threshold_mib": 2500,
        "unknown_vram_threshold_mib": 4000,
    }
    game_dirs = [r"\mock\steam\common\sample game\\".replace("\\\\", "\\")]
    procs = [
        # 系统进程与平台自身即使高显存也不得误触发
        ProcessSnapshot(pid=1, name="dwm.exe", exe="/windows/system32/dwm.exe", cmdline=""),
        ProcessSnapshot(pid=2, name="steam.exe", exe="/mock/steam/steam.exe", cmdline=""),
        ProcessSnapshot(pid=3, name="python.exe", exe="/mock/comfyui/python.exe", cmdline=r"python ComfyUI\main.py"),
        # 模式 II 低显存不触发
        ProcessSnapshot(pid=4, name="Photoshop.exe", exe="/mock/adobe/Photoshop.exe", cmdline=""),
    ]
    vram = {1: 4800.0, 2: 200.0, 3: 22000.0, 4: 1200.0}
    assert detect_triggers(cfg_pre, procs, vram, game_dirs) == []

    # 依次加入训练保护、游戏、模式 I、模式 II(>2500)、未知(>4000)
    procs2 = procs + [
        ProcessSnapshot(pid=10, name="python.exe", exe="/mock/train-lora/venv/python.exe", cmdline="train.py"),
        ProcessSnapshot(pid=11, name="SampleGame.exe", exe="/mock/steam/common/sample game/bin/SampleGame.exe", cmdline=""),
        ProcessSnapshot(pid=12, name="AfterFX.exe", exe="/mock/adobe/AfterFX.exe", cmdline=""),
        ProcessSnapshot(pid=13, name="Photoshop.exe", exe="/mock/adobe/Photoshop.exe", cmdline=""),
        ProcessSnapshot(pid=14, name="mystery-cuda.exe", exe="/mock/temp/mystery-cuda.exe", cmdline=""),
    ]
    vram2 = {**vram, 13: 3200.0, 14: 5500.0}
    trigs = detect_triggers(cfg_pre, procs2, vram2, game_dirs)
    kinds = [t.kind for t in trigs]
    assert kinds == ["train_exclusive", "game", "dcc_mode1", "dcc_mode2", "unknown_gpu"]


def test_arbiter_cooldown_and_recovery(tmp_path: Path) -> None:
    cfg_path = tmp_path / "gpu-gate.yaml"
    cfg_path.write_text(
        """
server: {}
preemption:
  cooldown_seconds: 30
  discovery_seconds: 60
  dcc_mode1_exes: ["blender.exe"]
  excluded_exes: []
  excluded_cmdline_substrings: []
priorities: {}
""",
        encoding="utf-8",
    )
    cfg = GateConfig(cfg_path)
    now = [100.0]
    procs = [[ProcessSnapshot(pid=50, name="blender.exe", exe=r"C:\Blender\blender.exe", cmdline="")]]
    events: list[str] = []

    arb = PreemptionArbiter(
        cfg,
        on_preempt=lambda reason, _trigs: events.append(f"preempt:{reason}"),
        on_recover=lambda: events.append("recover"),
        process_provider=lambda: procs[0],
        vram_provider=lambda: {},
        gpu_stats_provider=lambda: GpuStats(used_mib=12000, free_mib=20000, total_mib=32607),
        clock=lambda: now[0],
    )

    # 1. 检测到 Blender -> 立即抢占
    st = arb.tick()
    assert st.preempted is True
    assert events == ["preempt:dcc_mode1:blender.exe"]

    # 2. Blender 退出 -> 从最后一次触发时刻 (100s) 起计算 30s 冷却
    procs[0] = []
    now[0] = 110.0
    st = arb.tick()
    assert st.preempted is True
    assert st.cooldown_remaining_s == 20.0
    now[0] = 128.0
    st = arb.tick()
    assert st.preempted is True
    assert st.cooldown_remaining_s == 2.0
    assert events == ["preempt:dcc_mode1:blender.exe"]

    # 3. 冷却满 30s -> 自动恢复
    now[0] = 131.0
    st = arb.tick()
    assert st.preempted is False
    assert st.cooldown_remaining_s == 0.0
    assert events == ["preempt:dcc_mode1:blender.exe", "recover"]


def test_parse_steam_library_vdf(tmp_path: Path) -> None:
    vdf = tmp_path / "libraryfolders.vdf"
    vdf.write_text(
        '"libraryfolders"\n{\n  "0"\n  {\n    "path" "/mock/lib-a"\n  }\n  "1"\n  {\n    "path" "/mock/lib-b"\n  }\n}\n',
        encoding="utf-8",
    )
    libs = parse_steam_library_paths(vdf)
    assert [str(p).replace("\\", "/") for p in libs] == ["/mock/lib-a", "/mock/lib-b"]


def test_query_gpu_stats_parses_power_and_fan(monkeypatch) -> None:
    import subprocess

    sample = "3646, 28961, 32607, 7, 44.65, 58.16, 575.00, 0\n"
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: sample)
    st = query_gpu_stats()
    assert st.used_mib == 3646
    assert st.total_mib == 32607
    assert st.util_pct == 7
    assert st.temp_c == 45
    assert st.power_w == 58.16
    assert st.power_limit_w == 575.0
    assert st.fan_pct == 0

    assert _opt_float("[N/A]") is None
    assert _opt_int("Not Supported") is None
    assert _opt_float("58.16") == 58.16


def test_managed_only_excluded_exes_checks_ancestor_chain() -> None:
    cfg_pre = {
        "excluded_exes": ["dwm.exe", "llama-swap.exe"],
        "excluded_cmdline_substrings": [],
        "managed_parent_exes": ["llama-swap.exe", "llama-swap"],
        "managed_only_excluded_exes": ["mock-engine.exe"],
        "unknown_vram_threshold_mib": 4000,
    }
    procs = [
        # 受 llama-swap 托管的多级子进程 -> 正常排除
        ProcessSnapshot(pid=100, ppid=1, name="llama-swap.exe", exe="", cmdline=""),
        ProcessSnapshot(pid=101, ppid=100, name="powershell.exe", exe="", cmdline=""),
        ProcessSnapshot(pid=102, ppid=101, name="mock-engine.exe", exe="", cmdline=""),
        # 外部手动拉起的高显存实例 -> 必须被捕获
        ProcessSnapshot(pid=200, ppid=1, name="cmd.exe", exe="", cmdline=""),
        ProcessSnapshot(pid=201, ppid=200, name="mock-engine.exe", exe="", cmdline=""),
        # 外部空载实例（低于阈值）-> 不误报抢占
        ProcessSnapshot(pid=202, ppid=200, name="mock-engine.exe", exe="", cmdline=""),
        # 父子环路保护 -> 不死循环且不被误判为托管
        ProcessSnapshot(pid=300, ppid=301, name="helper.exe", exe="", cmdline=""),
        ProcessSnapshot(pid=301, ppid=300, name="mock-engine.exe", exe="", cmdline=""),
    ]
    vram = {102: 21000.0, 201: 21180.0, 202: 500.0, 301: 9000.0}
    trigs = detect_triggers(cfg_pre, procs, vram, [])
    # 相同 kind + label 会去重，只保留高显存的一条并带有非托管说明
    assert len(trigs) == 1
    assert trigs[0].kind == "unknown_gpu"
    assert trigs[0].label == "外部 mock-engine.exe"
    assert trigs[0].pid in (201, 301)
    assert "非 llama-swap 托管" in trigs[0].detail


def test_managed_only_excluded_cmdline_and_safe_cleanup(monkeypatch, tmp_path: Path) -> None:
    import subprocess
    import gpu_gate.backends as backends_mod
    from gpu_gate.backends import BackendController

    cfg_pre = {
        "excluded_exes": ["dwm.exe", "llama-swap.exe"],
        "excluded_cmdline_substrings": [],
        "managed_parent_exes": ["llama-swap.exe", "llama-swap"],
        "managed_only_excluded_cmdline_substrings": [r"comfyui\main.py"],
        "unknown_vram_threshold_mib": 4000,
    }
    procs = [
        ProcessSnapshot(pid=100, ppid=1, name="llama-swap.exe", exe="", cmdline=""),
        ProcessSnapshot(pid=101, ppid=100, name="python.exe", exe="", cmdline="python /mock/ComfyUI/main.py --port 10004"),
        ProcessSnapshot(pid=200, ppid=1, name="cmd.exe", exe="", cmdline=""),
        ProcessSnapshot(pid=201, ppid=200, name="python.exe", exe="", cmdline="python /mock/ComfyUI/main.py --port 8189"),
        ProcessSnapshot(pid=202, ppid=200, name="python.exe", exe="", cmdline="python /mock/ComfyUI/main.py --port 8190"),
    ]
    vram = {101: 16000.0, 201: 15500.0, 202: 500.0}
    trigs = detect_triggers(cfg_pre, procs, vram, [])
    assert len(trigs) == 1
    assert trigs[0].kind == "unknown_gpu"
    assert trigs[0].label == "外部 ComfyUI"
    assert trigs[0].pid == 201
    assert "非 llama-swap 托管" in trigs[0].detail

    from gpu_gate.watcher import ArbiterStatus
    assert ArbiterStatus(preempted=True, triggers=trigs).primary_reason == "外部 ComfyUI"

    # 兜底强制清理绝不得误杀外部手动启动的 ComfyUI (PID 201)
    cfg_path = tmp_path / "gpu-gate.yaml"
    cfg_path.write_text(
        """
server: {}
preemption:
  managed_parent_exes: ["llama-swap.exe"]
  managed_cleanup_cmdline_substrings: ["comfyui/main.py"]
priorities: {}
""",
        encoding="utf-8",
    )
    killed_cmds: list[list[str]] = []
    monkeypatch.setattr(backends_mod, "list_processes", lambda: procs)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: killed_cmds.append(cmd))
    ctrl = BackendController(GateConfig(cfg_path))
    killed = ctrl._force_kill_leftover_managed()
    assert killed == [101]
    assert len(killed_cmds) == 1 and "101" in killed_cmds[0]
