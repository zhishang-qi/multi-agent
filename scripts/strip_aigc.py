#!/usr/bin/env python3
"""剥离开源工具链自动附加的 AIGC 水印。

两种用法：
    python3 scripts/strip_aigc.py <文件...>      # 直接清理指定文件
    python3 scripts/strip_aigc.py --staged       # 清理 git 暂存区中的文本文件

水印有两种形态：
1. 文件开头的 YAML front matter（含 AIGC / ProduceID / ReservedCode 等字段）
2. 文末一行「*（内容由AI生成，仅供参考）*」

只处理纯文本类扩展名——JSON/YAML 这类结构化文件被塞入 front matter 会破坏语法。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

# 会被附加水印的文本类文件
TARGET_SUFFIXES = {".md", ".markdown", ".txt", ".rst", ".adoc"}

# front matter 块内出现任一关键词即判定为 AIGC 水印
FRONT_MATTER_KEYS = ("AIGC:", "ProduceID", "PropagateID", "ReservedCode", "ContentProducer")

# 文末声明关键词
TAIL_MARKERS = ("内容由AI生成", "内容由 AI 生成")


def strip_text(text: str) -> tuple[str, bool]:
    """返回 (清理后文本, 是否有改动)。"""
    lines = text.splitlines()
    changed = False

    # 1. 开头 AIGC front matter
    if lines and lines[0].strip() == "---":
        end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
        if end is not None and any(
            key in line for line in lines[1:end] for key in FRONT_MATTER_KEYS
        ):
            lines = lines[end + 1 :]
            changed = True

    # 2. 文末生成声明
    kept = [line for line in lines if not any(m in line for m in TAIL_MARKERS)]
    if len(kept) != len(lines):
        lines = kept
        changed = True

    # 3. 首尾空行规整
    while lines and not lines[0].strip():
        lines.pop(0)
        changed = True
    while lines and not lines[-1].strip():
        lines.pop()
        changed = True

    if not lines:
        return "", changed
    return "\n".join(lines) + "\n", changed


def strip_file(path: Path) -> bool:
    if path.suffix.lower() not in TARGET_SUFFIXES or not path.is_file():
        return False
    try:
        raw = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return False
    cleaned, changed = strip_text(raw)
    if changed and cleaned != raw:
        path.write_text(cleaned, encoding="utf-8")
        return True
    return False


def staged_files() -> list[Path]:
    """取暂存区中新增/修改的文件（-z 避免中文路径被转义）。"""
    out = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM", "-z"],
        capture_output=True,
        check=True,
    ).stdout
    return [Path(p.decode("utf-8")) for p in out.split(b"\0") if p]


def expand(paths: list[Path]) -> list[Path]:
    """目录递归展开，文件原样保留。"""
    out: list[Path] = []
    for p in paths:
        if p.is_dir():
            out.extend(sorted(x for x in p.rglob("*") if x.is_file()))
        else:
            out.append(p)
    return out


def main(argv: list[str]) -> int:
    if "--staged" in argv:
        files = staged_files()
    else:
        files = expand([Path(a) for a in argv if not a.startswith("--")])

    touched: list[str] = []
    for f in files:
        if strip_file(f):
            touched.append(str(f))

    if touched:
        if "--staged" in argv:
            subprocess.run(["git", "add", "--"] + touched, check=True)
        print(f"[strip_aigc] 已清理 {len(touched)} 个文件:")
        for t in touched:
            print(f"  - {t}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
