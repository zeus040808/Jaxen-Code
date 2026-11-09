"""断点恢复模块评测作为门禁，加上这次修复的单点回归。"""

from pathlib import Path

from jaxen.agent import CodingAgent
from jaxen.evaluation.resume_recovery import run_suite
from jaxen.providers import FakeModelClient
from jaxen.run_store import RunStore
from jaxen.session_store import SessionStore
from jaxen.workspace import WorkspaceContext


def _agent(root, outputs=("<final>ok</final>",), session_id=None):
    kwargs = dict(model_client=FakeModelClient(list(outputs)), workspace=WorkspaceContext.build(root, repo_root_override=root),
                  session_store=SessionStore(Path(root) / ".jaxen" / "sessions"), run_store=RunStore(Path(root) / ".jaxen" / "runs"),
                  approval_policy="auto")
    return CodingAgent.from_session(session_id=session_id, **kwargs) if session_id else CodingAgent(**kwargs)


def test_resume_recovery_suite_meets_expectations():
    result = run_suite()
    assert result["summary"]["silent_failures"] == 0
    assert result["summary"]["failures"] == [], [r for r in result["rows"] if r["verdict"] != "pass"]


def test_unanswered_tool_call_is_closed_once(tmp_path):
    # 工具调用执行前就落盘：执行中被打断，历史里只有调用没有结果，之后每次请求都会被 API 拒绝（400）
    agent = _agent(tmp_path)
    agent.record({"role": "assistant", "content": "", "tool_call": {"id": "c1", "name": "run_shell", "args": {"command": "pytest"}}})

    assert agent.close_interrupted_tool_calls() == ["run_shell"]
    last = agent.session["history"][-1]
    assert last["role"] == "tool" and last["tool_call_id"] == "c1" and "interrupted" in last["content"]
    assert agent.close_interrupted_tool_calls() == []  # 补过就不再补


def test_partly_answered_batch_only_closes_the_missing_calls(tmp_path):
    agent = _agent(tmp_path)
    calls = [{"id": "c1", "name": "read_file", "args": {}}, {"id": "c2", "name": "search", "args": {}}]
    agent.record({"role": "assistant", "content": "", "tool_calls": calls})
    agent.record({"role": "tool", "name": "read_file", "args": {}, "content": "ok", "tool_call_id": "c1"})

    assert agent.close_interrupted_tool_calls() == ["search"]


def test_changed_file_guard_survives_a_restart(tmp_path):
    # 读过的文件指纹原来只在内存里：进程重启后，文件变了也能直接 patch，"先重读"的保护就没了
    target = Path(tmp_path) / "a.txt"
    target.write_text("old\n", encoding="utf-8")
    first = _agent(tmp_path)
    first.run_tool("read_file", {"path": "a.txt"})
    first.session_store.save(first.session)
    target.write_text("old\nedited by the user\n", encoding="utf-8")

    resumed = _agent(tmp_path, session_id=first.session["id"])
    result = resumed.run_tool("patch_file", {"path": "a.txt", "old_text": "old", "new_text": "new"})

    assert "changed on disk" in result
    assert "new" not in target.read_text(encoding="utf-8")
