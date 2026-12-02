"""把仓库里的 Skill 目录幂等同步到各宿主的本地安装目录。

合并 PR 后 `~/.gemini/config/skills/paper-search-plus/` 不会自动更新，Agent 继续跑
旧版 `workflow.py`。本脚本按内容哈希增量复制，写入 `SKILL_BUILD.json` 构建戳，并可用
`--check` 报告安装目录是否落后于仓库。

用法：
    python -X utf8 scripts/sync_skill.py                 # 同步到默认的两个宿主目录
    python -X utf8 scripts/sync_skill.py --check         # 只检查，落后时返回码 1
    python -X utf8 scripts/sync_skill.py --target DIR    # 同步到指定目录（可重复）
    python -X utf8 scripts/sync_skill.py --clean         # 删除目标里源目录已不存在的文件
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "skills" / "paper-search-plus"
MANIFEST = "SKILL_BUILD.json"
SKIP_DIRS = {"__pycache__", ".git", ".pytest_cache"}
SKIP_SUFFIXES = {".pyc", ".pyo"}


def default_targets() -> list[Path]:
    home = Path.home()
    return [home / ".gemini" / "config" / "skills" / "paper-search-plus",
            home / ".dsh" / "skills" / "paper-search-plus",
            home / ".codex" / "skills" / "paper-search-plus"]


def source_files() -> dict[str, Path]:
    files: dict[str, Path] = {}
    for path in SOURCE.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(SOURCE)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if path.suffix in SKIP_SUFFIXES or rel.name == MANIFEST:
            continue
        files[rel.as_posix()] = path
    return files


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git_commit() -> str:
    try:
        return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=15).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def build_manifest(files: dict[str, Path]) -> dict:
    return {
        "version": 1,
        "source": SOURCE.as_posix(),
        "source_commit": git_commit(),
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "files": {rel: digest(path) for rel, path in sorted(files.items())},
    }


def sync(target: Path, files: dict[str, Path], manifest: dict, *, clean: bool) -> dict:
    target.mkdir(parents=True, exist_ok=True)
    copied, skipped = [], []
    for rel, source in sorted(files.items()):
        destination = target / rel
        if destination.is_file() and digest(destination) == manifest["files"][rel]:
            skipped.append(rel)
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        copied.append(rel)
    removed = []
    if clean:
        keep = set(files)
        for path in sorted(target.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(target).as_posix()
            if rel == MANIFEST or any(part in SKIP_DIRS for part in Path(rel).parts):
                continue
            if rel not in keep:
                path.unlink()
                removed.append(rel)
    (target / MANIFEST).write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                   encoding="utf-8")
    return {"target": str(target), "copied": len(copied), "unchanged": len(skipped),
            "removed": len(removed), "copied_files": copied[:20], "removed_files": removed[:20]}


def check(target: Path, files: dict[str, Path], manifest: dict) -> dict:
    manifest_path = target / MANIFEST
    if not manifest_path.is_file():
        return {"target": str(target), "status": "missing_manifest",
                "message": "安装目录缺少 SKILL_BUILD.json，请运行 scripts/sync_skill.py"}
    try:
        recorded = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"target": str(target), "status": "invalid_manifest"}
    drift = []
    for rel, source in sorted(files.items()):
        destination = target / rel
        if not destination.is_file():
            drift.append({"file": rel, "state": "missing"})
        elif digest(destination) != digest(source):
            drift.append({"file": rel, "state": "stale"})
    return {
        "target": str(target),
        "status": "outdated" if drift else "current",
        "installed_commit": recorded.get("source_commit"),
        "built_at": recorded.get("built_at"),
        "drift": drift[:20],
        "drift_count": len(drift),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", action="append", type=Path,
                        help="安装目录（可重复）；省略时使用默认的三个宿主目录")
    parser.add_argument("--check", action="store_true", help="只检查，不写入；落后时返回码 1")
    parser.add_argument("--clean", action="store_true", help="删除目标中源目录已不存在的文件")
    parser.add_argument("--all", action="store_true", help="同时同步到默认目录（即使给了 --target）")
    args = parser.parse_args()

    files = source_files()
    manifest = build_manifest(files)
    targets = [path.expanduser() for path in (args.target or default_targets())]
    if args.all and args.target:
        targets.extend(default_targets())
    results = []
    for target in dict.fromkeys(targets):
        if target.resolve() == SOURCE.resolve():
            results.append({"target": str(target), "status": "source_is_target"})
            continue
        if args.check:
            results.append(check(target, files, manifest))
        else:
            results.append(sync(target, files, manifest, clean=args.clean))
    print(json.dumps({"source_commit": manifest["source_commit"],
                      "files": len(files), "results": results}, ensure_ascii=False, indent=2))
    if args.check and any(result.get("status") in {"outdated", "missing_manifest", "invalid_manifest"}
                          for result in results):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
