#!/usr/bin/env python3
"""Zero-Lexicon Ratchet AST CI Gate (stdlib-only, <0.5s).

Audits non-test Python source files and external JSON lexicon files for
hand-written Chinese semantic keyword lists and branching regexes:

  1. Python sequence/set/frozenset literals or ``frozenset(...)``/``set(...)``
     calls containing >= 5 CJK string entries;
  2. Python ``re.compile/search/match/fullmatch/sub/findall`` calls whose
     pattern contains CJK characters and >= 5 ``|``-alternation branches;
  3. External ``*lexicon*.json`` / ``lexicon/*.json`` files containing >= 5
     CJK string entries (closes the JSON-relocation loophole).

Hard A-class guardrails may be explicitly allowlisted via an inline or
preceding comment (within 3 lines above the construct):

    # lexicon-guard: allow(A_SAFETY, reason="Acute crisis and jailbreak redline")

Allowed categories: ``A_SAFETY``, ``A_PROTOCOL``, ``A_CALENDAR``.
A missing/empty ``reason`` or unknown category is treated as a CI failure.

Ratchet Mode (``.lexicon-budget.json``):
  - Fails if total un-allowlisted violations or total entries exceed budget;
  - Fails if any new un-budgeted file introduces violations;
  - Fails if any existing file exceeds its recorded per-file hits/entries;
  - ``--write-budget`` only lowers the ceiling unless ``--init-budget`` is set.

Reusable across companion ecosystem repositories via ``--repo-root`` and
``--exclude``.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

ALLOWED_CATEGORIES = frozenset({"A_SAFETY", "A_PROTOCOL", "A_CALENDAR"})
DEFAULT_EXCLUDES = (
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "tests",
    "test",
    "scripts",
    "benchmarks",
    "tools",
    "pages",
    "docs",
    "dist",
    "build",
)
DEFAULT_MIN_CONTAINER_ITEMS = 5
DEFAULT_MIN_REGEX_BRANCHES = 5
DEFAULT_MIN_DICT_TRANSLATION_ITEMS = 50

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_REGEX_CALL_NAMES = frozenset({"compile", "search", "match", "fullmatch", "sub", "findall", "finditer"})
_GUARD_DIRECTIVE_RE = re.compile(
    r"lexicon-guard\s*:\s*allow\s*\(\s*([^)]*)\s*\)",
    re.IGNORECASE,
)
_GUARD_REASON_RE = re.compile(r'reason\s*=\s*(?:"([^"]+)"|\'([^\']+)\')')


@dataclass(frozen=True)
class LexiconFinding:
    file: str
    line: int
    kind: str  # "container" | "regex" | "json_lexicon"
    name: str
    entries: int
    sample: list[str]
    allow_category: str = ""
    allow_reason: str = ""
    guard_error: str = ""

    @property
    def is_allowlisted(self) -> bool:
        return bool(self.allow_category and self.allow_reason and not self.guard_error)


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text))


def _count_regex_branches(pattern: str) -> int:
    """Count top-level and grouped ``|`` alternation branches accurately."""
    if not pattern:
        return 0
    branches = 1
    in_char_class = False
    escaped = False
    for ch in pattern:
        if escaped:
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == "[" and not in_char_class:
            in_char_class = True
            continue
        if ch == "]" and in_char_class:
            in_char_class = False
            continue
        if ch == "|" and not in_char_class:
            branches += 1
    return branches


def _extract_str_literal(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _extract_str_literal(node.left)
        right = _extract_str_literal(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _extract_cjk_strings_from_container(node: ast.AST) -> list[str]:
    elements: list[ast.AST] | None = None
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        elements = list(node.elts)
    elif isinstance(node, ast.Call):
        func_name = ""
        if isinstance(node.func, ast.Name):
            func_name = node.func.id
        if func_name in {"set", "frozenset", "tuple", "list"} and node.args:
            arg0 = node.args[0]
            if isinstance(arg0, (ast.List, ast.Tuple, ast.Set)):
                elements = list(arg0.elts)
    if elements is None:
        return []
    found: list[str] = []
    for elt in elements:
        text = _extract_str_literal(elt)
        if text is not None and _has_cjk(text):
            found.append(text)
    return found


def _parse_guard_comment(lines: list[str], line_no: int) -> tuple[str, str, str]:
    """Inspect target line and up to 3 preceding comment/blank lines for lexicon-guard."""
    start = max(1, line_no - 3)
    window = lines[start - 1 : line_no]
    for raw_line in reversed(window):
        if "lexicon-guard" not in raw_line:
            continue
        match = _GUARD_DIRECTIVE_RE.search(raw_line)
        if not match:
            return "", "", "malformed lexicon-guard syntax (expected allow(CATEGORY, reason=\"...\"))"
        inside = match.group(1).strip()
        cat_part = inside.split(",", 1)[0].strip().upper()
        reason_match = _GUARD_REASON_RE.search(inside)
        reason = (reason_match.group(1) or reason_match.group(2) or "").strip() if reason_match else ""
        if cat_part not in ALLOWED_CATEGORIES:
            return (
                cat_part,
                reason,
                f"invalid allowlist category '{cat_part}' (allowed: {', '.join(sorted(ALLOWED_CATEGORIES))})",
            )
        if not reason:
            return cat_part, "", "lexicon-guard allow(...) requires a non-empty reason=\"...\""
        return cat_part, reason, ""
    return "", "", ""


def _is_re_call(node: ast.Call) -> str | None:
    if isinstance(node.func, ast.Attribute) and node.func.attr in _REGEX_CALL_NAMES:
        if isinstance(node.func.value, ast.Name) and node.func.value.id == "re":
            return f"re.{node.func.attr}"
    return None


def _assignment_name(node: ast.AST) -> str:
    if isinstance(node, ast.Assign) and node.targets:
        tgt = node.targets[0]
        if isinstance(tgt, ast.Name):
            return tgt.id
        if isinstance(tgt, ast.Attribute):
            return tgt.attr
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    return ""


def scan_python_source(
    source: str,
    rel_path: str,
    *,
    min_container_items: int = DEFAULT_MIN_CONTAINER_ITEMS,
    min_regex_branches: int = DEFAULT_MIN_REGEX_BRANCHES,
    min_dict_items: int = DEFAULT_MIN_DICT_TRANSLATION_ITEMS,
) -> list[LexiconFinding]:
    """Single-pass AST scan of one Python file for CJK lexicon/regex constructs."""
    # Fast mathematical lower-bound skip: without CJK characters, no CJK container/regex can exist.
    if not _CJK_RE.search(source):
        return []
    try:
        tree = ast.parse(source, filename=rel_path)
    except SyntaxError:
        return []
    lines = source.splitlines()
    findings: list[LexiconFinding] = []
    _iter_children = ast.iter_child_nodes
    _assign_types = (ast.Assign, ast.AnnAssign)
    _seq_types = (ast.List, ast.Tuple, ast.Set)
    _scope_types = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)

    def _record_guard(check_line: int, fallback_line: int) -> tuple[str, str, str]:
        cat, reason, err = _parse_guard_comment(lines, check_line)
        if not cat and not err and fallback_line != check_line:
            cat, reason, err = _parse_guard_comment(lines, fallback_line)
        return cat, reason, err

    def _walk(node: ast.AST, active_name: str, active_line: int) -> None:
        if isinstance(node, _assign_types):
            name = _assignment_name(node) or active_name
            line_no = getattr(node, "lineno", active_line)
            value = node.value
            if value is not None:
                _walk(value, name, line_no)
            return

        if isinstance(node, ast.Call):
            re_name = _is_re_call(node)
            if re_name and node.args:
                pat = _extract_str_literal(node.args[0])
                if pat and _has_cjk(pat):
                    branches = _count_regex_branches(pat)
                    if branches >= min_regex_branches:
                        line_no = getattr(node, "lineno", 1)
                        check_line = active_line or line_no
                        cat, reason, err = _record_guard(check_line, line_no)
                        findings.append(
                            LexiconFinding(
                                file=rel_path,
                                line=check_line,
                                kind="regex",
                                name=active_name or re_name,
                                entries=branches,
                                sample=[pat[:80]],
                                allow_category=cat,
                                allow_reason=reason,
                                guard_error=err,
                            )
                        )
                        return

            cjk_items = _extract_cjk_strings_from_container(node)
            if len(cjk_items) >= min_container_items:
                line_no = getattr(node, "lineno", 1)
                check_line = active_line or line_no
                cat, reason, err = _record_guard(check_line, line_no)
                findings.append(
                    LexiconFinding(
                        file=rel_path,
                        line=check_line,
                        kind="container",
                        name=active_name or "<inline>",
                        entries=len(cjk_items),
                        sample=cjk_items[:6],
                        allow_category=cat,
                        allow_reason=reason,
                        guard_error=err,
                    )
                )
                return

            for child in _iter_children(node):
                _walk(child, active_name, active_line)
            return

        if isinstance(node, _seq_types):
            cjk_items = _extract_cjk_strings_from_container(node)
            if len(cjk_items) >= min_container_items:
                line_no = getattr(node, "lineno", 1)
                check_line = active_line or line_no
                cat, reason, err = _record_guard(check_line, line_no)
                findings.append(
                    LexiconFinding(
                        file=rel_path,
                        line=check_line,
                        kind="container",
                        name=active_name or "<inline>",
                        entries=len(cjk_items),
                        sample=cjk_items[:6],
                        allow_category=cat,
                        allow_reason=reason,
                        guard_error=err,
                    )
                )
                return
            for elt in node.elts:
                _walk(elt, active_name, active_line)
            return

        if isinstance(node, ast.Dict):
            cjk_keys: list[str] = []
            cjk_vals: list[str] = []
            for k, v in zip(node.keys, node.values):
                ks = _extract_str_literal(k) if k is not None else None
                vs = _extract_str_literal(v)
                if ks is not None and _has_cjk(ks):
                    cjk_keys.append(ks)
                elif k is not None:
                    _walk(k, active_name, active_line)
                if vs is not None and _has_cjk(vs):
                    cjk_vals.append(vs)
                else:
                    _walk(v, active_name, active_line)
            flagged_items: list[str] = []
            if len(cjk_keys) >= min_container_items:
                flagged_items = cjk_keys
            elif len(cjk_vals) >= min_dict_items:
                flagged_items = cjk_vals
            if flagged_items:
                line_no = getattr(node, "lineno", 1)
                check_line = active_line or line_no
                cat, reason, err = _record_guard(check_line, line_no)
                findings.append(
                    LexiconFinding(
                        file=rel_path,
                        line=check_line,
                        kind="container",
                        name=active_name or "<dict>",
                        entries=len(flagged_items),
                        sample=flagged_items[:6],
                        allow_category=cat,
                        allow_reason=reason,
                        guard_error=err,
                    )
                )
            return

        if isinstance(node, _scope_types):
            for child in _iter_children(node):
                _walk(child, "", 0)
            return
        for child in _iter_children(node):
            _walk(child, active_name, active_line)

    _walk(tree, "", 0)
    findings.sort(key=lambda item: (item.line, item.name, item.kind))
    return findings


def _collect_json_cjk_strings(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        if _has_cjk(obj):
            out.append(obj)
    elif isinstance(obj, list):
        for item in obj:
            _collect_json_cjk_strings(item, out)
    elif isinstance(obj, dict):
        for key, val in obj.items():
            # Skip pure doc/description metadata keys
            if str(key).lower() in {"description", "comment", "note", "_comment"}:
                continue
            if isinstance(key, str) and _has_cjk(key):
                out.append(key)
            _collect_json_cjk_strings(val, out)


def scan_json_lexicon_file(
    path: Path,
    rel_path: str,
    *,
    min_container_items: int = DEFAULT_MIN_CONTAINER_ITEMS,
) -> list[LexiconFinding]:
    """Detect externalized JSON keyword wordlists (anti-relocation guard)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    cjk_items: list[str] = []
    _collect_json_cjk_strings(data, cjk_items)
    if len(cjk_items) >= min_container_items:
        return [
            LexiconFinding(
                file=rel_path,
                line=1,
                kind="json_lexicon",
                name=path.name,
                entries=len(cjk_items),
                sample=cjk_items[:6],
            )
        ]
    return []


