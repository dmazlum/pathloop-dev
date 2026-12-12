from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

from .runtime import git

_TEST_DIRECTORIES = {"test", "tests", "spec", "specs", "__tests__"}
_TEST_NAMES = re.compile(r"^(?:test_|spec_)|(?:[._-](?:test|spec)|Tests?|Specs?)$")
_SOURCE_SUFFIXES = {
    ".py", ".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts",
    ".go", ".rs", ".rb", ".php", ".java", ".kt", ".cs", ".swift",
    ".c", ".cc", ".cpp", ".scala", ".exs", ".feature",
}
_JS_SUFFIXES = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}
_JS_TEST = re.compile(r"\b(?:it|test|specify)(?:\.(?:skip|only|todo|concurrent|failing|each))*\s*\(")
_JS_ASSERT = re.compile(r"\b(?:expect|assert)(?:\.[A-Za-z_]\w*)?\s*\(")
_JS_SKIP = re.compile(
    r"\b(?:[fx](?:it|test|describe)|(?:it|test|describe)(?:\s*\.\s*concurrent)*"
    r"\s*\.\s*(?:only|skip|todo|failing))(?:\s*\.\s*(?:each|concurrent))*\s*[(`]"
)
_JS_TRIVIAL = re.compile(r"\bexpect\(\s*true\s*\)\s*\.\s*(?:toBe|toEqual)\(\s*true\s*\)")
_PY_SKIP = {
    "skip", "skipif", "skipIf", "skipUnless", "skipTest", "xfail", "expectedFailure",
}


def _test_path(path: str) -> bool:
    file = PurePosixPath(path)
    return file.suffix in _SOURCE_SUFFIXES and (
        bool(_TEST_NAMES.search(file.stem)) or bool(_TEST_DIRECTORIES.intersection(file.parts[:-1]))
    )


def _label(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def _python_signals(source: str) -> Counter[str] | None:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    signals: Counter[str] = Counter()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not isinstance(node, ast.ClassDef) and node.name.startswith("test"):
                signals["cases"] += 1
            signals["skip"] += sum(_label(decorator) in _PY_SKIP for decorator in node.decorator_list)
        elif isinstance(node, ast.Assert):
            signals["trivial" if isinstance(node.test, ast.Constant) and bool(node.test.value) else "assertions"] += 1
        elif isinstance(node, ast.Call):
            label = _label(node.func)
            if label in _PY_SKIP:
                signals["skip"] += 1
            elif re.match(r"assert[A-Z]", label) or label in {"raises", "warns"}:
                trivial = (
                    label in {"assertTrue", "assertFalse"} and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and bool(node.args[0].value) == (label == "assertTrue")
                )
                signals["trivial" if trivial else "assertions"] += 1
    return signals


def _signals(path: str, content: str) -> Counter[str] | None:
    suffix = PurePosixPath(path).suffix
    if suffix == ".py":
        return _python_signals(content)
    if suffix in _JS_SUFFIXES:
        code = re.sub(r"/\*[\s\S]*?\*/|^[ \t]*//[^\n]*", "", content, flags=re.MULTILINE)
        trivial = len(_JS_TRIVIAL.findall(code))
        return Counter(cases=len(_JS_TEST.findall(code)), assertions=len(_JS_ASSERT.findall(code)) - trivial,
                       skip=len(_JS_SKIP.findall(code)), trivial=trivial)
    return None


def _changes(repo: Path, base: str, tree: str) -> Iterator[tuple[str, str | None, str | None]]:
    names = iter(git(repo, "diff", "--name-status", "-z", "--find-renames", base, tree, "--").split("\0"))
    for status in names:
        if not status:
            break
        path = next(names)
        before = None if status == "A" else path
        after = next(names) if status.startswith("R") else None if status == "D" else path
        yield status, before, after


def findings(repo: Path, base: str, tree: str) -> list[str]:
    issues = []
    for status, before, after in _changes(repo, base, tree):
        was_test = before is not None and _test_path(before)
        is_test = after is not None and _test_path(after)
        if was_test and (not is_test or status == "T"):
            issues.append(f"Existing test file removed, moved out of a test path, or changed type: {before!r}.")
            continue
        if not is_test:
            continue
        old = _signals(before, git(repo, "show", f"{base}:{before}")) if was_test else Counter()
        new = _signals(after, git(repo, "show", f"{tree}:{after}"))
        if new is None and PurePosixPath(after).suffix == ".py" and old is not None:
            issues.append(f"Cannot parse Python test {after!r}. Fix its syntax before review.")
            continue
        if old is None or new is None:
            continue
        for signal, label in (("cases", "test cases"), ("assertions", "assertions")):
            if new[signal] < old[signal]:
                issues.append(f"Fewer {label} in {after!r} ({old[signal]} → {new[signal]}). Retain the existing coverage.")
        if new["skip"] > old["skip"]:
            issues.append(f"New skip, expected-failure, or focus marker in {after!r}. Keep the tests active.")
        if new["trivial"] > old["trivial"]:
            issues.append(f"New always-passing assertion in {after!r}. Assert the intended behavior.")
    return issues
