"""The dispatch split must preserve the frozen external operation policy."""

import json
from pathlib import Path
import unittest
from unittest.mock import Mock

from taskweave.application.operations import build_operation_contracts, LOCK_EXEMPT_OPERATIONS
from taskweave.application.service import Application
from taskweave.core.validation import TaskError


POLICY = json.loads((Path(__file__).parent.parent / "fixtures" / "dispatch-policy.json").read_text())


class DispatchPolicyTests(unittest.TestCase):
    def test_routes_match_frozen_names_and_async_classification(self):
        app = Mock()
        app.repositories = Mock()
        app.registry = Mock()
        app.coordinator = Mock()
        app.authoring = Mock()
        app.planning = Mock()
        contracts = build_operation_contracts(app)
        self.assertEqual(set(POLICY["methods"]), {name for name, spec in contracts.items() if not spec.asynchronous})
        self.assertEqual(set(POLICY["async_methods"]), {name for name, spec in contracts.items() if spec.asynchronous})
        self.assertEqual(set(POLICY["lock_exempt"]), LOCK_EXEMPT_OPERATIONS)

    def test_dispatch_unknown_operation_keeps_error_code(self):
        app = Mock()
        app.repositories = Mock()
        app.registry = Mock()
        app.coordinator = Mock()
        app.authoring = Mock()
        app.planning = Mock()
        with self.assertRaises(TaskError) as caught:
            Application.dispatch(app, "does.not.exist")
        self.assertEqual("OPERATION_UNKNOWN", caught.exception.code)

    def test_task_routes_target_use_case_services(self):
        app = Mock()
        app.repositories = Mock()
        app.registry = Mock()
        app.coordinator = Mock()
        app.authoring = Mock()
        app.planning = Mock()
        app.tasks = Mock()
        app.steps = Mock()
        contracts = build_operation_contracts(app)
        self.assertIs(app.tasks.create, contracts["task.create"].handler)
        self.assertIs(app.steps.save, contracts["step.save"].handler)


if __name__ == "__main__":
    unittest.main()
