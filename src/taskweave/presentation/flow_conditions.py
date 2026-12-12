"""Human-readable predicates for the flow editor; references are never evaluated."""

import json


def condition_text(condition, step_names, control_names, sequence_steps=None):
    def operand(value):
        if "literal" in value:
            return json.dumps(value["literal"], ensure_ascii=False)
        ref = value["ref"]
        source = ref["source"]
        if source == "task":
            label = "组合启动输入" if sequence_steps is not None else "任务参数"
        elif source == "environment":
            label = "环境配置"
        elif source == "step":
            label = f'{step_names[ref["step_id"]]} · {ref.get("output", "data")}'
        elif source == "node":
            node_id, step_id = ref["node_id"], ref["step_id"]
            child_name = sequence_steps[node_id].get(step_id, step_id)
            label = f'{step_names[node_id]} · {child_name} · {ref["output"]}'
        elif source == "loop":
            field = {"item": "当前项", "index": "当前索引", "state": "循环状态"}[ref["field"]]
            label = f'{control_names[ref["node_id"]]} · {field}'
        else:
            label = f'{control_names[ref["node_id"]]} · {ref["output"]}'
        if "item_pointer" in ref:
            loop_id = ref.get("loop_node_id")
            loop = control_names.get(loop_id, loop_id) if loop_id else ""
            label += f'（{loop}逐项{ref["item_pointer"]}）'
        return label + ref.get("pointer", "")

    def describe(predicate):
        op = predicate["op"]
        if op in {"all", "any"}:
            joiner = " 且 " if op == "all" else " 或 "
            return "（" + joiner.join(describe(child) for child in predicate["conditions"]) + "）"
        if op == "not":
            return "非（" + describe(predicate["condition"]) + "）"
        if op in {"exists", "empty"}:
            return operand(predicate["value"]) + (" 存在" if op == "exists" else " 为空")
        operator = {"eq": "=", "ne": "≠", "gt": ">", "gte": "≥",
                    "lt": "<", "lte": "≤", "contains": "包含"}[op]
        return f'{operand(predicate["left"])} {operator} {operand(predicate["right"])}'

    return describe(condition)
