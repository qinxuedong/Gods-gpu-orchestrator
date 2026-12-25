# Gods GPU Orchestrator

面向 **任意单卡 GPU / 本地异构计算工作站** 的通用资源调度、多级优先级排队与显存仲裁平台。

当你在一张显卡（无论消费级还是工作站级，任何显存容量）上同时运行多种负载时，它可以充当统一入口，避免显存互抢、OOM 崩溃和任务丢失：

- **多客户端 / Agent LLM 调用**：OpenAI / Anthropic 兼容协议（`/v1/chat/completions`、`/v1/messages`、`/v1/responses`、`/v1/embeddings`）
- **生成式创意服务**：ComfyUI（防 WebSocket 假忙 + workflow 持久化与抢占后自动重提交）、语音合成（`/v1/audio/speech`）、音乐生成及任意 HTTP 服务
- **原生高优桌面负载**：Steam / 独立游戏、专业 3D / 影视后期软件与本地微调训练任务（P0 独占保护或秒级硬抢占）

---

## 核心特性

1. **成熟显存编排底座 + 轻量级优先网关**
   - 底层接入 [`llama-swap`](https://github.com/mostlygeek/llama-swap) 的 `capacity` 显存预算池与 `/comfyui/` 防假忙路由，按实际显存预算决定模型共存或互斥驱逐。
   - 上层 `gpu-gate`（FastAPI）提供统一入口（默认 `:9000`）、多级优先队列、硬抢占仲裁与 SQLite 轻持久化。
2. **P0 硬抢占与任务不丢单恢复**
   - 自动扫描 Steam 游戏库、监测专业软件（支持「启动即抢占」与「进程 + 显存阈值触发」双模式）以及未知高显存进程兜底。
   - 支持 **Windows WDDM 进程级显存采集**（直接调用原生 `pdh.dll`，毫秒级零子进程开销）。
   - 被打断任务自动重入队头：非流式请求无损重放；SSE 流式请求在挂起期发送 `15s` 心跳保活并在空闲后断点续写；ComfyUI 异步 workflow 落盘并在空闲后自动重提交。
3. **动态优先级与场景预设**
   - 支持按 `X-Agent-Id`、API Key 映射或 `User-Agent` 识别调用方身份。
   - 可在 Web 面板或管理 API 实时调整各客户端权重、一键切换场景预设（如“编码优先 / 生图优先”），并对排队中的单个任务执行 **置顶插队 / 升降级 / 暂停 / 恢复 / 取消**。
4. **全中文实时控制台与系统托盘**
   - 零前端构建、零外部 CDN，直接聚合 `llama-swap` 的统计、明细与硬件采样接口。
   - **「实时调度」**：GPU 多卡 5 列 sparkline 监控、CPU 逐核热力矩阵与平均/最忙双折线、内存面积图、网络双向速率图、队列与规则实时管理。
   - **「用量与性能统计」**：Token 用量趋势、缓存命中率、模型占比环形图、活跃热力图、请求明细表与硬件规格摘要。

---

## 快速开始（一条命令自动就绪）

### 1. 一键初始化（依赖 + 随仓底座 + 配置模板）

- **Windows（PowerShell）**：
  ```powershell
  .\scripts\bootstrap.ps1
  ```
- **Linux / macOS**：
  ```bash
  bash scripts/bootstrap.sh
  ```

`bootstrap` 脚本会自动完成三件事：
1. 使用仓库锁文件 [`uv.lock`](uv.lock) 安装 Python 依赖（优先 `uv sync`，无 `uv` 自动回退 `pip`）；
2. 自动从 **本仓库同源 GitHub Releases（`v0.2.0`）** 拉取随仓分发的 `llama-swap v286`（MIT，附 SHA256 严格校验与完整版权声明 [THIRD_PARTY_NOTICES/llama-swap-LICENSE.md](THIRD_PARTY_NOTICES/llama-swap-LICENSE.md)）；若当前平台包未挂载则自动回退上游官方 Release；
3. 自动从 `configs/*.example.yaml` 初始化 `.local/configs/llama-swap.yaml` 与 `.local/configs/gpu-gate.yaml`。

按你的本机 GPU 显存容量、模型路径、客户端优先级和 P0 抢占名单编辑 `.local\configs\*.yaml`。

> **隐私隔离约定**：本机私有配置、本机文档、启动包装脚本、密钥文件与运行日志请统一放在 `.local/` 或 `logs/` 下；启动脚本会自动优先加载 `.local/configs/`。

### 2. 一键启停与可选开机自启（Windows）

若尚未执行过 `bootstrap`，直接运行 `start-all.ps1` 时也会自动检测并拉取缺失的 `llama-swap` 底座。

```powershell
# 启动完整栈（llama-swap :9001 + gpu-gate 全中文控制台 :9000 + 系统托盘）
.\scripts\start-all.ps1

# 停止全部服务
.\scripts\stop-all.ps1

# 注册 / 卸载登录自启计划任务
.\scripts\register-autostart.ps1
.\scripts\unregister-autostart.ps1
```

打开浏览器访问 `http://127.0.0.1:9000/` 即可使用全中文管理与统计控制台。

### 4. LM Studio 无损协同（可选）

`scripts/lms_holder.py` 可在不关闭 LM Studio 桌面端的前提下，将模型加载/卸载纳入 `llama-swap` 显存池（自动查找 `PATH` 中的 `lms`，也可通过 `--lms-exe` 或 `LMS_EXE` 环境变量指定）。

---

## 目录结构

```text
Gods-gpu-orchestrator/
├── configs/
│   ├── gpu-gate.example.yaml      # gpu-gate 通用配置模板
│   └── llama-swap.example.yaml    # llama-swap 通用配置模板
├── src/gpu_gate/
│   ├── main.py                    # FastAPI 入口与管理 API
│   ├── config.py                  # 配置加载与动态优先级原子落盘
│   ├── scheduler.py               # 多级优先队列与任务级干预
│   ├── proxy.py                   # 代理、SSE 心跳续写与 ComfyUI 重提交
│   ├── watcher.py                 # P0 硬抢占仲裁器与冷却状态机
│   ├── gpu_monitor.py             # nvidia-smi / Windows PDH 显存采集与游戏扫描
│   ├── backends.py                # 并发快卸控制器
│   ├── telemetry.py               # llama-swap 统计、性能与硬件聚合
│   ├── store.py                   # SQLite 任务与审计事件持久化
│   ├── tray.py                    # Windows 系统托盘控制
│   └── static/index.html          # 零构建全中文监控与调度控制台
├── scripts/
│   ├── check_repo_hygiene.py      # CI 仓内隐私与敏感信息拦截门禁
│   ├── lms_holder.py              # LM Studio 按需托管代理
│   └── *.ps1                      # 通用启停与登录自启脚本
├── tests/                         # 自动化单元测试与端到端 Mock 测试
├── .github/workflows/ci.yml       # PR / main 自动 CI 门禁
├── CONTRIBUTING.md                # 建票分支与合并流程规范
└── .local/                        # 仅本地保留（已忽略，绝不提交）
```

---

## 上游关系与开源协议

- 本项目以 [`mostlygeek/llama-swap`](https://github.com/mostlygeek/llama-swap)（**MIT**）作为底层显存编排底座，**零源码修改、进程级 HTTP 集成**；完整关系说明、第三方依赖协议（含可选 `LGPLv3` 组件）与原创边界见 [docs/ARCHITECTURE_AND_LICENSES.md](docs/ARCHITECTURE_AND_LICENSES.md)。

## 质量保障与协作流程

仓库启用了 `main` 分支保护与自动 CI 门禁，所有改动需遵循 **「建 Issue → 切分支 → 提交 PR → 通过 CI → 合并 `main`」** 流程，详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

本地运行全部检查：

```bash
python scripts/check_repo_hygiene.py
python -m pytest -v
```

## License

[MIT](LICENSE)
