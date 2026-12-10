#!/usr/bin/env python3
"""把 Claude Code / Codex 的会话记录只增不删地复制到另一块盘或 NAS。

用法：
  python3 archive_sessions.py --dest <备份目录> [--device 名字] [--only claude|codex] [--dry-run]

规则：
  - 备份里没有 → 复制
  - 本地比备份大（会话又写长了）→ 覆盖
  - 本地比备份小 → 不覆盖，记一行（保住更长的那份）
  - 本地删了 → 备份里不动，从不删除
  - 符号链接、目录联接一律跳过，不跟进去

备份落在 <备份目录>/<设备名>/<claude|codex>/... ，多台电脑可以备份到同一处。
退出码：0 = 该到的全到了；1 = 有文件没到或有目录读不了；2 = 参数不对。
只用 Python 标准库（3.8+），Windows / macOS / Linux 通用。

MIT License · CyberCatHead (赛博大猫头) · https://github.com/CyberCatHead
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
import time
from pathlib import Path

HOME = Path.home()

# 白名单：只复制这些目录。~/.codex 根目录下有 auth.json 等登录凭证，绝不能整目录复制。
JOBS = {
    "claude": [HOME / ".claude" / "projects"],
    "codex": [HOME / ".codex" / "sessions", HOME / ".codex" / "archived_sessions"],
}

# 黑名单兜底：就算白名单被改错，这些文件也不复制。
NEVER_COPY = {"auth.json", ".sandbox-secrets", ".credentials.json", "credentials.json"}
SKIP_SUFFIX = (".tmp", ".lock", ".partial")


def is_secret(name: str) -> bool:
    return name in NEVER_COPY or name == ".env" or name.startswith(".env.")


def is_link(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", lambda p: False)  # 3.12+ 才有
    return os.path.islink(path) or isjunction(path)


def inside(child: Path, parent: Path) -> bool:
    return child == parent or parent in child.parents


def plan(job: str, dest_root: Path, errors: list):
    """返回 (待复制列表, 本地比备份短的列表)。待复制项为 (源, 目标, 源大小)。"""
    todo, shorter = [], []
    for src_root in JOBS[job]:
        if not src_root.is_dir() or is_link(str(src_root)):
            continue
        real_root = src_root.resolve()
        for dirpath, dirnames, filenames in os.walk(src_root, onerror=errors.append):
            dirnames[:] = [d for d in dirnames if not is_link(os.path.join(dirpath, d))]
            for name in filenames:
                src = Path(dirpath) / name
                if is_secret(name) or name.endswith(SKIP_SUFFIX) or is_link(str(src)):
                    continue
                try:
                    if not inside(src.resolve(), real_root):
                        continue
                    rel = src.relative_to(src_root.parent)  # 保留 projects/ sessions/ 这一层
                    target = dest_root / job / rel
                    size = src.stat().st_size
                    old = target.stat().st_size if target.exists() else -1
                except OSError as e:  # 扫描途中文件被删、没权限等
                    errors.append(e)
                    continue
                if size > old:
                    todo.append((src, target, size))
                elif size < old:
                    shorter.append(str(rel))
    return todo, shorter


def copy_one(src: Path, target: Path, planned: int) -> bool:
    """先写 .partial，核过大小再改名；不会用更短的文件盖掉备份里更长的那份。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".partial")
    try:
        shutil.copy2(src, tmp)
        old = target.stat().st_size if target.exists() else -1
        if tmp.stat().st_size < max(planned, old + 1):
            tmp.unlink()
            return False
        os.replace(tmp, target)
        return True
    except OSError:
        if tmp.exists():
            tmp.unlink()
        raise


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    ap = argparse.ArgumentParser(description="AI 会话记录只增不删备份")
    ap.add_argument("--dest", required=True, help="备份目录（另一块盘，或已挂载的 NAS 共享目录）")
    ap.add_argument("--device", default=socket.gethostname(), help="设备名，默认主机名")
    ap.add_argument("--only", choices=sorted(JOBS), help="只备份其中一种")
    ap.add_argument("--dry-run", action="store_true", help="只列计划，不复制")
    args = ap.parse_args()

    if not args.device or args.device in (".", "..") or any(c in args.device for c in "/\\:"):
        print(f"设备名不能含路径符号：{args.device}", file=sys.stderr)
        return 2
    dest = Path(args.dest).expanduser().resolve()
    if not dest.is_dir():
        print(f"备份目录不存在：{dest}（NAS 没挂上？）", file=sys.stderr)
        return 2
    dest_root = dest / args.device
    for roots in JOBS.values():
        for r in roots:
            if r.exists() and (inside(dest_root, r.resolve()) or inside(r.resolve(), dest_root)):
                print(f"备份目录和源目录不能互相包含：{r}", file=sys.stderr)
                return 2

    summary = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "device": args.device, "dry_run": args.dry_run}
    failed = 0
    for job in [args.only] if args.only else sorted(JOBS):
        errors: list = []
        todo, shorter = plan(job, dest_root, errors)
        for e in errors:
            print(f"[{job}] 读不了：{e}", file=sys.stderr)
        for rel in shorter:
            print(f"[{job}] 本地比备份短，未覆盖：{rel}")
        print(f"[{job}] 计划复制 {len(todo)} 个文件，共 {sum(s for _, _, s in todo) / 1e6:.1f} MB")
        ok = 0
        if not args.dry_run:
            for src, target, size in todo:
                try:
                    if copy_one(src, target, size):
                        ok += 1
                        continue
                    print(f"[{job}] 复制途中源文件变短，备份未动：{src}", file=sys.stderr)
                except OSError as e:
                    print(f"[{job}] 复制失败：{src}（{e}）", file=sys.stderr)
                failed += 1
        failed += len(errors)
        summary[job] = {"planned": len(todo), "copied": ok, "shorter_kept": len(shorter), "unreadable": len(errors)}

    if not args.dry_run:
        dest_root.mkdir(parents=True, exist_ok=True)
        with open(dest_root / "_archive_log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(summary, ensure_ascii=False) + "\n")
    print(json.dumps(summary, ensure_ascii=False))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
