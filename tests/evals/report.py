"""Compare local EDD runs without loading an API key or calling a model."""

import argparse
import json
from collections import Counter
from pathlib import Path
from statistics import mean, median

RUNS = Path(__file__).resolve().parents[2] / ".demo-data" / "edd-runs"


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def repeated_reads(task):
    """只提示同一任务内返回相同数据的查询。遇到成功的写调用重新计数。"""
    seen = set()
    repeated = Counter()
    for event in task["events"]:
        name = event.get("name") or ""
        if event["kind"] != "tool_result" or not name.startswith("mcp__shipyard__"):
            continue
        status, _, raw = event["content"].partition("\n")
        if status != "success":
            continue
        tool = name.removeprefix("mcp__shipyard__")
        if tool == "reserve_material":
            seen.clear()
            continue
        if tool not in {"get_material_status", "get_work_order", "list_work_orders"}:
            continue
        key = (tool, raw)
        if key in seen:
            repeated[tool] += 1
        seen.add(key)
    return repeated


def summarize(folder, dataset):
    if read(folder / "dataset.json") != dataset:
        raise ValueError(f"{folder.name} 的案例或脚本不同，不能直接比较")
    cases = {}
    tasks = []
    thresholds = {}
    observations = []
    for golden in dataset:
        name = golden["name"]
        scores = read(folder / f"{name}.scores.json")
        run = read(folder / f"{name}.json")
        if len(scores) != 4 or any(m["score"] is None for m in scores.values()):
            raise ValueError(f"{folder.name}/{name} 评分未完成")
        limits = {key: item["threshold"] for key, item in scores.items()}
        if thresholds and thresholds != limits:
            raise ValueError("各案例的指标或阈值不一致")
        thresholds = limits
        cases[name] = scores
        tasks.extend(run["tasks"])
        for number, task in enumerate(run["tasks"], 1):
            for tool, count in repeated_reads(task).items():
                observations.append(f"- {name} 第 {number} 个任务中，`{tool}` 返回相同数据的额外查询有 {count} 次。")
    passed = {key: sum(case[key]["score"] >= limit for case in cases.values())
              for key, limit in thresholds.items()}
    outcomes = next(key for key in thresholds if key.startswith("Outcome"))
    failures = {
        name: [key for key, value in scores.items() if value["score"] < value["threshold"]]
        for name, scores in cases.items()
    }
    passed_cases = sum(not reasons for reasons in failures.values())
    grades = [case[outcomes]["score"] for case in cases.values()]
    metrics = [
        f"{passed_cases}/{len(cases)}", *(str(passed[key]) for key in thresholds),
        f"{mean(grades):.3f}", str(sum(len(t["approvals"]) for t in tasks)),
        str(sum(e["kind"] == "model_call" for t in tasks for e in t["events"])),
        f"{median(t['elapsed'] for t in tasks):.2f}" if tasks else "—",
    ]
    lines = [f"| {folder.name} | " + " | ".join(metrics) + " |"]
    details = [f"### {folder.name}"]
    for name, keys in failures.items():
        for key in keys:
            item = cases[name][key]
            details.append(f"- {name} · {key} · {item['score']:.2f}　{item['reason']}")
    if passed_cases == len(cases):
        details.append("本轮全部通过。")
    if observations:
        details.extend(["", "以下重复读取供人工检查。必要的独立复核也会出现相同结果，不影响通过判定。", *observations])
    return thresholds, lines, details


def report(folders):
    dataset = read(folders[0] / "dataset.json")
    thresholds = None
    rows = []
    sections = []
    for folder in folders:
        limits, lines, details = summarize(folder, dataset)
        if thresholds and thresholds != limits:
            raise ValueError("各轮的指标或阈值不一致")
        thresholds = limits
        rows.extend(lines)
        sections.extend(["", *details])
    return "\n".join([
        "# 船厂多轮评估", "",
        "通过要求为三项程序校验全部通过，且通义裁判分达到阈值。"
        "审批数含用户拒绝。模型调用数仅统计应用事件，耗时为单个任务的中位数，含脚本交互。",
        "", "| 轮次 | 综合 | 生命周期 | 工具证据 | 审批与库存 | 答复达标 | 答复均分 | 审批数 | 模型调用 | 耗时（秒） |",
        "|---|---|---|---|---|---|---|---|---|---|", *rows, *sections, "",
    ])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("labels", nargs="+")
    args = parser.parse_args()
    if any(not name.replace("-", "").isalnum() for name in args.labels):
        parser.error("Invalid label")
    folders = [RUNS / name for name in args.labels]
    markdown = report(folders)
    (folders[-1] / "summary.md").write_text(markdown, encoding="utf-8")
    print(markdown)