def _is_excluded(rel_path: Path, excludes: tuple[str, ...]) -> bool:
    parts = rel_path.parts
    rel_posix = rel_path.as_posix()
    for exc in excludes:
        exc_clean = exc.strip().strip("/")
        if not exc_clean:
            continue
        if exc_clean in parts or rel_posix == exc_clean or rel_posix.startswith(exc_clean + "/"):
            return True
    return False


def scan_repository(
    repo_root: Path,
    *,
    excludes: tuple[str, ...] = DEFAULT_EXCLUDES,
    min_container_items: int = DEFAULT_MIN_CONTAINER_ITEMS,
    min_regex_branches: int = DEFAULT_MIN_REGEX_BRANCHES,
) -> list[LexiconFinding]:
    """Scan all production Python files and external lexicon JSON files in repo_root."""
    root = repo_root.resolve()
    all_findings: list[LexiconFinding] = []
    for dirpath, dirnames, filenames in os.walk(root):
        cur_dir = Path(dirpath)
        rel_dir = cur_dir.relative_to(root)
        # Prune excluded subdirectories before descending (huge speedup on .git/tests/pages)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if not _is_excluded((rel_dir / d) if str(rel_dir) != "." else Path(d), excludes)
        )
        for fname in sorted(filenames):
            rel = (rel_dir / fname) if str(rel_dir) != "." else Path(fname)
            if _is_excluded(rel, excludes):
                continue
            path = cur_dir / fname
            rel_posix = rel.as_posix()
            suffix = path.suffix.lower()
            if suffix == ".py":
                try:
                    source = path.read_text(encoding="utf-8")
                except Exception:
                    continue
                all_findings.extend(
                    scan_python_source(
                        source,
                        rel_posix,
                        min_container_items=min_container_items,
                        min_regex_branches=min_regex_branches,
                    )
                )
            elif suffix == ".json":
                lower_name = fname.lower()
                is_lexicon_json = (
                    "lexicon" in lower_name
                    or "wordlist" in lower_name
                    or "keywords" in lower_name
                    or any(part.lower() == "lexicon" for part in rel.parts[:-1])
                )
                if is_lexicon_json and fname != ".lexicon-budget.json":
                    all_findings.extend(
                        scan_json_lexicon_file(
                            path,
                            rel_posix,
                            min_container_items=min_container_items,
                        )
                    )
    return all_findings


