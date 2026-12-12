from patchloop.integrity import findings
from patchloop.runtime import git


def test_integrity_reads_staged_tests_and_follows_renames(tmp_path):
    git(tmp_path, "init")
    py = tmp_path / "test_greeting.py"
    js = tmp_path / "greeting.test.ts"
    py.write_text("def test_greeting():\n    assert greet('Ada') == 'Hello, Ada'\n")
    js.write_text("test('greeting', () => {\n    expect(greet('Ada')).toBe('Hello, Ada');\n});\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "user.name=Tests", "-c", "user.email=test@example.invalid", "commit", "-m", "Base tests")
    base = git(tmp_path, "rev-parse", "HEAD").strip()

    def check():
        git(tmp_path, "add", "-A")
        return findings(tmp_path, base, git(tmp_path, "write-tree").strip())

    renamed = tmp_path / "test_export.py"
    py.rename(renamed)
    assert check() == []

    renamed.write_text("import pytest\n\n@pytest.mark.skip\ndef test_greeting():\n    assert True\n")
    js.write_text("test.only('greeting', () => {\n    expect(true).toBe(true);\n});\n")
    issues = check()
    assert any("always-passing assertion" in issue and "greeting.test.ts" in issue for issue in issues)
    assert any("focus marker" in issue and "greeting.test.ts" in issue for issue in issues)
    assert any("test_greeting.py" in issue for issue in issues)

    renamed.rename(py)
    issues = check()
    assert any("Fewer assertions" in issue and "test_greeting.py" in issue for issue in issues)
    assert any("skip" in issue and "test_greeting.py" in issue for issue in issues)

    git(tmp_path, "restore", "--source", base, "--staged", "--worktree", "--", py.name, js.name)
    py.rename(tmp_path / "greeting_helpers.py")
    assert any("moved out of a test path" in issue and "test_greeting.py" in issue for issue in check())
