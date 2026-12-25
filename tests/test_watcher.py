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