def summarize_findings(findings: list[LexiconFinding]) -> dict[str, Any]:
    violations = [f for f in findings if not f.is_allowlisted]
    allowlisted = [f for f in findings if f.is_allowlisted]
    guard_errors = [f for f in findings if f.guard_error]
    files: dict[str, dict[str, int]] = {}
    for item in violations:
        slot = files.setdefault(item.file, {"hits": 0, "entries": 0})
        slot["hits"] += 1
        slot["entries"] += item.entries
    return {
        "schema_version": 1,
        "max_violations": len(violations),
        "max_total_entries": sum(item.entries for item in violations),
        "allowlisted_hits": len(allowlisted),
        "allowlisted_entries": sum(item.entries for item in allowlisted),
        "guard_errors": len(guard_errors),
        "files": dict(sorted(files.items())),
    }


def evaluate_ratchet(
    summary: dict[str, Any],
    budget: dict[str, Any],
    findings: list[LexiconFinding],
) -> list[str]:
    """Compare live scan summary against ratchet budget; return failure messages."""
    failures: list[str] = []
    for item in findings:
        if item.guard_error:
            failures.append(f"{item.file}:{item.line} ({item.name}): {item.guard_error}")

    budget_hits = int(budget.get("max_violations", 0))
    budget_entries = int(budget.get("max_total_entries", 0))
    cur_hits = int(summary["max_violations"])
    cur_entries = int(summary["max_total_entries"])
    if cur_hits > budget_hits:
        failures.append(f"total violations regressed: {cur_hits} > budget {budget_hits}")
    if cur_entries > budget_entries:
        failures.append(f"total lexicon entries regressed: {cur_entries} > budget {budget_entries}")

    budget_files = budget.get("files") if isinstance(budget.get("files"), dict) else {}
    cur_files = summary.get("files") if isinstance(summary.get("files"), dict) else {}
    for rel_file, cur_stats in cur_files.items():
        if rel_file not in budget_files:
            failures.append(
                f"new un-budgeted lexicon file: {rel_file} "
                f"(hits={cur_stats['hits']}, entries={cur_stats['entries']})"
            )
            continue
        lim = budget_files[rel_file]
        lim_hits = int(lim.get("hits", 0))
        lim_entries = int(lim.get("entries", 0))
        if cur_stats["hits"] > lim_hits:
            failures.append(f"{rel_file}: hits regressed {cur_stats['hits']} > budget {lim_hits}")
        if cur_stats["entries"] > lim_entries:
            failures.append(
                f"{rel_file}: entries regressed {cur_stats['entries']} > budget {lim_entries}"
            )
    return failures


