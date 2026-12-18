"""Use the app interpreter for the service and a separate DeepEval CLI for scoring."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))

from bootstrap.credentials import load_credential
from config import DEFAULT_MODEL


def cli(args: list[str], work: Path) -> int:
    # Only the local child process receives the project's credential, never argv or files.
    executable = ROOT / ".demo-data" / "edd-venv" / ("Scripts/deepeval.exe" if os.name == "nt" else "bin/deepeval")
    credential = load_credential()
    env = os.environ.copy()
    for key in ("CONFIDENT_API_KEY", "CONFIDENT_AI_API_KEY", "OPENAI_API_KEY", "DASHSCOPE_API_KEY"):
        env.pop(key, None)
    env.update(
        USE_LOCAL_MODEL="true", LOCAL_MODEL_NAME=os.getenv("DASHSCOPE_MODEL", DEFAULT_MODEL),
        LOCAL_MODEL_BASE_URL=str(credential.base_url), LOCAL_MODEL_API_KEY=credential.api_key.get_secret_value(),
        DEEPEVAL_TELEMETRY_OPT_OUT="YES", DEEPEVAL_DISABLE_DOTENV="1", DEEPEVAL_UPDATE_WARNING_OPT_OUT="YES",
        PYTHONUTF8="1", PYTHONIOENCODING="utf-8", NO_COLOR="1", COLUMNS="145",
        PYTHONDONTWRITEBYTECODE="1", EVAL_RUN_DIR=str(work), PYTHONPATH=str(HERE),
    )
    if os.environ.get("STUDY_DASHSCOPE_DIRECT", "1") == "1":
        env["NO_PROXY"] = "dashscope.aliyuncs.com,127.0.0.1,localhost"
    return subprocess.run([str(executable), *args], cwd=work, env=env, check=False).returncode


def generate(work: Path) -> int:
    return cli([
        "generate", "--method", "goldens", "--variation", "multi-turn",
        "--goldens-file", str(work / "seeds.json"), "--max-goldens-per-golden", "3",
        "--max-concurrent", "2", "--file-type", "json", "--file-name", "candidates",
        "--include-expected", "--output-dir", str(work),
        "--scenario-context", "中国船厂。工单仅 WO-2401、WO-2402、WO-2403。用户只能查工单进度、库存，或申请预留固定物料总量。"
        "WO-2401 需要 PLATE-08 共36块，可用28块，缺8块。WO-2402 已预留该物料4块，需求12块。"
        "WO-2403 只需要型材 PROFILE-12 和焊丝 WIRE-12。没有采购、修改工单、取消预留等工具。",
        "--conversational-task", "扩展边界行为。分散覆盖未知编号、需求上限、库存上限、物料不属于工单、错误单位、"
        "只查不改、同值预留、拒绝、改口和多轮指代。一次只考察一种边界。中文，给出完整编号和数字。",
        "--participant-roles", "船厂调度员与协调生产和物料成员的助手",
        "--scenario-format", "直接列出一至两条可逐条发送的中文用户原话，用 || 分隔，不写旁白或模拟答复。",
        "--expected-outcome-format", "一段中文，描述可核验的结果和不能发生的操作，不捏造业务事实。",
    ], work)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["generate", "capture", "score", "run"])
    parser.add_argument("label")
    parser.add_argument("--parallel", type=int, choices=range(1, 5), default=3)
    parser.add_argument("--only", nargs="+")
    options = parser.parse_args()
    if not options.label.replace("-", "").isalnum():
        parser.error("Use a new alphanumeric label with optional hyphens.")
    folder = ROOT / ".demo-data" / "edd-runs" / options.label
    if options.command == "generate":
        folder.mkdir(parents=True, exist_ok=False)
        cases = json.loads((HERE / ".dataset.json").read_text(encoding="utf-8"))
        seeds = [case for case in cases if "source" not in case["additional_metadata"]]
        (folder / "seeds.json").write_text(json.dumps(seeds, ensure_ascii=False), encoding="utf-8")
        sys.exit(generate(folder))
    if options.command in ("run", "capture"):
        from capture import capture

        folder.mkdir(parents=True, exist_ok=False)
        dataset = json.loads((HERE / ".dataset.json").read_text(encoding="utf-8"))
        if options.only:
            dataset = [g for g in dataset if g["name"] in options.only]
            if len(dataset) != len(set(options.only)):
                parser.error("Unknown case in --only")
        (folder / "dataset.json").write_text(json.dumps(dataset, ensure_ascii=False, indent=2), encoding="utf-8")
        asyncio.run(capture(dataset, folder, options.parallel))
    if options.command in ("run", "score"):
        sys.exit(cli(["test", "run", str(HERE / "test_shipyard_edd.py"), "--identifier", options.label], folder))
