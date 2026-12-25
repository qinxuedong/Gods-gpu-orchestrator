# 上游架构关系、改动边界与开源协议说明

本文档说明 **Gods GPU Orchestrator**（以下简称本项目）与底层底座 **`llama-swap`** 及其他开源项目的关系、源码边界与许可证合规情况。

---

## 一、与 `llama-swap` 的关系与改动边界

- **上游项目**：[`mostlygeek/llama-swap`](https://github.com/mostlygeek/llama-swap)
- **上游许可证**：**MIT License**（`Copyright (c) 2024 Benson Wong`）
- **集成方式**：**进程级黑盒集成（HTTP 反向代理）**

### 明确边界（零修改源码 + 同源 Release 随仓再分发）
1. **未修改 `llama-swap` 源码**：本项目未 fork `llama-swap`，也没有改动其任何 Go 或 Svelte 前端代码。
2. **随仓再分发方式（保持 Git 仓库轻量）**：为避免把 49MB+ 的二进制长期塞入 Git 历史导致每次 `git clone` 膨胀，本项目在 **自身同源 GitHub Releases（`v0.2.0` 起）** 随仓再分发官方 `llama-swap` 压缩包与 `checksums.txt`，并在仓库内完整保留其 MIT 版权声明 [THIRD_PARTY_NOTICES/llama-swap-LICENSE.md](../THIRD_PARTY_NOTICES/llama-swap-LICENSE.md)。
3. **自动安装与校验**：用户无需手动前往外部仓库下载，执行 `scripts/bootstrap.ps1` / `.sh` 或直接运行 `scripts/start-all.ps1` 时，会自动从本仓库 Release 拉取、校验 SHA256 并解压至 `bin/`（未命中对应平台资产时自动回退至上游官方 Release）。
3. **仅通过公开 HTTP 接口与配置协同**：
   - 使用其 `capacity` 显存预算路由与 `/comfyui/` 防假忙路由（仅通过 YAML 配置文件驱动）；
   - 通过 HTTP 转发推理请求（`/v1/*`、`/comfyui/*`、`/upstream/*`）；
   - 通过 `/unload` 与 `/running` 控制显存卸载与查询驻留状态；
   - 通过 `/api/metrics/overview`、`/api/metrics/diagnostics`、`/api/metrics/activity`、`/api/performance`、`/api/hardware` 聚合统计与性能数据，在本项目 `:9000` 全中文控制台统一展示。
4. **维护优势**：因为未修改上游代码，升级 `llama-swap` 只需替换 `bin/` 下的官方二进制即可，**零代码冲突**。

### 本项目在 `llama-swap` 之上新增的能力（自研层）

| 能力维度 | `llama-swap`（底座） | 本项目 `gpu-gate`（上层网关） |
|---|---|---|
| 多模型显存预算共存 / 互斥 | 原生提供（`capacity` / `matrix` / `group`） | 复用底座能力 |
| ComfyUI WebSocket 防假忙 | 原生提供（`/comfyui/`） | 透传并保留 `409` 防假忙语义 |
| **按调用方身份多级优先插队** | 仅支持按模型 ID 的静态 FIFO 权重 | **自研**：支持按 `X-Agent-Id` / Key / `User-Agent` 动态权重、场景预设与单任务置顶/升降级/暂停/取消 |
| **游戏 / 专业软件 / 训练 P0 硬抢占** | 不感知 OS 原生桌面负载 | **自研**：自动扫描 Steam 游戏库、DCC 双模式、Windows PDH WDDM 进程显存采集、训练独占保护与冷却恢复 |
| **硬抢占任务保留与恢复** | 卸载时中断连接 | **自研**：非流式无损重放、SSE `15s` 心跳保活 + 断点续写、ComfyUI workflow SQLite 持久化与自动重提交 |
| **全中文调度与全景监控控制台** | 仅英文内置 UI | **自研**：零构建全中文双页签控制台（GPU / CPU 逐核热力图 / 内存 / 网络全景 + 统计聚合）与 Windows 系统托盘 |
| **LM Studio 桌面端协同** | 不直接控制桌面端 GUI | **自研**：`scripts/lms_holder.py` 通过 `lms` CLI 按需加载/卸载并纳管进显存池 |

---

## 二、是否包含其他仓库的代码？

- **否。** 本仓库的 `src/gpu_gate/`、`scripts/`、`tests/` 及 `src/gpu_gate/static/index.html` 均为本项目原创编写，**未复制、粘贴或 fork 任何第三方仓库的源码**。
- **前端控制台**（`src/gpu_gate/static/index.html`）为纯原生 HTML / CSS / SVG / Canvas / JavaScript，**零第三方前端框架、零外部 CDN 资源**。

### 仅调研参考设计思路的项目（未引入任何代码）

| 项目 | 许可证 | 关系说明 |
|---|---|---|
| [`Vkuparin/gamepause-for-local-ai`](https://github.com/Vkuparin/gamepause-for-local-ai) | MIT | 仅在前期方案调研时参考其“监测游戏启动后自动暂停本地 AI 并带冷却恢复”的思路；本项目未引入或拷贝其任何代码、配置或二进制。 |

---

## 三、第三方依赖包及许可证清单

下表列出 `pyproject.toml` 声明的全部 Python 依赖包及其对应开源协议（版本号取自本项目实测环境）：

| 包名 | 依赖类别 | 实测版本 | 许可证 | 用途 |
|---|---|---|---|---|
| `fastapi` | 核心运行时 | `0.140.0` | **MIT** | HTTP / WebSocket 网关与管理 API 框架 |
| `uvicorn` | 核心运行时 | `0.41.0` | **BSD-3-Clause** | ASGI 服务运行时 |
| `httpx` | 核心运行时 | `0.28.1` | **BSD-3-Clause** | 异步流式 HTTP 反向代理与 Mock 测试传输层 |
| `pyyaml` | 核心运行时 | `6.0.3` | **MIT** | 配置文件加载与优先级规则原子写回 |
| `psutil` | 核心运行时 | `7.2.1` | **BSD-3-Clause** | 跨平台系统进程枚举 |
| `websockets` | 核心运行时 | `16.1.1` | **BSD-3-Clause** | ComfyUI `/comfyui/ws` WebSocket 透明转发 |
| `pystray` | 可选（`[tray]`） | `0.19.5` | **LGPLv3** | Windows 系统托盘图标与菜单（运行时动态导入，未修改、未随仓打包） |
| `pillow` | 可选（`[tray]`） | `11.0.0` | **MIT-CMU** | 动态生成托盘状态圆点图标 |
| `pytest` | 开发（`[dev]`） | `9.1.1` | **MIT** | 自动化单元测试框架 |

> **LGPLv3 合规说明**：`pystray` 仅作为可选依赖声明在 `[project.optional-dependencies].tray` 中，通过 `try: import pystray` 动态调用，未修改其源码且不随本仓库分发。如你的分发场景需要纯宽松协议（MIT/BSD），只需不安装 `[tray]` 可选组并使用 `--no-tray` 启动即可。

---

## 四、外部可选对接引擎（均未随仓分发）

本项目可按用户本地配置通过 HTTP/CLI 调度任意兼容服务（例如 `llama.cpp` / `llama-server`、`ComfyUI`、`LM Studio`、`Basalt` 或其他 OpenAI / Anthropic / FastAPI 兼容本地推理与生成服务）。这些引擎均由用户自行安装并遵循各自原本的开源协议或软件条款，本项目不随仓包含其代码或权重文件。

---

## 五、本项目许可证

本项目自身源码采用 **[MIT License](../LICENSE)** 发布。
