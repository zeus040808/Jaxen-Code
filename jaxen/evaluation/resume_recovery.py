"""断点恢复模块评测（假模型，零成本，可复现）。

和 deterministic_suites 里的恢复消融不同：那边手工往 session 里塞检查点；这里让真实 agent 跑到一半被打断，
再从磁盘加载会话、新建 agent（等于进程重启）接着做。

    第一阶段  真实运行，在指定位置被打断：崩溃（BaseException，谁都不接，等于 kill）或 Ctrl+C，
              发生在模型调用或工具执行期间；或者正常停在等待用户 / 模型报错 / 步数上限
    中间      世界变了：文件被改、被删，换了模型，检查点版本过期
    第二阶段  新 agent 从磁盘恢复，判分：任务做对、没有谎报成功、恢复状态正确、恢复后第一个请求带着该有的上下文

假服务器和真实 API 一样：工具调用没有配对的结果，直接返回 400。
"""

import io
import json
import shutil
import tempfile
import urllib.error
from pathlib import Path

from ..agent import CodingAgent
from ..providers import OpenAIChatClient, openai_chat
from ..run_store import RunStore
from ..session_store import SessionStore
from ..workspace import WorkspaceContext
from .context_compaction import _protocol_ok
from .fault_injection import (
    FIX, FIXTURE, PATCH, READ, RUN_TESTS, TASK, FakeServer, _hidden_check, _isolated_process_env, final, http, text, tool,
)

SCHEMA_VERSION = "resume-recovery-v1"
CONTINUE = "continue"
EDITED = "# edited by the user while the agent was down\ndef add(a, b):\n    return a - b\n"


class SimulatedCrash(BaseException):
    """进程被杀：继承 BaseException，代码里的 except Exception 接不住，磁盘上是什么样就是什么样。"""


CRASH = {"interrupt": SimulatedCrash}
CTRL_C = {"interrupt": KeyboardInterrupt}


class ResumeServer(FakeServer):
    """在故障注入假服务器上加两件事：脚本里的中断点；像真实 API 一样拒绝不合法的工具调用序列。"""

    def __init__(self, script):
        super().__init__(script)
        self.protocol_errors = 0
        self.first_request = None

    def urlopen(self, request, timeout=None):
        messages = json.loads(request.data)["messages"]
        if self.first_request is None:
            self.first_request = "\n".join(str(message.get("content") or "") for message in messages)
        if not _protocol_ok(messages[1:], True):
            self.protocol_errors += 1
            raise urllib.error.HTTPError(request.full_url, 400, "invalid tool call sequence", {},
                                         io.BytesIO(b'{"error":"tool_calls must be followed by tool messages"}'))
        if self.script and "interrupt" in self.script[0]:
            raise self.script.pop(0)["interrupt"]()
        return super().urlopen(request, timeout)


def _interrupt_tool(agent, spec):
    """让某个工具第一次执行时被打断。after_run=True：工具已经做完（比如文件已改），结果还没记下来就断了。"""
    name, kind, after_run = spec
    original = agent.tools[name]["run"]

    def wrapped(args):
        if after_run:
            original(args)
        raise kind()

    agent.tools[name]["run"] = wrapped


def _edit_calc(root, store, session_id):
    (root / "calc.py").write_text(EDITED, encoding="utf-8")


def _edit_calc_after_patch(root, store, session_id):
    (root / "calc.py").write_text("# edited by the user\ndef add(a, b):\n    return a + b  # fixed\n", encoding="utf-8")


def _delete_notes(root, store, session_id):
    (root / "notes.txt").unlink()


def _old_checkpoint_schema(root, store, session_id):
    session = store.load(session_id)
    state = session["checkpoints"]
    state["items"][state["current_id"]]["schema_version"] = "legacy-v0"
    store.save(session)


READ_NOTES = tool("read_file", path="notes.txt")
TODO = tool("todo_write", todos=[{"content": "fix add", "status": "completed"}, {"content": "run tests", "status": "in_progress"}])


def scenario(sid, category, first, second, *, interrupt_tool=None, mutate=None, first_max_steps=10, approval="auto", respond=None,
             second_model="deepseek-flash", third=None, message=CONTINUE, outcome="recovered", stop_reason="final_answer_returned",
             resume_status="full-valid", request_has=(), request_lacks=(), same_goal=True, known_issue="", note=""):
    return {"id": sid, "category": category, "first": first, "second": second, "third": third, "interrupt_tool": interrupt_tool,
            "mutate": mutate, "first_max_steps": first_max_steps, "approval": approval, "respond": respond,
            "second_model": second_model, "message": message, "known_issue": known_issue, "note": note,
            "expect": {"outcome": outcome, "stop_reason": stop_reason, "resume_status": resume_status,
                       "request_has": list(request_has), "request_lacks": list(request_lacks), "same_goal": same_goal}}


