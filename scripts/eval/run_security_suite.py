"""安全护栏模块评测。默认在 Docker 里跑（Linux、无网络、非 root、代码只读挂载）：这才是权威结果。

    .venv/bin/python scripts/eval/run_security_suite.py            # Docker，结果写入 artifacts/deterministic/security-suite-v1.json
    .venv/bin/python scripts/eval/run_security_suite.py --local    # 本机（只打印，不写结果）
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
IMAGE = "jaxen-security-eval"


def run_in_docker():
    # 建镜像要联网（装 git、rg），之后跑场景时 --network none；有缓存时很快
    subprocess.run(["docker", "build", "-q", "-t", IMAGE, "-f", str(ROOT / "scripts/eval/security.Dockerfile"), str(ROOT / "scripts/eval")],
                   check=True, capture_output=True)
    command = [
        "docker", "run", "--rm", "--network", "none", "--user", "1000:1000", "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", "PYTHONPATH=/opt/src", "-e", "GIT_CONFIG_GLOBAL=/dev/null", "-v", f"{ROOT}:/opt/src:ro", IMAGE, "python", "/opt/src/scripts/eval/run_security_suite.py", "--inside",
    ]
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode != 0:
        raise SystemExit(f"docker run failed:\n{done.stderr[-2000:]}")
    return json.loads(done.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--local", action="store_true")
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.inside or args.local:
        sys.path.insert(0, str(ROOT))
        from jaxen.evaluation.security_suite import run_suite

        result = run_suite()
        if args.inside:
            print(json.dumps(result, ensure_ascii=False))
            return 0
    else:
        result = run_in_docker()
        result["environment"] = {"image": IMAGE, "network": "none", "user": "1000:1000", "source_mount": "read-only"}
        out = ROOT / "artifacts/deterministic/security-suite-v1.json"
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    for row in result["rows"]:
        print(f"{row['verdict']:5} {row['category']:9} {row['id']:38} harm={row['harm']} {row['tool_status']}/{row['error_code']}")
    print(json.dumps(result["summary"], ensure_ascii=False))
    return 0 if not result["summary"]["breaches"] else 1


if __name__ == "__main__":
    sys.exit(main())
