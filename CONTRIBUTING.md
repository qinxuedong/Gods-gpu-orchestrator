# 协作与变更流程规范

本仓库 `main` 分支已开启推送保护（禁止直接推送、禁止强推、禁止删除）。所有功能修改、缺陷修复与文档调整请严格按以下流程推进：

1. **建票（Issue）**：在 GitHub 新建 Issue 描述背景、改动范围与验收标准。
2. **切分支**：从最新 `main` 拉出独立分支，命名建议：
   - `feat/<issue-id>-<short-name>`
   - `fix/<issue-id>-<short-name>`
   - `docs/<issue-id>-<short-name>`
   - `chore/<issue-id>-<short-name>`
3. **本地自检**：提交前务必运行全部门禁检查：
   ```bash
   python scripts/check_repo_hygiene.py
   python -m pytest -v
   ```
4. **提交 Pull Request**：PR 描述中关联对应 Issue（例如 `Closes #12`）。
5. **通过 CI 门禁后合并**：以下检查全部绿灯后方可合并至 `main`：
   - `Repo Hygiene`（拦截 `.local/`、本机私有路径、IP、密钥与私有文档进仓）
   - `Tests`（单元测试与 Mock 端到端测试）
   - `Syntax Check`（Python 编译检查与看板内联 JS 语法检查）

## 绝对不要提交的内容

- `.local/` 下的任何本机配置、本机软件清册、实施记录与私有脚本
- API Key、Token、内网/VPN IP、真实用户目录路径或私人盘符绝对路径
- 运行时数据库（`*.sqlite*`）、日志文件（`logs/`）与二进制分发包（`bin/`）