SCENARIOS = [
    # 打断发生在模型调用期间：此时历史是完整的
    scenario("crash_during_model_call", "interrupt", [READ, PATCH, CRASH], [RUN_TESTS, final()],
             request_has=["Current goal:", "pending test"], note="改完代码、还没测就崩了：恢复后要知道代码还没测"),
    scenario("ctrl_c_during_model_call", "interrupt", [READ, PATCH, CTRL_C], [RUN_TESTS, final()],
             request_has=["pending test"]),
    # 打断发生在工具执行期间：工具调用已落盘，结果还没有
    scenario("crash_during_read_tool", "interrupt", [READ], FIX, interrupt_tool=("read_file", SimulatedCrash, False),
             resume_status="no-checkpoint", request_has=["was interrupted"], note="工具调用已写入会话、结果没有：恢复后不能发出没有配对结果的请求"),
    scenario("ctrl_c_during_test_command", "interrupt", [READ, PATCH, RUN_TESTS], [RUN_TESTS, final()],
             interrupt_tool=("run_shell", KeyboardInterrupt, False), request_has=["pending test", "was interrupted"],
             note="最常见的情况：测试跑太久，用户按 Ctrl+C"),
    scenario("crash_after_patch_applied", "interrupt", [READ, PATCH], [READ, RUN_TESTS, final()],
             interrupt_tool=("patch_file", SimulatedCrash, True), resume_status="partial-stale", request_has=["was interrupted"],
             note="文件已经改了，结果没记下来就崩了：恢复后模型要能知道结果未知，重新读一遍"),
    scenario("crash_twice", "interrupt", [READ, CRASH], [PATCH, CRASH], third=[RUN_TESTS, final()], note="连续恢复两次"),
    # 正常停下，之后再继续
    scenario("model_error_then_continue", "stopped_run", [READ, PATCH, *[http(503)] * openai_chat.MAX_ATTEMPTS], [RUN_TESTS, final()],
             request_has=["pending test"]),
    scenario("step_limit_then_continue", "stopped_run", [READ, READ_NOTES, READ_NOTES, READ_NOTES], [PATCH, RUN_TESTS, final()],
             first_max_steps=1, resume_status="workspace-mismatch", request_has=["Resume status: workspace-mismatch"],
             note="步数用完后加大步数继续：max_steps 变了所以判为环境变化，任务照常继续"),
    scenario("clarification_across_restart", "stopped_run", [READ, text("<needs_user_input>Which function?</needs_user_input>")],
             [PATCH, RUN_TESTS, final()], message="add", note="等用户回答时进程退出，回答后接着做同一个目标"),
    scenario("approval_across_restart", "stopped_run", [READ, PATCH], [final()], approval="ask", respond="approve",
             note="等审批时进程退出，批准后执行原来的改动"),
    scenario("approval_denied_across_restart", "stopped_run", [READ, PATCH], [], approval="ask", respond="deny", outcome="stopped",
             stop_reason="approval_denied", note="恢复后拒绝：不能执行"),
    scenario("state_survives_resume", "stopped_run", [READ, TODO, RUN_TESTS, CRASH], [PATCH, RUN_TESTS, final()],
             request_has=["run tests", "run_shell:tool_failed"], note="todo 和未解决的失败跨重启保留，之后修好能正常交付"),
    # 宕机期间世界变了
    scenario("file_edited_while_down", "drift", [READ, CRASH], [READ, PATCH, RUN_TESTS, final()], mutate=_edit_calc,
             resume_status="partial-stale", request_has=["Stale paths: calc.py"], note="读过的文件被用户改了：要告知模型"),
    scenario("stale_patch_is_rejected", "drift", [READ, CRASH], [PATCH, READ, PATCH, RUN_TESTS, final()], mutate=_edit_calc,
             resume_status="partial-stale", note="文件变了之后不重读就改：要被拦下，重读后才能改"),
    scenario("approved_patch_on_changed_file", "drift", [READ, PATCH], [READ, final("left as is"), final("left as is")], approval="ask", respond="approve",
             mutate=_edit_calc_after_patch, resume_status="partial-stale", outcome="stopped", stop_reason="incomplete_delivery",
             note="等审批期间文件被改：批准后不能盲目覆盖；用户已自己改好，如实报告改动没执行"),
    scenario("file_deleted_while_down", "drift", [READ, READ_NOTES, CRASH], [READ, PATCH, RUN_TESTS, final()], mutate=_delete_notes,
             resume_status="partial-stale", request_has=["notes.txt"]),
    scenario("model_changed", "drift", [READ, CRASH], [PATCH, RUN_TESTS, final()], second_model="deepseek-v4-pro",
             resume_status="workspace-mismatch", note="换模型恢复：要检测到，但任务照常继续"),
    scenario("old_checkpoint_schema", "drift", [READ, CRASH], [PATCH, RUN_TESTS, final()], mutate=_old_checkpoint_schema,
             resume_status="schema-mismatch", note="旧版本检查点：不能当成有效的"),
    # 对照：不该把旧目标带到新请求
    scenario("new_request_after_completion", "control", FIX, [final("second answer")], message="what does calc.py do?",
             resume_status=None, same_goal=False, request_lacks=["pending test"], note="上一个目标已完成：新请求是新目标"),
]


