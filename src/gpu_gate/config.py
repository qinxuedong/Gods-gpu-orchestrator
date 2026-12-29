"""配置加载、本机覆盖合并与动态优先级规则原子落盘。"""
from __future__ import annotations

import copy
import os
import threading
from pathlib import Path
from typing import Any

import yaml

# 仓库根目录（src/gpu_gate/config.py -> 上三级）
REPO_ROOT = Path(__file__).resolve().parents[2]
_LOCAL_DEFAULT_CONFIG = REPO_ROOT / ".local" / "configs" / "gpu-gate.yaml"
DEFAULT_CONFIG_PATH = _LOCAL_DEFAULT_CONFIG if _LOCAL_DEFAULT_CONFIG.exists() else (REPO_ROOT / "configs" / "gpu-gate.yaml")


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """递归合并字典，override 覆盖同名键。"""
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


class GateConfig:
    """线程安全的 gpu-gate 配置管理器，支持热更新与原子写回。"""

    def __init__(self, path: Path | str = DEFAULT_CONFIG_PATH, local_path: Path | str | None = None):
        self.path = Path(path).resolve()
        if local_path is not None:
            self.local_path = Path(local_path).resolve()
        else:
            self.local_path = self.path.with_name(f"{self.path.stem}.local{self.path.suffix}")
        self._lock = threading.RLock()
        self.data: dict[str, Any] = {}
        self.reload()

    def reload(self) -> dict[str, Any]:
        """重新读取主配置与可选的 .local.yaml 覆盖文件。"""
        with self._lock:
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
            if self.local_path.exists():
                local_raw = yaml.safe_load(self.local_path.read_text(encoding="utf-8")) or {}
                raw = _deep_merge(raw, local_raw)
            self.data = raw
            return copy.deepcopy(self.data)

    def _save_base_priorities(self, priorities: dict[str, Any]) -> None:
        """仅更新主配置文件中的 priorities 段，保留其余配置并原子替换。"""
        base_raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
        base_raw["priorities"] = copy.deepcopy(priorities)
        tmp_path = self.path.with_suffix(".yaml.tmp")
        tmp_path.write_text(
            yaml.safe_dump(base_raw, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.path)

    @property
    def server(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.data.get("server", {}))

    @property
    def preemption(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.data.get("preemption", {}))

    @property
    def priorities(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.data.get("priorities", {}))

    def get_db_path(self) -> Path:
        raw = self.server.get("db_path", "logs/gpu-gate.sqlite")
        p = Path(raw)
        if p.is_absolute():
            return p
        # 若配置在 .local/configs/ 或 configs/ 下，统一相对仓库根目录解析运行时状态目录
        return (REPO_ROOT / p).resolve()

    def read_api_key(self) -> str:
        """从 api_key_file 读取局域网鉴权密钥（失败返回空串）。"""
        key_file = self.server.get("api_key_file")
        if not key_file:
            return ""
        p = Path(key_file)
        if not p.exists():
            return ""
        try:
            return p.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        except Exception:
            return ""

    def resolve_agent_priority(self, agent_id: str, model: str = "") -> int:
        """根据客户端标识与模型偏移计算初始优先级。"""
        with self._lock:
            pri = self.data.get("priorities", {})
            default_p = int(pri.get("default_priority", 20))
            agents = {k.lower(): int(v) for k, v in (pri.get("agents") or {}).items()}
            models = {k.lower(): int(v) for k, v in (pri.get("models") or {}).items()}
            base = agents.get((agent_id or "").lower(), default_p)
            if base == default_p and agent_id:
                aid = agent_id.lower()
                for key, val in agents.items():
                    if key in aid:
                        base = val
                        break
            offset = models.get((model or "").lower(), 0)
            return base + offset

    def update_priorities(
        self,
        *,
        agents: dict[str, int] | None = None,
        models: dict[str, int] | None = None,
        default_priority: int | None = None,
        replace_agents: bool = False,
        persist: bool = True,
    ) -> dict[str, Any]:
        """动态更新客户端/模型优先级规则并立即生效。"""
        with self._lock:
            pri = copy.deepcopy(self.data.get("priorities", {}))
            if default_priority is not None:
                pri["default_priority"] = int(default_priority)
            if agents is not None:
                if replace_agents:
                    pri["agents"] = {str(k).strip().lower(): int(v) for k, v in agents.items() if str(k).strip()}
                else:
                    cur = {str(k).strip().lower(): int(v) for k, v in (pri.get("agents") or {}).items()}
                    for k, v in agents.items():
                        key = str(k).strip().lower()
                        if key:
                            cur[key] = int(v)
                    pri["agents"] = cur
            if models is not None:
                cur_m = dict(pri.get("models") or {})
                for k, v in models.items():
                    key = str(k).strip()
                    if key:
                        cur_m[key] = int(v)
                pri["models"] = cur_m
            self.data["priorities"] = pri
            if persist:
                self._save_base_priorities(pri)
            return copy.deepcopy(pri)

    def delete_agent_rule(self, agent_id: str, persist: bool = True) -> dict[str, Any]:
        """删除指定客户端优先级规则（同步从所有场景预设中移除）。"""
        with self._lock:
            target = agent_id.strip().lower()
            pri = copy.deepcopy(self.data.get("priorities", {}))
            agents = {str(k).strip().lower(): int(v) for k, v in (pri.get("agents") or {}).items()}
            agents.pop(target, None)
            pri["agents"] = agents
            for preset in (pri.get("presets") or {}).values():
                if isinstance(preset, dict) and isinstance(preset.get("agents"), dict):
                    preset["agents"] = {
                        str(k).strip().lower(): int(v)
                        for k, v in preset["agents"].items()
                        if str(k).strip().lower() != target
                    }
            self.data["priorities"] = pri
            if persist:
                self._save_base_priorities(pri)
            return copy.deepcopy(pri)

    def set_preset_order(
        self,
        preset_name: str,
        ordered_agents: list[str],
        *,
        activate: bool = False,
        persist: bool = True,
    ) -> dict[str, Any]:
        """按拖拽后的从上到下顺序生成严格递减权重并写入指定预设列。"""
        with self._lock:
            pri = copy.deepcopy(self.data.get("priorities", {}))
            presets = pri.get("presets") or {}
            if preset_name not in presets:
                raise KeyError(f"未知场景预设: {preset_name}")
            seen: set[str] = set()
            names: list[str] = []
            for raw in ordered_agents:
                key = str(raw).strip().lower()
                if key and key not in seen:
                    seen.add(key)
                    names.append(key)
            if not names:
                raise ValueError("排序列表不能为空")
            default_p = int(pri.get("default_priority", 20))
            top = max(150, default_p + len(names) - 1)
            span = max(1, len(names) - 1)
            ranked: dict[str, int] = {}
            for i, name in enumerate(names):
                ranked[name] = top if len(names) == 1 else int(top - round(i * (top - default_p) / span))
            presets[preset_name]["agents"] = ranked
            pri["presets"] = presets
            if activate or pri.get("active_preset") == preset_name:
                pri["active_preset"] = preset_name
                pri["agents"] = copy.deepcopy(ranked)
            self.data["priorities"] = pri
            if persist:
                self._save_base_priorities(pri)
            return copy.deepcopy(pri)

    def set_preset_groups(
        self,
        groups: dict[str, list[str]],
        *,
        active_preset: str | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        """更新去重后的三列归属分组：每个软件全局仅归属 1 列，高亮列整组优先级严格高于其他列。"""
        with self._lock:
            pri = copy.deepcopy(self.data.get("priorities", {}))
            presets = pri.get("presets") or {}
            if active_preset is not None:
                if active_preset not in presets:
                    raise KeyError(f"未知场景预设: {active_preset}")
                pri["active_preset"] = active_preset
            cur_active = pri.get("active_preset") or next(iter(presets), "")

            seen: set[str] = set()
            deduped: dict[str, list[str]] = {}
            for pk in presets:
                deduped[pk] = []
                for raw in groups.get(pk) or []:
                    key = str(raw).strip().lower()
                    if key and key not in seen:
                        seen.add(key)
                        deduped[pk].append(key)

            # 按“高亮列优先、其余列顺延”生成全局严格递减权重，保证高亮列整组绝对优先
            ordered_cols = ([cur_active] if cur_active in deduped else []) + [
                pk for pk in deduped if pk != cur_active
            ]
            ordered_all: list[str] = []
            for pk in ordered_cols:
                ordered_all.extend(deduped[pk])

            default_p = int(pri.get("default_priority", 20))
            top = max(150, default_p + len(ordered_all) * 2)
            span = max(1, len(ordered_all) - 1)
            weight_map: dict[str, int] = {}
            for i, name in enumerate(ordered_all):
                weight_map[name] = top if len(ordered_all) == 1 else int(top - round(i * (top - default_p) / span))

            for pk, items in deduped.items():
                presets[pk]["agents"] = {name: weight_map[name] for name in items}
            # 保留未分配进预设列的已有客户端（位于右侧「本机程序库」），统一回落为默认权重避免越权
            for existing_key in list((pri.get("agents") or {}).keys()):
                ek = str(existing_key).strip().lower()
                if ek and ek not in weight_map:
                    weight_map[ek] = default_p
            pri["presets"] = presets
            pri["agents"] = weight_map
            self.data["priorities"] = pri
            if persist:
                self._save_base_priorities(pri)
            return copy.deepcopy(pri)

    def rename_preset(self, preset_name: str, label: str, persist: bool = True) -> dict[str, Any]:
        """重命名场景预设板块显示名称并原子写盘。"""
        clean = (label or "").strip()
        if not clean:
            raise ValueError("预设名称不能为空")
        if len(clean) > 24:
            clean = clean[:24]
        with self._lock:
            pri = copy.deepcopy(self.data.get("priorities", {}))
            presets = pri.get("presets") or {}
            if preset_name not in presets:
                raise KeyError(f"未知场景预设: {preset_name}")
            presets[preset_name]["label"] = clean
            pri["presets"] = presets
            self.data["priorities"] = pri
            if persist:
                self._save_base_priorities(pri)
            return copy.deepcopy(pri)

    def apply_preset(self, preset_name: str, persist: bool = True) -> dict[str, Any]:
        """一键切换预设场景（如 coding / creative / audio），防止前一预设的高权重泄漏覆盖新预设。"""
        with self._lock:
            pri = copy.deepcopy(self.data.get("priorities", {}))
            presets = pri.get("presets") or {}
            if preset_name not in presets:
                raise KeyError(f"未知场景预设: {preset_name}")
            default_p = int(pri.get("default_priority", 20))
            preset_agents = {
                str(k).strip().lower(): int(v)
                for k, v in (presets[preset_name].get("agents") or {}).items()
                if str(k).strip()
            }
            all_keys = {str(k).strip().lower() for k in (pri.get("agents") or {}) if str(k).strip()}
            for pv in presets.values():
                if isinstance(pv, dict) and isinstance(pv.get("agents"), dict):
                    all_keys.update(str(k).strip().lower() for k in pv["agents"] if str(k).strip())
            all_keys.update(preset_agents.keys())
            new_agents = {k: preset_agents.get(k, default_p) for k in sorted(all_keys)}
            pri["agents"] = new_agents
            pri["active_preset"] = preset_name
            self.data["priorities"] = pri
            if persist:
                self._save_base_priorities(pri)
            return copy.deepcopy(pri)
