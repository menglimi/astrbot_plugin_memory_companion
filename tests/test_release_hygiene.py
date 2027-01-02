"""发布物卫生自证：scripts/check_release.py 必须真的拦得住本地残留。

审核报告 L13：2.5.0 的发布包 615 个文件里混进 211 个 .pyc（5 个 __pycache__）
和 data/cmd_config.json。光有检查脚本不够——这里在临时目录里分别造「干净树」
和「脏树」，断言脚本的退出码、输出与命中路径，防止脚本写坏了还 exit 0 的假绿。

这里只断言临时目录，不拿真实仓库当「必须干净」：跑测试本身会生成
__pycache__ 和 data/，真实仓库的清理由发布流程负责。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_release.py"
GITIGNORE = ROOT / ".gitignore"
GITATTRIBUTES = ROOT / ".gitattributes"


def run_check(repo: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), *extra_args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=120,
    )


def make_clean_tree(root: Path) -> None:
    (root / "core").mkdir()
    (root / "core" / "__init__.py").write_text("", encoding="utf-8")
    (root / "core" / "config.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "main.py").write_text("", encoding="utf-8")
    (root / "requirements.txt").write_text("astrbot>=4.27\n", encoding="utf-8")
    # 版本库目录是本地基础设施，必须静默跳过而不是报违规。
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (root / ".git" / "objects.db").write_text("", encoding="utf-8")


class ReleaseHygieneTests(unittest.TestCase):
    def test_check_release_script_exists(self) -> None:
        self.assertTrue(SCRIPT.is_file(), f"缺少发布物检查脚本：{SCRIPT}")

    def test_clean_tree_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_clean_tree(root)
            result = run_check(root)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn("通过", result.stdout)

    def test_pycache_and_data_directory_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_clean_tree(root)
            cache = root / "core" / "__pycache__"
            cache.mkdir()
            (cache / "config.cpython-312.pyc").write_bytes(b"pyc")
            (root / "data").mkdir()
            (root / "data" / "cmd_config.json").write_text("{}", encoding="utf-8")
            result = run_check(root)
            self.assertEqual(1, result.returncode, result.stdout + result.stderr)
            self.assertIn("core/__pycache__/", result.stdout)
            self.assertIn("data/", result.stdout)

    def test_single_pyc_without_pycache_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_clean_tree(root)
            (root / "stray.pyc").write_bytes(b"pyc")
            result = run_check(root)
            self.assertEqual(1, result.returncode, result.stdout + result.stderr)
            self.assertIn("stray.pyc", result.stdout)

    def test_patch_leftovers_and_local_databases_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_clean_tree(root)
            (root / "core" / "config.py.orig").write_text("", encoding="utf-8")
            (root / "core" / "config.py.rej").write_text("", encoding="utf-8")
            (root / "storage.db").write_bytes(b"db")
            (root / "storage.db-wal").write_bytes(b"wal")
            (root / "storage.db-shm").write_bytes(b"shm")
            result = run_check(root)
            self.assertEqual(1, result.returncode, result.stdout + result.stderr)
            for expected in (
                "core/config.py.orig",
                "core/config.py.rej",
                "storage.db",
                "storage.db-wal",
                "storage.db-shm",
            ):
                self.assertIn(expected, result.stdout)

    def test_gitignore_covers_runtime_artifacts(self) -> None:
        text = GITIGNORE.read_text(encoding="utf-8")
        for pattern in ("__pycache__/", "data/", "*.pyc", "*.db", "*.db-wal", "*.db-shm"):
            self.assertIn(pattern, text, f".gitignore 缺少 {pattern}")

    def test_gitattributes_excludes_non_runtime_and_keeps_mcp_server(self) -> None:
        text = GITATTRIBUTES.read_text(encoding="utf-8")
        for expected in (
            "/tests export-ignore",
            "/docs/evaluations export-ignore",
            "/benchmarks export-ignore",
            "/tools export-ignore",
            "/scripts/* export-ignore",
            "/scripts/memory_mcp_server.py -export-ignore",
        ):
            self.assertIn(expected, text, f".gitattributes 缺少 {expected}")

    def test_repo_git_archive_stays_within_market_budget(self) -> None:
        if not (ROOT / ".git").exists() or shutil.which("git") is None:
            self.skipTest("当前运行环境缺少 .git 或 git 命令，跳过归档自证")
        result = run_check(ROOT, "--check-archive")
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("发布归档检查通过", result.stdout)

    def test_build_zip_produces_clean_archive_and_enforces_max_files(self) -> None:
        if not (ROOT / ".git").exists() or shutil.which("git") is None:
            self.skipTest("当前运行环境缺少 .git 或 git 命令，跳过打包自证")
        with tempfile.TemporaryDirectory() as tmp:
            out_zip = Path(tmp) / "memory_companion_release.zip"
            built = run_check(ROOT, "--build-zip", str(out_zip))
            self.assertEqual(0, built.returncode, built.stdout + built.stderr)
            self.assertTrue(out_zip.is_file(), "未生成目标发布 ZIP")

            with zipfile.ZipFile(out_zip, "r") as zf:
                names = [i.filename for i in zf.infolist() if not i.is_dir()]
            self.assertLessEqual(len(names), 300, f"发布 ZIP 文件数过多：{len(names)}")
            self.assertFalse(any("/tests/" in n or n.startswith("tests/") for n in names))
            self.assertFalse(any("/docs/evaluations/" in n for n in names))
            self.assertFalse(any(n.endswith("scripts/check_release.py") for n in names))
            self.assertTrue(any(n.endswith("scripts/memory_mcp_server.py") for n in names))
            self.assertTrue(any(n.endswith("docs/contracts/query-session/v3/schemas/request.schema.json") for n in names))

            # 收紧上限必须真的拦截并清理不合格 ZIP（防假绿）。
            rejected_zip = Path(tmp) / "too_strict.zip"
            rejected = run_check(ROOT, "--build-zip", str(rejected_zip), "--max-files", "10")
            self.assertEqual(1, rejected.returncode, rejected.stdout + rejected.stderr)
            self.assertIn("预算超限", rejected.stdout)
            self.assertFalse(rejected_zip.exists(), "校验失败的 ZIP 不应残留")

    def test_check_zip_rejects_dirty_or_incomplete_archive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dirty_zip = Path(tmp) / "dirty.zip"
            with zipfile.ZipFile(dirty_zip, "w") as zf:
                zf.writestr("plugin/main.py", "")
                zf.writestr("plugin/tests/test_demo.py", "")
                zf.writestr("plugin/core/__pycache__/a.pyc", b"pyc")
                zf.writestr("plugin/docs/evaluations/bench.json", "{}")
            result = subprocess.run(
                [sys.executable, str(SCRIPT), "--check-zip", str(dirty_zip)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                timeout=120,
            )
            self.assertEqual(1, result.returncode, result.stdout + result.stderr)
            self.assertIn("tests/", result.stdout)
            self.assertIn("core/__pycache__/", result.stdout)
            self.assertIn("docs/evaluations/", result.stdout)
            self.assertIn("缺失运行文件", result.stdout)


if __name__ == "__main__":
    unittest.main()