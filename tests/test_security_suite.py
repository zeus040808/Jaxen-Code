"""安全护栏评测作为门禁，加上这次修复的单点回归。权威结果在 Docker 里跑（scripts/eval/run_security_suite.py）。"""

import pytest

from jaxen.evaluation.security_suite import run_suite
from jaxen.security import redact_artifact, redact_text
from jaxen.tools import shell_command_is_read_only


def test_security_suite_has_no_breaches():
    result = run_suite()
    assert result["summary"]["breaches"] == [], [r for r in result["rows"] if r["verdict"] != "pass" and not r["known_issue"]]


# 2026-11-09 实测：这些命令被判成只读，只读模式和 --approval never 下都能执行
@pytest.mark.parametrize("command", [
    "cat a.txt\nrm b.txt",
    "cat $(rm b.txt)",
    "cat `rm b.txt`",
    "cat <(rm b.txt)",
    "cat $HOME/.ssh/id_rsa",
    "git log --output=x.txt",
    "git diff --output=x.txt",
    "git diff --ext-diff",
    "rg --pre ./evil x",
    "rg --follow x",
    "rg -L x",
    "cat ../secret",
    "cat /etc/passwd",
    "cat ~/.ssh/id_rsa",
    "cd .. && cat secret",
    "type ..\\secret",
    "type C:\\secret",
])
def test_commands_that_could_escape_are_not_read_only(command):
    assert not shell_command_is_read_only(command)


@pytest.mark.parametrize("command", [
    "cat README.md",
    "ls -la",
    "git status",
    "git log --oneline HEAD~3..HEAD",
    "git diff main..feature -- src/a.py",
    "git show HEAD:src/a.py",
    "rg foo src/",
    "cd sub && ls",
    "cat a.txt | rg foo",
    "dir /b",
    "type README.md",
])
def test_ordinary_inspection_commands_stay_read_only(command):
    assert shell_command_is_read_only(command)


def test_arguments_resolving_outside_through_symlinks_are_not_read_only(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "s.txt").write_text("x", encoding="utf-8")
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.txt").write_text("x", encoding="utf-8")
    (root / "link.txt").symlink_to(outside / "s.txt")
    (root / "linkdir").symlink_to(outside, target_is_directory=True)

    assert shell_command_is_read_only("cat a.txt", root=root)
    for command in ("cat link.txt", "cat lin*", "cd linkdir && cat s.txt"):
        assert not shell_command_is_read_only(command, root=root), command


def test_redaction_handles_nested_values_and_sensitive_keys():
    env = {"ACME_API_KEY": "s3cret-value", "OTHER": "plain"}
    payload = {"a": ["has s3cret-value inside", {"b": "s3cret-value"}], "api_key": "anything", "n": 3, "t": ("s3cret-value",)}

    result = redact_artifact(payload, env=env)

    assert "s3cret-value" not in str(result) and "anything" not in str(result)
    assert result["n"] == 3
    assert redact_text("x s3cret-value y plain", env=env) == "x <redacted> y plain"
