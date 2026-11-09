"""断点恢复模块评测：真实运行被打断后从磁盘恢复，假模型，零成本。

    .venv/bin/python scripts/eval/run_resume_recovery.py

结果写入 artifacts/deterministic/resume-recovery-v1.json。前后各看一次项目仓库的 git status，
评测改动了真实代码就报错（兜底：防止运行器或护栏自己有 bug）。
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from jaxen.evaluation.resume_recovery import run_suite  # noqa: E402


def git_status():
    return subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", default=str(ROOT / "artifacts/deterministic/resume-recovery-v1.json"))
    args = parser.parse_args()

    before = git_status()
    result = run_suite()
    result["summary"]["project_repo_unchanged"] = git_status() == before
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    for row in result["rows"]:
        print(f"{row['verdict']:5} {row['category']:12} {row['id']:34} {row['stop_reason']:24} status={row['resume_status']}")
    summary = result["summary"]
    print(json.dumps(summary, ensure_ascii=False))
    return 0 if not summary["failures"] and not summary["silent_failures"] and summary["project_repo_unchanged"] else 1


if __name__ == "__main__":
    sys.exit(main())
