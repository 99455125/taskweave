"""Display metadata survives reopening without changing dependency data."""
import tempfile
import unittest
from taskweave.application.service import Application
from taskweave.infrastructure.sqlite_storage import uid
from taskweave.core.validation import TaskError
from taskweave.core.result_views import validate_views, BUILTIN_VIEWS


class ResultViews(unittest.TestCase):
    def test_image_view_can_reference_saved_output_without_wrapping_scalar_data(self):
        from taskweave.core.ports import ResultRequest
        output = ResultRequest('image.handler', 'page', {})
        validate_views(7, [{'title': '截图', 'renderer': 'core.image', 'output': 'page'}],
                       BUILTIN_VIEWS, [output])
        for view in [
            {'title': '截图', 'renderer': 'core.image', 'output': 'missing'},
            {'title': '截图', 'renderer': 'core.image', 'output': 'page', 'pointer': ''},
            {'title': '截图', 'renderer': 'core.json', 'output': 'page'},
        ]:
            with self.assertRaises(TaskError):
                validate_views(7, [view], BUILTIN_VIEWS, [output])

    def test_saved_views_and_dependency_output_survive_reopen(self):
        with tempfile.TemporaryDirectory() as home:
            with Application(home) as app:
                task = app.repositories.tasks.create_task('展示')['task_id']
                step = app.repositories.steps.save_step(task, {'step_content': '''async def run(ctx, inputs):
    return ctx.result(data={"order_no": "001", "report": {"columns": [{"key": "status", "label": "状态"}], "rows": [{"status": "ok"}]}}, views=[{"title": "记录数据", "renderer": "core.table", "pointer": "/report"}])'''})
                run = app.trial_step(step['step_id'], {}, uid())
                finished = app.coordinator.wait(run['run_id'])
                self.assertEqual(finished['status'], 'SUCCEEDED', finished)
                ref = app.repositories.runs.run_details(run['run_id'])['results'][0]
                self.assertEqual(app.repositories.results.read_output(run['run_id'], step['step_id'], 'data', app.registry)['order_no'], '001')
            with Application(home) as app:
                saved = app.repositories.results.read_result(ref['result_id'], app.registry)
                self.assertEqual(saved['views'][0]['title'], '记录数据')
                self.assertEqual(saved['data']['report']['rows'][0]['status'], 'ok')
                self.assertEqual(saved['name'], 'data')

    def test_invalid_renderer_and_pointer_are_rejected(self):
        for view in [{'title': 'x', 'renderer': 'missing', 'pointer': ''}, {'title': 'x', 'renderer': 'core.table', 'pointer': '/missing'}]:
            with self.assertRaises(TaskError):
                validate_views({}, [view], BUILTIN_VIEWS)
