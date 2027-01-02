"""发布物卫生检查与市场发布包打包工具：仓库和归档里不能混入本地垃圾或非运行文件。

审核报告 L13：2.5.0 的发布包 615 个文件里夹着 211 个 .pyc（5 个 __pycache__），
还有 data/cmd_config.json。这个脚本把「发出去的目录与 ZIP 必须干净且满足市场预算」
变成可执行检查：CI 在打包前跑一次，tests/test_release_hygiene.py 也直接调它。

用法：
    python scripts/check_release.py --repo .
    python scripts/check_release.py --repo . --check-archive
    python scripts/check_release.py --repo . --build-zip dist/plugin.zip
    python scripts/check_release.py --check-zip dist/plugin.zip

发现违规：逐行列出相对仓库根的路径或预算超限项，exit 1；干净则 exit 0。
默认只读扫描，不删除、不修改任何文件；仅在传入 --build-zip 时写入目标 ZIP。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any


# 这些目录本身就不该出现在发布包里。遇到即报，且不再深入（避免逐个文件刷屏）。
DENY_DIRS = (
    "__pycache__",
    "data",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".venv",
    "node_modules",
)

# 归档 ZIP（市场发布包）额外禁止出现开发期目录与版本库目录。
ARCHIVE_DENY_DIRS = DENY_DIRS + (
    "tests",
    "benchmarks",
    "tools",
    ".github",
    ".git",
    ".hg",
    ".svn",
)

# 归档 ZIP 禁止出现的相对路径前缀（离线评测快照等非运行内容）。
ARCHIVE_DENY_PREFIXES = (
    "docs/evaluations/",
)

# 发布归档中必须保留的运行时核心入口、前端面板、内置技能、MCP 入口与契约 Schema。
ARCHIVE_REQUIRED_FILES = (
    "__init__.py",
    "main.py",
    "metadata.yaml",
    "logo.png",
    "_conf_schema.json",
    "page_api.py",
    "requirements.txt",
    "scripts/__init__.py",
    "scripts/memory_mcp_server.py",
    "skills/memory-steward/SKILL.md",
    "pages/记忆面板/index.html",
    "docs/contracts/event-query/v1/schemas/request.schema.json",
    "docs/contracts/query-session/v1/schemas/request.schema.json",
    "docs/contracts/query-session/v2/schemas/request.schema.json",
    "docs/contracts/query-session/v3/schemas/request.schema.json",
    "docs/contracts/source-query/v1/schemas/request.schema.json",
    "docs/contracts/source-query/v2/schemas/request.schema.json",
)

# 默认发布包预算：远低于 AstrBot 官方市场 1200 文件 / 16 MB 上限，给运行时 .pyc 留足余量。
DEFAULT_MAX_ARCHIVE_FILES = 400
DEFAULT_MAX_ARCHIVE_ZIP_MB = 15.0
DEFAULT_ARCHIVE_PREFIX = "astrbot_plugin_memory_companion/"

# 顶层真实子目录白名单：用于区分「裸根 ZIP」和「含单一顶层包目录的 GitHub 风格 ZIP」。
_KNOWN_ROOT_SUBDIRS = frozenset(
    {"core", "docs", "pages", "scripts", "skills", "tests", "benchmarks", "tools"}
)

# 这些目录只跳过，不报：版本库与虚拟环境是本地基础设施，不是发布内容。
SKIP_DIRS = (".git", ".hg", ".svn")

# 后缀黑名单：编译产物、补丁残留、本地数据库。
DENY_SUFFIXES = (
    ".pyc",
    ".pyo",
    ".orig",
    ".rej",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".db-wal",
    ".db-shm",
    ".db-journal",
)


def find_violations(root: Path) -> list[str]:
    """返回相对 root 的违规路径（目录以 / 结尾），已排序。"""
    violations: list[str] = []
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        current = Path(dirpath)
        kept: list[str] = []
        for name in sorted(dirnames):
            if name in SKIP_DIRS:
                continue
            child = current / name
            if name in DENY_DIRS:
                rel = child.relative_to(root).as_posix()
                violations.append(rel + "/")
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            if name.lower().endswith(DENY_SUFFIXES):
                violations.append((current / name).relative_to(root).as_posix())
    return sorted(violations)


def _strip_single_archive_root(paths: list[str]) -> list[str]:
    """若 ZIP 所有条目共享同一个封装顶层目录（如 repo-main/），剥离该前缀便于统一校验。"""
    if not paths:
        return []
    top_segments = {p.split("/", 1)[0] for p in paths if "/" in p}
    has_root_file = any("/" not in p for p in paths)
    if not has_root_file and len(top_segments) == 1:
        only_root = next(iter(top_segments))
        if only_root not in _KNOWN_ROOT_SUBDIRS:
            prefix = only_root + "/"
            return [p[len(prefix):] for p in paths if p.startswith(prefix) and len(p) > len(prefix)]
    return paths


def inspect_zip_archive(
    zip_path: Path,
    *,
    max_files: int = DEFAULT_MAX_ARCHIVE_FILES,
    max_zip_mb: float = DEFAULT_MAX_ARCHIVE_ZIP_MB,
    required_files: tuple[str, ...] = ARCHIVE_REQUIRED_FILES,
) -> dict[str, Any]:
    """检查发布 ZIP 的文件清单、运行必需文件、文件数上限与压缩包体积。"""
    zip_path = Path(zip_path).resolve()
    zip_size_bytes = zip_path.stat().st_size
    zip_size_mb = zip_size_bytes / (1024 * 1024)

    with zipfile.ZipFile(zip_path, "r") as zf:
        raw_files = [
            info.filename.replace("\\", "/")
            for info in zf.infolist()
            if not info.is_dir() and not info.filename.endswith("/")
        ]

    rel_files = sorted(_strip_single_archive_root(raw_files))
    rel_set = set(rel_files)

    violations: set[str] = set()
    deny_dir_set = set(ARCHIVE_DENY_DIRS)
    for rel in rel_files:
        parts = rel.split("/")
        matched_dir = next((idx for idx, part in enumerate(parts[:-1]) if part in deny_dir_set), None)
        if matched_dir is not None:
            violations.add("/".join(parts[: matched_dir + 1]) + "/")
            continue
        matched_prefix = next((pref for pref in ARCHIVE_DENY_PREFIXES if rel.startswith(pref)), None)
        if matched_prefix is not None:
            violations.add(matched_prefix)
            continue
        if rel.lower().endswith(DENY_SUFFIXES):
            violations.add(rel)

    missing_required = sorted(req for req in required_files if req not in rel_set)
    budget_errors: list[str] = []
    if max_files > 0 and len(rel_files) > max_files:
        budget_errors.append(f"归档文件数 {len(rel_files)} 超过上限 {max_files}")
    if max_zip_mb > 0 and zip_size_mb > max_zip_mb:
        budget_errors.append(f"归档体积 {zip_size_mb:.2f} MB 超过上限 {max_zip_mb:.2f} MB")

    return {
        "ok": not violations and not missing_required and not budget_errors,
        "file_count": len(rel_files),
        "zip_size_bytes": zip_size_bytes,
        "zip_size_mb": round(zip_size_mb, 3),
        "files": rel_files,
        "violations": sorted(violations),
        "missing_required": missing_required,
        "budget_errors": budget_errors,
    }


def build_git_archive_zip(
    repo: Path,
    output_zip: Path,
    *,
    ref: str = "HEAD",
    prefix: str = DEFAULT_ARCHIVE_PREFIX,
    worktree_attributes: bool = True,
) -> Path:
    """基于 git archive 生成干净的发布 ZIP（自动遵循 .gitattributes export-ignore）。"""
    repo = Path(repo).resolve()
    output_zip = Path(output_zip).resolve()
    output_zip.parent.mkdir(parents=True, exist_ok=True)

    normalized_prefix = prefix.strip("/")
    cmd = ["git", "-C", str(repo), "archive", "--format=zip"]
    if worktree_attributes and ref == "HEAD" and (repo / ".gitattributes").is_file():
        cmd.append("--worktree-attributes")
    if normalized_prefix:
        cmd.append(f"--prefix={normalized_prefix}/")
    cmd.extend(["-o", str(output_zip), ref])

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"git archive 执行失败（exit {result.returncode}）：{detail}")
    return output_zip


def _print_archive_report(report: dict[str, Any], *, max_files: int, max_zip_mb: float, target_label: str) -> int:
    if report["ok"]:
        print(
            f"发布归档检查通过（{target_label}）："
            f"文件数={report['file_count']}/{max_files}，"
            f"ZIP={report['zip_size_mb']:.2f} MB/{max_zip_mb:.2f} MB，"
            f"必需运行文件完整且无开发/本地残留。"
        )
        return 0

    print(
        f"发布归档检查失败（{target_label}）："
        f"文件数={report['file_count']}/{max_files}，"
        f"ZIP={report['zip_size_mb']:.2f} MB/{max_zip_mb:.2f} MB"
    )
    for err in report["budget_errors"]:
        print(f"  [预算超限] {err}")
    for item in report["violations"]:
        print(f"  [禁止条目] {item}")
    for item in report["missing_required"]:
        print(f"  [缺失运行文件] {item}")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查发布目录是否混入本地残留，或验证/生成干净的发布 ZIP")
    parser.add_argument("--repo", default=".", help="要扫描的仓库根目录，默认当前目录")
    parser.add_argument("--check-archive", action="store_true", help="通过 git archive 检查发布归档的文件数、体积与必需运行文件")
    parser.add_argument("--check-zip", default="", help="直接检查一个已有的发布 ZIP 文件")
    parser.add_argument("--build-zip", default="", help="基于 git archive 输出干净的市场发布 ZIP，并在写出后校验")
    parser.add_argument("--ref", default="HEAD", help="git archive 使用的分支/提交/标签引用，默认 HEAD")
    parser.add_argument("--prefix", default=DEFAULT_ARCHIVE_PREFIX, help="打包 ZIP 的顶层目录前缀（传空串表示平铺）")
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_ARCHIVE_FILES, help="发布归档允许的最大文件数")
    parser.add_argument("--max-zip-mb", type=float, default=DEFAULT_MAX_ARCHIVE_ZIP_MB, help="发布归档允许的最大压缩包体积（MB）")
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass

    if args.check_zip:
        zip_path = Path(args.check_zip)
        if not zip_path.is_file():
            print(f"ZIP 文件不存在：{zip_path}")
            return 2
        report = inspect_zip_archive(zip_path, max_files=args.max_files, max_zip_mb=args.max_zip_mb)
        return _print_archive_report(
            report,
            max_files=args.max_files,
            max_zip_mb=args.max_zip_mb,
            target_label=str(zip_path),
        )

    root = Path(args.repo)
    if not root.is_dir():
        print(f"扫描目录不存在或不是目录：{root}")
        return 2

    if args.build_zip:
        output_zip = Path(args.build_zip)
        try:
            build_git_archive_zip(root, output_zip, ref=args.ref, prefix=args.prefix)
        except RuntimeError as exc:
            print(str(exc))
            return 2
        report = inspect_zip_archive(output_zip, max_files=args.max_files, max_zip_mb=args.max_zip_mb)
        code = _print_archive_report(
            report,
            max_files=args.max_files,
            max_zip_mb=args.max_zip_mb,
            target_label=str(output_zip),
        )
        if code != 0 and output_zip.exists():
            output_zip.unlink()
        return code

    if args.check_archive:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_zip = Path(tmp) / "release-check.zip"
            try:
                build_git_archive_zip(root, tmp_zip, ref=args.ref, prefix=args.prefix)
            except RuntimeError as exc:
                print(str(exc))
                return 2
            report = inspect_zip_archive(tmp_zip, max_files=args.max_files, max_zip_mb=args.max_zip_mb)
            return _print_archive_report(
                report,
                max_files=args.max_files,
                max_zip_mb=args.max_zip_mb,
                target_label=f"git archive {args.ref}",
            )

    violations = find_violations(root)
    if not violations:
        print("发布物卫生检查通过：未发现 __pycache__、.pyc、data/ 等本地残留。")
        return 0

    print(f"发布物卫生检查失败：发现 {len(violations)} 处本地残留，不应进入发布包：")
    for item in violations:
        print(f"  {item}")
    print("清理后可重跑：python scripts/check_release.py --repo .")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())