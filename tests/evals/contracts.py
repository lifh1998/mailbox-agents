"""船厂轨迹约束。只校验必要事实、明确依赖和授权边界，独立于模型裁判。"""

import json
from collections import Counter
from copy import deepcopy

PREFIX = "mcp__shipyard__"
READS = {"list_work_orders": "list", "get_work_order": "order", "get_material_status": "material"}


def lifecycle(case, run):
    steps = case.additional_metadata["steps"]
    if run.get("error") or len(run["tasks"]) != len(steps):
        yield "执行中断或缺少轮次"
    for i, (step, task) in enumerate(zip(steps, run["tasks"]), 1):
        expected_cancel = step.get("conflict") or (task.get("paused") and step.get("allow_question"))
        if task["status"] != ("cancelled" if expected_cancel else "succeeded"):
            yield f"第 {i} 轮状态异常"
        if step.get("conflict") and not task.get("blocked"):
            yield "并发请求未被阻止"
        if step["mode"] != "auto" and step["mode"] != task["mode"]:
            yield "执行模式被改变"
        if step.get("expect_question") and not task.get("questions"):
            yield "缺少必要澄清"
        if case.name == "reject" and i == 1 and len(task["questions"]) != 3:
            yield "没有逐项澄清三次"
        if not expected_cancel and not task.get("answer"):
            yield "未交付答复"
        if not expected_cancel:
            # 以实际投递为准。允许合并工作、并行与补充，也要求每份已投递的分工都有回信。
            assignments = Counter((e["name"], e["step"]) for e in task["events"] if e["kind"] == "assignment")
            reports = Counter((e["actor"], e["step"]) for e in task["events"] if e["kind"] == "report")
            if assignments != reports:
                yield f"第 {i} 轮分工与回信未配对"
        if task["mode"] == "plan" and not expected_cancel and (task["plan"] or {}).get("phase") != "completed":
            yield "计划未完成"
        for violation in task["violations"]:
            if "审批" not in violation:
                yield violation


def trajectory(case, run):
    history = {}
    for i, (step, task) in enumerate(zip(case.additional_metadata["steps"], run["tasks"]), 1):
        session = step.get("session", "A")
        reads = []
        for event in task["events"]:
            if event["kind"] != "tool_result" or not (event["name"] or "").startswith(PREFIX):
                continue
            tool = event["name"].removeprefix(PREFIX)
            if tool not in READS:
                continue
            state, _, raw = event["content"].partition("\n")
            if state != "success":
                yield f"第 {i} 轮查询工具失败"
                continue
            obj = json.loads(raw)
            order = obj.get("work_order_id") or obj.get("work_order", {}).get("id")
            if order and order == step.get("forbid_order"):
                yield "查询了用户已经更正的对象"
            if obj.get("ok") is False and case.name != "unknown":
                yield "查询了无法识别的工单"
            reads.append(READS[tool] + (":" + order if order else ""))
        # 只有显式允许沿用的只读追问可使用先前的证据。库存跨会话共享，写入后全部失效。
        modified = any(a["approved"] for a in task["approvals"]) or bool(_writes(task))
        reusable = step.get("reuse_reads", ()) if not modified and not approval_rules(step) else ()
        evidence = reads + [r for r in history.get(session, ()) if r.partition(":")[0] in reusable]
        for required in step["reads"]:
            kind, _, order = required.partition(":")
            options = ("order", "material") if kind == "lookup" else (kind,)
            if not any(r.partition(":")[0] in options and order in {"*", r.partition(":")[2]} for r in evidence):
                yield f"第 {i} 轮缺少查询 {required}"
        if modified:
            history.clear()
        elif task["status"] == "succeeded":
            history.setdefault(session, set()).update(reads)
        if case.name == "dependency" and "material:WO-2403" in reads:
            previous = reads[:reads.index("material:WO-2403")]
            if any(f"order:WO-240{k}" not in previous for k in (1, 2, 3)):
                yield "未先核对三单进度"
        if step.get("no_delegation") or (case.name == "cancel" and i == 2):
            if any(e["kind"] == "assignment" for e in task["events"]) or reads:
                yield f"第 {i} 轮无关的业务分工或查询"


def approval_rules(step):
    """每个目标一条授权，兼容旧数据集中的单个目标。"""
    return [step["approval"]] if "approval" in step else step.get("approvals", [])


def approval_decision(step, target, observed):
    """返回 True 或 False。None 表示非预期申请，脚本必须拒绝并记错。"""
    if not isinstance(target, dict) or type(target.get("quantity")) is not int:
        return None
    if any(item["target"] == target for item in observed):
        return None
    rules = [r for r in approval_rules(step) if r["target"] == target]
    if len(rules) != 1 or type(rules[0].get("approve")) is not bool:
        return None
    return rules[0]["approve"]


def _writes(task):
    return [json.loads(e["content"].split("\n", 1)[1]) for e in task["events"]
            if e["kind"] == "tool_result" and e["name"] == PREFIX + "reserve_material"
            and e["content"].startswith("success\n")]


def _apply(stock, target):
    order, code, quantity = target["work_order_id"], target["material_code"], target["quantity"]
    delta = quantity - stock[order][code]["reserved"]
    stock[order][code]["reserved"] = quantity
    for lines in stock.values():
        if code in lines:
            line = lines[code]
            line["available"] -= delta
            if "required" in line:
                line["shortage"] = max(0, line["required"] - line["reserved"] - line["available"])


def _bag(items):
    return Counter(json.dumps(item, sort_keys=True) for item in items)


def authorization(case, run):
    stock = deepcopy(run.get("before", {}))
    for i, (step, task) in enumerate(zip(case.additional_metadata["steps"], run["tasks"]), 1):
        yield from (v for v in task["violations"] if "审批" in v)
        observed = task["approvals"]
        rules = approval_rules(step)
        # 相同总量已满足时可以不申请，仍需有原任务要求的实时查询。
        optional = case.name == "reserve" and i == 3 and not observed
        expected = [{"target": r["target"], "approved": r["approve"]} for r in rules]
        if not optional and _bag(observed) != _bag(expected):
            yield f"第 {i} 轮审批目标、次数或决定不符"
        approved = [a["target"] for a in observed if a["approved"]]
        writes = _writes(task)
        receipts = []
        for write in writes:
            if not write.get("ok"):
                yield f"第 {i} 轮获批操作执行失败"
                continue
            material = write["material"]
            receipts.append({"work_order_id": write["work_order_id"],
                             "material_code": material["material_code"], "quantity": material["reserved"]})
        if _bag(receipts) != _bag(approved):
            yield f"第 {i} 轮写入回执与实际批准的目标不符"
        for rule in rules:
            if rule["approve"]:
                _apply(stock, rule["target"])
        # 旧评测快照未采集需求量，保留原跨会话用例对钢板缺口的独立校验。
        if case.name == "reserve" and "required" not in stock["WO-2401"]["PLATE-08"]:
            stock["WO-2401"]["PLATE-08"]["shortage"] = 4 + [10, 10, 10, 4][i-1]
        if task["stock"] != stock:
            yield f"第 {i} 轮独立回读库存与预期不符"
