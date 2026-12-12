"""Sequence-owned child runs cannot be changed from independent run paths."""

from tests._core_fixture import CoreFixture
from taskweave.core.validation import TaskError
from unittest.mock import patch
from time import monotonic, sleep


class SequenceLifecycleTests(CoreFixture):
    def test_delete_environment_keeps_completed_combination_and_child_results(self):
        task = self.task()
        step = self.step(task)
        self.confirm(step)
        environment = self.app.environments.save('Old environment', {})['environment_id']
        node = {'node_id': 'first', 'task_id': task, 'environment_id': environment,
                'inputs': {}, 'step_inputs': {}}
        definition = self.app.sequences.save('Completed combination', [node], {})
        sequence_id = definition['sequence_id']
        run_id = self.app.sequences.start(sequence_id, 'completed-environment', {})['sequence_run_id']
        deadline = monotonic() + 15
        while monotonic() < deadline:
            run = self.app.sequences.run_get(run_id)
            if run['status'] == 'SUCCEEDED':
                break
            sleep(0.03)
        self.assertEqual(run['status'], 'SUCCEEDED')
        child_id = run['nodes'][0]['run_id']
        self.assertTrue(self.app.runs.get(child_id)['results'])
        output = self.app.runs.output(child_id, step['step_id'])

        with self.assertRaises(TaskError) as error:
            self.app.dispatch('environment.delete', {'environment_id': environment})
        self.assertEqual(error.exception.code, 'SEQUENCE_ENVIRONMENT_REFERENCED')
        self.app.sequences.save(definition['name'], [{**node, 'environment_id': None}], {},
                                sequence_id=sequence_id, expected_revision=definition['revision'])
        self.app.dispatch('environment.delete', {'environment_id': environment})

        self.assertEqual(self.app.environments.list(), [])
        self.assertIsNone(self.app.sequences.get(sequence_id)['nodes'][0]['environment_id'])
        self.assertEqual(self.app.sequences.run_get(run_id), run)
        self.assertEqual(self.app.runs.output(child_id, step['step_id']), output)

    def test_delete_environment_allows_cancelled_combination_but_blocks_paused_run(self):
        task = self.task()
        self.confirm(self.step(task))
        environment = self.app.environments.save('Paused environment', {})['environment_id']
        node = {'node_id': 'first', 'task_id': task, 'environment_id': environment,
                'inputs': {}, 'step_inputs': {}}
        definition = self.app.sequences.save('Paused combination', [node], {})
        sequence_id = definition['sequence_id']
        run_id = self.app.sequences.prepare_start(sequence_id, 'pending-environment', {})['sequence_run_id']
        self.assertEqual(self.app.sequences.pause(run_id, 'pause-environment')['status'], 'PAUSED')
        self.app.sequences.save(definition['name'], [{**node, 'environment_id': None}], {},
                                sequence_id=sequence_id, expected_revision=definition['revision'])
        with self.assertRaises(TaskError) as error:
            self.app.dispatch('environment.delete', {'environment_id': environment})
        self.assertEqual(error.exception.code, 'SEQUENCE_ENVIRONMENT_REFERENCED')

        self.assertEqual(self.app.sequences.cancel(run_id, 'cancel-environment')['status'], 'CANCELLED')
        self.app.dispatch('environment.delete', {'environment_id': environment})
        self.assertEqual(self.app.environments.list(), [])
        self.assertEqual(self.app.sequences.run_get(run_id)['status'], 'CANCELLED')
        self.assertEqual(self.app.sequences.run_get(run_id)['snapshot']['nodes'][0]['environment_id'], environment)

    def test_child_and_referenced_task_are_protected_from_independent_deletion(self):
        task = self.task()
        self.confirm(self.step(task))
        node = {"node_id": "first", "task_id": task, "environment_id": None,
                "inputs": {}, "step_inputs": {}}
        definition = self.app.sequences.save("Protected", [node], {"type": "object"})
        started = self.app.sequences.start(definition["sequence_id"], "protected-request", {})
        import time
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            result = self.app.sequences.run_get(started["sequence_run_id"])
            if result["status"] == "SUCCEEDED":
                break
            time.sleep(0.03)
        self.assertEqual(result["status"], "SUCCEEDED")
        child_id = result["nodes"][0]["run_id"]
        with self.assertRaises(TaskError):
            self.app.runs.delete(child_id)
        self.assertEqual(self.app.tasks.clear_runs(task)['deleted_runs'], 1)
        with self.assertRaises(TaskError):
            self.app.tasks.delete(task)
        self.assertEqual(self.app.runs.get(child_id)["status"], "SUCCEEDED")

    def test_history_cleanup_deletes_owned_child_then_allows_task_deletion(self):
        task = self.task()
        self.confirm(self.step(task))
        node = {"node_id": "first", "task_id": task, "environment_id": None,
                "inputs": {}, "step_inputs": {}}
        definition = self.app.sequences.save("Cleanup", [node], {"type": "object"})
        started = self.app.sequences.start(definition["sequence_id"], "cleanup-request", {})
        import time
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            result = self.app.sequences.run_get(started["sequence_run_id"])
            if result["status"] == "SUCCEEDED":
                break
            time.sleep(0.03)
        self.assertEqual(result["status"], "SUCCEEDED")
        child_id = result["nodes"][0]["run_id"]
        self.app.sequences.run_delete(started["sequence_run_id"])
        self.assertFalse(self.app.sequences.run_list())
        self.assertFalse(any(row["run_id"] == child_id for row in self.app.runs.list()))
        self.app.sequences.delete(definition["sequence_id"], definition["revision"])
        self.app.tasks.delete(task)

    def test_failed_cleanup_keeps_child_owned_until_retry(self):
        task = self.task()
        self.confirm(self.step(task))
        node = {"node_id": "first", "task_id": task, "environment_id": None,
                "inputs": {}, "step_inputs": {}}
        definition = self.app.sequences.save("Failed cleanup", [node], {"type": "object"})
        started = self.app.sequences.start(definition["sequence_id"], "failed-cleanup", {})
        import time
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            run = self.app.sequences.run_get(started["sequence_run_id"])
            if run["status"] == "SUCCEEDED":
                break
            time.sleep(0.03)
        self.assertEqual(run["status"], "SUCCEEDED")
        child_id = run["nodes"][0]["run_id"]
        with patch.object(self.app.coordinator, "delete_run", side_effect=TaskError("INJECTED")):
            with self.assertRaises(TaskError):
                self.app.sequences.clear_runs(definition["sequence_id"])
        self.assertEqual(self.app.sequences.run_get(started["sequence_run_id"])["status"], "DELETING")
        child = next(row for row in self.app.runs.list() if row['run_id'] == child_id)
        self.assertEqual(child['sequence_run_id'], started['sequence_run_id'])
        independent = self.app.runs.create(task)['run_id']
        expected_count = len([row for row in self.app.runs.list(task) if not row['sequence_run_id']])
        self.assertEqual(self.app.tasks.clear_runs(task)['deleted_runs'], expected_count)
        self.assertFalse(self.app.runs.runs.run_exists(independent))
        self.assertTrue(self.app.runs.runs.run_exists(child_id))
        with self.assertRaises(TaskError) as error:
            self.app.runs.delete(child_id)
        self.assertEqual(error.exception.code, "SEQUENCE_CHILD_MANAGED")
        self.assertEqual(self.app.sequences.clear_runs(definition["sequence_id"])["deleted_runs"], 1)
        self.assertFalse(self.app.sequences.run_list())

    def test_cancel_releases_failed_and_paused_children_without_removing_history(self):
        import time
        from copy import deepcopy
        for status, historical in [('FAILED', False), ('FAILED', True), ('PAUSED', False), ('PAUSED', True)]:
            with self.subTest(status=status, historical=historical):
                task = self.task()
                first = self.step(task)
                self.step(task, source="async def run(ctx, inputs):\n    raise RuntimeError('isolated failure')\n")
                saved = self.app.sequences.save('Release retained child', [
                    {'node_id': 'a', 'task_id': task, 'environment_id': None, 'inputs': {}, 'step_inputs': {}}
                ], {})
                run_id = self.app.sequences.trial(saved['sequence_id'], 'release-' + saved['sequence_id'], {})['sequence_run_id']
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    combo = self.app.sequences.run_get(run_id)
                    if combo['status'] == 'BLOCKED':
                        break
                    time.sleep(.02)
                self.assertEqual(combo['status'], 'BLOCKED', combo)
                child = combo['nodes'][0]['run_id']
                self.assertEqual(self.app.runs.stored(child)['status'], 'FAILED')
                leases = self.app.runs.runs
                self.assertIsNotNone(leases.runtime_lease(child))
                if status == 'PAUSED':
                    leases.set_run_status(child, 'PAUSED')  # Isolated retained-boundary fixture.
                if historical:
                    self.app.sequences.repository.set_run_status(run_id, 'CANCELLED', stop_intent='cancel')
                before = deepcopy(self.app.runs.get(child))
                output = self.app.runs.output(child, first['step_id'])
                # A distinct retained run must keep its lease when this combination ends.
                other_task = self.task()
                other_step = self.step(other_task, source="async def run(ctx, inputs):\n    raise RuntimeError('independent failure')\n")
                other = self.app.trial_step(other_step['step_id'], {}, 'other-' + run_id)['run_id']
                self.assertEqual(self.app.runs.wait(other)['status'], 'FAILED')
                peer_definition = self.app.sequences.save('Unrelated combination', [
                    {'node_id': 'peer', 'task_id': other_task, 'environment_id': None, 'inputs': {}, 'step_inputs': {}}
                ], {})
                peer = self.app.sequences.trial(peer_definition['sequence_id'], 'peer-' + run_id, {})['sequence_run_id']
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    peer_run = self.app.sequences.run_get(peer)
                    if peer_run['status'] == 'BLOCKED':
                        break
                    time.sleep(.02)
                self.assertEqual(peer_run['status'], 'BLOCKED')
                peer_child = peer_run['nodes'][0]['run_id']
                cancelled_at = None
                for command in ('cleanup-' + run_id, 'cleanup-' + run_id, 'repeat-' + run_id):
                    result = self.app.dispatch('sequence.cancel', {'sequence_run_id': run_id, 'command_id': command})
                    self.assertEqual(result['status'], 'CANCELLED')
                    if cancelled_at is None:
                        cancelled_at = result['finished_at']
                    self.assertEqual(result['finished_at'], cancelled_at)
                    self.assertIsNone(leases.runtime_lease(child))
                    after = self.app.runs.get(child)
                    self.assertEqual(after['attempts'], before['attempts'])
                    self.assertEqual(self.app.runs.output(child, first['step_id']), output)
                    self.assertEqual(after['definition_json'], before['definition_json'])
                    self.assertIsNotNone(leases.runtime_lease(other))
                    self.assertIsNotNone(leases.runtime_lease(peer_child))
                    self.assertEqual(self.app.sequences.run_get(peer)['status'], 'BLOCKED')
                self.app.sequences.cancel(peer, 'end-peer-' + peer)
                self.app.runs.end_instance('run', other)


if __name__ == "__main__":
    import unittest
    unittest.main()
