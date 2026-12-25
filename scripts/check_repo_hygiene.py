"""CI 与本地预检门禁：拦截私有文档、本机路径、内网 IP 与疑似密钥进入公开仓库。"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# 严禁被 git 跟踪的路径前缀或精确文件名
FORBIDDEN_PREFIXES = (
    ".local/",
    "logs/",
    "data/",
    "bin/",
)

FORBIDDEN_EXACT = {
    "docs/SOFTWARE_INVENTORY.md",
    "docs/IMPLEMENTATION_PLAN.md",
    "docs/CLIENT_INTEGRATION.md",
    "configs/gpu-gate.yaml",
    "configs/llama-swap.yaml",
    "apikey.txt",
}

FORBIDDEN_NAME_RE = re.compile(
    r"(\.local\.ya?ml$|\.sqlite($|-)|\.db$|\.env($|\.)|apikey\.txt$)",
    re.IGNORECASE,
)

# 严禁出现在已跟踪文本文件中的敏感/本机模式
CONTENT_RULES: list[tuple[str, re.Pattern[str], set[str]]] = [
    ("Windows 真实用户目录路径", re.compile(r"[A-Za-z]:[/\\]Users[/\\](?!<)[A-Za-z0-9._-]+", re.IGNORECASE), set()),
    ("私人盘符绝对路径 (D/E/F)", re.compile(r"(?<![A-Za-z])[D-F]:[/\\][^\s\"'`)}\]]+", re.IGNORECASE), set()),
    ("私有局域网 IP (192.168.x.x)", re.compile(r"\b192\.168\.\d{1,3}\.\d{1,3}\b"), set()),
    ("Tailscale / CGNAT IP", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"), set()),
    ("疑似 API Key (sk-...)", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), set()),
    ("疑似 GitHub Token", re.compile(r"\bgh[opusr]_[A-Za-z0-9]{20,}\b"), set()),
    ("疑似 Google API Key", re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"), set()),
    ("本机敏感文件名 apikey.txt", re.compile(r"apikey\.txt", re.IGNORECASE), {".gitignore"}),
    ("本机私有配置引用", re.compile(r"basalt_config|SP Football Life|ComfyUI-Easy|ACE-Music-V1-Flash|VoiceboxModels", re.IGNORECASE), set()),
    ("特定个人用户名痕迹", re.compile(r"qinxuedong", re.IGNORECASE), {
        "LICENSE",
        "README.md",
        "CONTRIBUTING.md",
        "scripts/install-llama-swap.ps1",
        "scripts/install-llama-swap.sh",
    }),
]

SELF_PATH = "scripts/check_repo_hygiene.py"


def tracked_files() -> list[str]:
    out = subprocess.check_output(["git", "ls-files", "-z"], cwd=REPO_ROOT)
    return [p for p in out.decode("utf-8", errors="ignore").split("\0") if p]


def main() -> int:
    errors: list[str] = []
    files = tracked_files()

    for rel in files:
        norm = rel.replace("\\", "/")
        if norm.startswith(FORBIDDEN_PREFIXES) or norm in FORBIDDEN_EXACT or FORBIDDEN_NAME_RE.search(norm):
            errors.append(f"[禁止入仓路径] {norm}")
            continue

        if norm == SELF_PATH:
            continue

        fp = REPO_ROOT / norm
        if not fp.is_file():
            continue
        try:
            text = fp.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue

        for lineno, line in enumerate(text.splitlines(), start=1):
            for label, pattern, allow_files in CONTENT_RULES:
                if norm in allow_files:
                    continue
                if pattern.search(line):
                    errors.append(f"[{label}] {norm}:{lineno} -> {line.strip()[:120]}")

    if errors:
        print("仓库卫生检查未通过（发现疑似私有/敏感内容）：", file=sys.stderr)
        for e in errors:
            print("  " + e, file=sys.stderr)
        return 1

    print(f"OK: 已检查 {len(files)} 个跟踪文件，未发现私有/敏感内容。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