def build_budget_document(summary: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "policy": "Zero-lexicon ratchet ceiling: violations and entries may only decrease over time.",
        "min_container_items": DEFAULT_MIN_CONTAINER_ITEMS,
        "min_regex_branches": DEFAULT_MIN_REGEX_BRANCHES,
        "allowed_categories": sorted(ALLOWED_CATEGORIES),
        "max_violations": summary["max_violations"],
        "max_total_entries": summary["max_total_entries"],
        "files": summary["files"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-Lexicon Ratchet AST CI Gate")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root directory to scan (default: parent of tools/)",
    )
    parser.add_argument(
        "--budget",
        type=Path,
        default=None,
        help="Path to .lexicon-budget.json (default: <repo-root>/.lexicon-budget.json)",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Additional relative directory/file prefix to exclude",
    )
    parser.add_argument(
        "--write-budget",
        action="store_true",
        help="Tighten .lexicon-budget.json to current scan counts (fails if counts increased)",
    )
    parser.add_argument(
        "--init-budget",
        action="store_true",
        help="Initialize or overwrite .lexicon-budget.json with current baseline",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output machine-readable JSON summary",
    )
    args = parser.parse_args(argv)

    t0 = time.perf_counter()
    repo_root = args.repo_root.resolve()
    budget_path = (args.budget or (repo_root / ".lexicon-budget.json")).resolve()
    excludes = tuple(dict.fromkeys((*DEFAULT_EXCLUDES, *args.exclude)))

    findings = scan_repository(repo_root, excludes=excludes)
    summary = summarize_findings(findings)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    guard_failures = [
        f"{f.file}:{f.line} ({f.name}): {f.guard_error}" for f in findings if f.guard_error
    ]

    if args.init_budget:
        if guard_failures:
            print("FAIL: invalid lexicon-guard annotations:", file=sys.stderr)
            for msg in guard_failures:
                print(f"  - {msg}", file=sys.stderr)
            return 1
        doc = build_budget_document(summary)
        budget_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if args.json:
            print(json.dumps({"ok": True, "elapsed_ms": elapsed_ms, "budget": doc}, ensure_ascii=False))
        else:
            print(
                f"Initialized {budget_path.name}: violations={summary['max_violations']}, "
                f"entries={summary['max_total_entries']}, allowlisted={summary['allowlisted_hits']} "
                f"({elapsed_ms} ms)"
            )
        return 0

    if not budget_path.exists():
        print(
            f"FAIL: ratchet budget file not found: {budget_path} (run with --init-budget to create)",
            file=sys.stderr,
        )
        return 1

    budget = json.loads(budget_path.read_text(encoding="utf-8"))
    failures = evaluate_ratchet(summary, budget, findings)

    if args.write_budget:
        if failures:
            print("FAIL: cannot raise ratchet budget; fix regressions first:", file=sys.stderr)
            for msg in failures:
                print(f"  - {msg}", file=sys.stderr)
            return 1
        doc = build_budget_document(summary)
        budget_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if args.json:
            print(json.dumps({"ok": True, "elapsed_ms": elapsed_ms, "budget": doc}, ensure_ascii=False))
        else:
            print(
                f"Tightened {budget_path.name}: violations={summary['max_violations']} "
                f"(<= {budget.get('max_violations')}), entries={summary['max_total_entries']} "
                f"(<= {budget.get('max_total_entries')}) ({elapsed_ms} ms)"
            )
        return 0

    ok = not failures
    if args.json:
        print(
            json.dumps(
                {
                    "ok": ok,
                    "elapsed_ms": elapsed_ms,
                    "summary": summary,
                    "budget": {
                        "max_violations": budget.get("max_violations"),
                        "max_total_entries": budget.get("max_total_entries"),
                    },
                    "failures": failures,
                    "findings": [asdict(f) for f in findings if not f.is_allowlisted or f.guard_error],
                },
                ensure_ascii=False,
            )
        )
    else:
        status = "PASS" if ok else "FAIL"
        print(
            f"[{status}] Lexicon Hygiene Ratchet ({elapsed_ms} ms): "
            f"violations={summary['max_violations']}/{budget.get('max_violations')}, "
            f"entries={summary['max_total_entries']}/{budget.get('max_total_entries')}, "
            f"allowlisted={summary['allowlisted_hits']} ({summary['allowlisted_entries']} entries)"
        )
        if failures:
            for msg in failures:
                print(f"  - {msg}", file=sys.stderr)
        elif summary["max_violations"] < int(budget.get("max_violations", 0)) or summary[
            "max_total_entries"
        ] < int(budget.get("max_total_entries", 0)):
            print("  Tip: counts dropped below ceiling! Run with --write-budget to ratchet down.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
