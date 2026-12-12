"""Names on flow controls and branches are part of their saved definitions."""

from copy import deepcopy
import json
import tempfile
import unittest

from taskweave.application.agent.authoring import FLOW_GUIDE
from taskweave.application.task_transfer import validate_task_package
from taskweave.core.sequence_flow import validate_sequence_flow
from taskweave.core.task_flow import normalize_flow, remap_step_ids
from taskweave.core.task_package import FORMAT
from taskweave.core.validation import TaskError
from taskweave.infrastructure.repositories.sequences import SequenceRepository, _canvas_node
from taskweave.infrastructure.sqlite_storage import SQLiteStorage


def flow_with(control):
    return {"version": 2, "root": {"id": "root", "kind": "sequence", "children": [control]}}


def named_control(kind):
    node = deepcopy(FLOW_GUIDE["nodes"][kind])
    node.update(name="业务节点", description="用于审核")
    if kind == "if":
        node["cases"][0].update(name="已确认", description="")
        node["default"].update(name="待确认", description="安排人工审核")
    return node


class FlowNameContractTests(unittest.TestCase):
    def test_authoring_examples_are_valid_in_tasks_and_sequences(self):
        for kind in ("if", "foreach", "loop"):
            with self.subTest(kind=kind):
                flow = flow_with(FLOW_GUIDE["nodes"][kind])
                for validate in (normalize_flow, validate_sequence_flow):
                    self.assertEqual(validate(flow, []), flow)
                self.assertTrue(flow["root"]["children"][0]["name"].strip())

    def test_each_control_and_branch_requires_a_nonblank_name(self):
        for kind in ("if", "foreach", "loop"):
            for location in (("control", "case", "default") if kind == "if" else ("control",)):
                for name in (None, "", " \t　", 4):
                    with self.subTest(kind=kind, location=location, value=name):
                        control = named_control(kind)
                        record = (control["cases"][0] if location == "case" else
                                  control["default"] if location == "default" else control)
                        if name is None:
                            del record["name"]
                        else:
                            record["name"] = name
                        for validate in (normalize_flow, validate_sequence_flow):
                            with self.assertRaisesRegex(TaskError, "名称"):
                                validate(flow_with(control), [])

    def test_descriptions_are_optional_strings_and_metadata_survives_copy(self):
        for kind in ("if", "foreach", "loop"):
            control = named_control(kind)
            descriptions = [control]
            if kind == "if":
                descriptions.extend([control["cases"][0], control["default"]])
            for record in descriptions:
                with self.subTest(kind=kind, identity=record["id"]):
                    for value in (None, "", "复核后处理"):
                        if value is None:
                            record.pop("description", None)
                        else:
                            record["description"] = value
                        flow = flow_with(control)
                        self.assertEqual(remap_step_ids(normalize_flow(flow, []), {}), flow)
                        self.assertEqual(validate_sequence_flow(flow, []), flow)
                    record["description"] = []
                    with self.assertRaisesRegex(TaskError, "说明"):
                        normalize_flow(flow_with(control), [])
                    del record["description"]

    def test_package_import_rejects_an_unnamed_branch(self):
        control = named_control("if")
        package = {"format": FORMAT, "origin": "task_export",
                   "task": {"name": "审核", "description": "", "input_schema": {}},
                   "steps": [], "flow": flow_with(control)}
        self.assertEqual(validate_task_package(None, None, package)["flow"], package["flow"])
        del control["cases"][0]["name"]
        with self.assertRaisesRegex(TaskError, "名称"):
            validate_task_package(None, None, package)

    def test_progress_projection_keeps_frozen_labels_and_omits_conditions(self):
        control = named_control("if")
        control["default"]["body"]["children"].append(named_control("foreach"))
        projected = _canvas_node(control)
        self.assertEqual(projected["name"], "业务节点")
        self.assertEqual(projected["description"], "用于审核")
        self.assertEqual(projected["cases"][0]["name"], "已确认")
        self.assertNotIn("condition", projected["cases"][0])
        self.assertEqual(projected["default"]["description"], "安排人工审核")
        loop = projected["default"]["body"]["children"][0]
        self.assertEqual(loop["description"], "用于审核")
        self.assertNotIn("items", loop)

    def test_open_or_launch_rejects_a_stored_unnamed_sequence_control(self):
        with tempfile.TemporaryDirectory() as home:
            store = SQLiteStorage(home)
            repo = SequenceRepository(store)
            nodes = [{"node_id": "review", "task_id": "task", "environment_id": None,
                      "inputs": {}, "step_inputs": {}}]
            saved = repo.save("审核", nodes, {"type": "object"})
            control = named_control("if")
            control["cases"][0]["body"]["children"] = saved["flow"]["root"]["children"]
            del control["name"]
            raw = json.dumps(flow_with(control))
            identity = saved["sequence_id"]
            store.execute("UPDATE task_sequences SET flow_json=? WHERE sequence_id=?", (raw, identity))
            with self.assertRaisesRegex(TaskError, "名称"):
                repo.get(identity)
            with self.assertRaisesRegex(TaskError, "名称"):
                repo.create_run(identity, "start", {}, {}, {})
            self.assertEqual(store.query("SELECT flow_json FROM task_sequences", (), True)["flow_json"], raw)
            self.assertFalse(store.query("SELECT sequence_run_id FROM sequence_runs"))

    def test_progress_rejects_invalid_frozen_labels_without_changing_snapshot(self):
        with tempfile.TemporaryDirectory() as home:
            store = SQLiteStorage(home)
            repo = SequenceRepository(store)
            nodes = [{"node_id": "review", "task_id": "task", "environment_id": None,
                      "inputs": {}, "step_inputs": {}}]
            control = named_control("if")
            control["default"]["body"]["children"].append(
                {"id": "review", "kind": "action", "step_id": "review"})
            saved = repo.save("审核", nodes, {}, flow=flow_with(control))
            run = repo.create_run(saved["sequence_id"], "start", {}, {}, {})
            run_id = run["sequence_run_id"]
            for where, key, value, error in (("case", "name", "　", "名称"),
                                              ("default", "name", None, "名称"),
                                              ("control", "description", [], "说明")):
                with self.subTest(location=where, field=key):
                    snapshot = deepcopy(run["snapshot"])
                    node = snapshot["flow"]["root"]["children"][0]
                    record = {"case": node["cases"][0], "default": node["default"], "control": node}[where]
                    if value is None:
                        del record[key]
                    else:
                        record[key] = value
                    raw = json.dumps(snapshot)
                    store.execute("UPDATE sequence_runs SET snapshot_json=? WHERE sequence_run_id=?", (raw, run_id))
                    with self.assertRaisesRegex(TaskError, error) as exc:
                        repo.run_progress(run_id)
                    self.assertEqual(exc.exception.code, "FLOW_INVALID")
                    self.assertEqual(store.query("SELECT snapshot_json FROM sequence_runs", (), True)["snapshot_json"], raw)