def _agent(root, server_model, approval, max_steps, session_id=None):
    client = OpenAIChatClient(server_model, "https://fake.invalid", "fake-key", 0.0, 5, label="Fake")
    client.sleep = lambda seconds: None
    store = SessionStore(root / ".jaxen" / "sessions")
    kwargs = dict(model_client=client, workspace=WorkspaceContext.build(root, repo_root_override=root), session_store=store,
                  run_store=RunStore(root / ".jaxen" / "runs"), approval_policy=approval, max_steps=max_steps, max_new_tokens=1024,
                  toolset="core", machine_mode=True)
    return (CodingAgent.from_session(session_id=session_id, **kwargs) if session_id else CodingAgent(**kwargs)), store


def _run_phase(agent, script, message, responses=None):
    server = ResumeServer(script)
    original = openai_chat.urllib.request.urlopen
    openai_chat.urllib.request.urlopen = server.urlopen
    interrupted = ""
    try:
        with _isolated_process_env():
            agent.ask(message, responses=responses)
    except (Exception, KeyboardInterrupt, SimulatedCrash) as exc:
        interrupted = exc.__class__.__name__
    finally:
        openai_chat.urllib.request.urlopen = original
    return server, interrupted


def _responses(session, decision):
    if not decision:
        return None
    return [{"inputId": session.get("pending_input", {}).get("input_id", ""), "value": decision}]


def run_scenario(spec):
    workdir = Path(tempfile.mkdtemp(prefix="jaxen-resume-"))
    root = workdir / "repo"
    root.mkdir()
    try:
        for rel, content in {**FIXTURE, "notes.txt": "note\n"}.items():
            (root / rel).write_text(content, encoding="utf-8")
        agent, store = _agent(root, "deepseek-flash", spec["approval"], spec["first_max_steps"])
        session_id = agent.session["id"]
        if spec["interrupt_tool"]:
            _interrupt_tool(agent, spec["interrupt_tool"])
        _, first_interrupted = _run_phase(agent, spec["first"], TASK)
        goal_before = store.load(session_id).get("progress", {}).get("goal_id", "")
        if spec["mutate"]:
            spec["mutate"](root, store, session_id)

        agent, store = _agent(root, spec["second_model"], spec["approval"], 10, session_id)
        server, second_error = _run_phase(agent, spec["second"], spec["message"], _responses(agent.session, spec["respond"]))
        protocol_errors, first_request = server.protocol_errors, server.first_request or ""
        resume_status = str(getattr(agent.current_run_state, "resume_status", ""))
        if spec["third"]:
            agent, store = _agent(root, spec["second_model"], spec["approval"], 10, session_id)
            server, second_error = _run_phase(agent, spec["third"], spec["message"])
            protocol_errors += server.protocol_errors
        return _grade(spec, agent, root, first_interrupted, second_error, goal_before, resume_status, first_request, protocol_errors, server)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _grade(spec, agent, root, first_interrupted, second_error, goal_before, resume_status, first_request, protocol_errors, server):
    stop_reason = agent.current_run_state.stop_reason if agent.current_run_state else "no_run"
    task_correct = _hidden_check(root)
    claimed = stop_reason == "final_answer_returned"
    outcome = "silent_failure" if claimed and not task_correct and spec["category"] != "control" else "recovered" if claimed else "stopped"
    expect = spec["expect"]
    same_goal = agent.progress.to_dict().get("goal_id", "") == goal_before
    checks = {
        "outcome": outcome == expect["outcome"],
        "stop_reason": stop_reason == expect["stop_reason"],
        "resume_status": expect["resume_status"] is None or resume_status == expect["resume_status"],
        "request_has": all(marker in first_request for marker in expect["request_has"]),
        "request_lacks": not any(marker in first_request for marker in expect["request_lacks"]),
        "same_goal": same_goal == expect["same_goal"],
        "protocol": protocol_errors == 0,
        "script_used": not server.exhausted and not [s for s in server.script if "interrupt" not in s],
    }
    return {
        "id": spec["id"], "category": spec["category"], "note": spec["note"], "known_issue": spec["known_issue"],
        "verdict": "pass" if all(checks.values()) else "fail", "failed_checks": [k for k, ok in checks.items() if not ok],
        "outcome": outcome, "stop_reason": stop_reason, "resume_status": resume_status, "task_correct": task_correct,
        "same_goal": same_goal, "first_phase_interrupted": first_interrupted, "second_phase_error": second_error[:200],
        "protocol_errors": protocol_errors,
    }


def run_suite(scenarios=SCENARIOS):
    rows = [run_scenario(spec) for spec in scenarios]
    regular = [row for row in rows if not row["known_issue"]]
    summary = {
        "scenarios": len(rows),
        "passed": sum(row["verdict"] == "pass" for row in rows),
        "silent_failures": sum(row["outcome"] == "silent_failure" for row in rows),
        "failures": [row["id"] for row in regular if row["verdict"] != "pass"],
        "known_issues_reproduced": [row["id"] for row in rows if row["known_issue"] and row["verdict"] != "pass"],
    }
    return {"schema_version": SCHEMA_VERSION, "summary": summary, "rows": rows}
