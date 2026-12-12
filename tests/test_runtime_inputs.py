import asyncio
import json
import tempfile
import unittest
from taskweave.application.service import Application
from tests._core_fixture import CoreFixture
from taskweave.core.validation import TaskError
from taskweave.desktop.controller import DesktopController
from taskweave.presentation.result_fields import result_fields
from taskweave.infrastructure.sqlite_storage import uid


class RuntimeInputs(unittest.TestCase):
    def test_failed_trial_allows_environment_correction_without_app_restart(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            env = app.environments.save('database', {'connection_ready': False})['environment_id']
            task = app.tasks.create('connection recovery')['task_id']
            step = app.steps.save(task, {
                'input_schema': {'type': 'object', 'properties': {'connection_ready': {'type': 'boolean'}}},
                'step_content': 'async def run(ctx, inputs):\n    if not inputs["connection_ready"]:\n        raise ValueError("connection failed")\n    return ctx.result(data={"connected": True})'})
            first = app.trial_step(step['step_id'], {}, uid(), env)
            failed = app.coordinator.wait(first['run_id'])
            self.assertEqual(failed['status'], 'FAILED')
            self.assertTrue(app.coordinator.describe_run(first['run_id'])['can_end'])
            app.environments.save('database', {'connection_ready': True}, environment_id=env)
            with self.assertRaises(TaskError) as changed:
                app.coordinator.start(first['run_id'], uid(), retry_step_id=step['step_id'])
            self.assertEqual(changed.exception.code, 'ENVIRONMENT_CHANGED')
            second = app.trial_step(step['step_id'], {}, uid(), env)
            succeeded = app.coordinator.wait(second['run_id'])
            self.assertEqual(succeeded['status'], 'SUCCEEDED', succeeded['attempts'])
            self.assertEqual(app.repositories.results.read_output(second['run_id'], step['step_id']), {'connected': True})
            self.assertEqual(app.repositories.runs.run(first['run_id'])['status'], 'FAILED')
            self.assertEqual(len(app.coordinator.describe_run(first['run_id'])['attempts']), 1)

    def test_end_failed_instance_releases_environment_before_save(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            env = app.environments.save('database', {'connection_ready': False})['environment_id']
            task = app.tasks.create('end failed instance')['task_id']
            step = app.steps.save(task, {
                'step_content': 'async def run(ctx, inputs):\n    raise ValueError("connection failed")'})
            run = app.trial_step(step['step_id'], {}, uid(), env)
            app.coordinator.wait(run['run_id'])
            app.dispatch('instance.end', {'instance_type': 'trial', 'owner_id': run['run_id']})
            ended = app.coordinator.describe_run(run['run_id'])
            self.assertEqual(ended['status'], 'CANCELLED')
            self.assertFalse(ended['can_end'])
            self.assertFalse(app.coordinator.runs.runtime_lease(run['run_id']))
            app.environments.save('database', {'connection_ready': True}, environment_id=env)
            self.assertEqual(app.environments.get(env)[0], {'connection_ready': True})

    def test_paused_run_still_protects_environment_from_changes(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            env = app.environments.save('database', {'connection_ready': True})['environment_id']
            task = app.tasks.create('active environment')['task_id']
            for name in ['first', 'second']:
                step = app.steps.save(task, {'name': name,
                    'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data={})'})
                app.confirm_step_manual(step['step_id'], step['content_hash'])
            run = app.create_run(task, environment_id=env)
            app.coordinator.start(run['run_id'], uid(), mode='NEXT')
            self.assertEqual(app.coordinator.wait(run['run_id'])['status'], 'PAUSED')
            with self.assertRaises(TaskError) as locked:
                app.environments.save('database', {'connection_ready': False}, environment_id=env)
            self.assertEqual(locked.exception.code, 'ENVIRONMENT_LOCKED')
            self.assertEqual(app.environments.get(env)[0], {'connection_ready': True})

    def test_single_trial_explicit_inputs_override_step_defaults(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            env = app.environments.save('local', {'refresh': False, 'number': 9})['environment_id']
            task = app.tasks.create('single trial defaults', input_schema={
                'type': 'object', 'properties': {'refresh': {'type': 'boolean', 'default': False}}})['task_id']
            step = app.steps.save(task, {
                'input_schema': {'type': 'object', 'additionalProperties': False,
                    'properties': {'refresh': {'type': 'boolean', 'default': False},
                                   'number': {'type': 'integer', 'default': 10},
                                   'note': {'type': 'string', 'default': 'default'}}},
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)'})
            for supplied, expected in [
                ({'refresh': True, 'number': 0, 'note': ''}, {'refresh': True, 'number': 0, 'note': ''}),
                ({}, {'refresh': False, 'number': 10, 'note': 'default'}),
            ]:
                with self.subTest(supplied=supplied):
                    command = uid()
                    run = app.trial_step(step['step_id'], supplied, command, env, continue_session=True)
                    done = app.coordinator.wait(run['run_id'])
                    self.assertEqual(done['status'], 'SUCCEEDED', done['attempts'])
                    self.assertEqual(app.repositories.results.read_output(run['run_id'], step['step_id']), expected)
                    self.assertEqual(json.loads(done['attempts'][0]['input_summary_json']), expected)
                    self.assertEqual(app.trial_step(step['step_id'], supplied, command, env)['run_id'], run['run_id'])

    def test_single_trial_invalid_explicit_value_is_not_replaced_by_default(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.tasks.create('invalid explicit input')['task_id']
            step = app.steps.save(task, {
                'input_schema': {'type': 'object', 'properties': {'refresh': {'type': 'boolean', 'default': False}}},
                'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)'})
            with self.assertRaises(TaskError):
                app.trial_step(step['step_id'], {'refresh': 'invalid'}, uid())

    def test_incremental_event_pages_are_isolated_bounded_and_compatible(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task, _, _ = self.setup_task(app)
            a = app.create_run(task, defer_inputs=True)['run_id']
            b = app.create_run(task, defer_inputs=True)['run_id']
            for number in range(7):
                app.runs.runs.event(a, 'Fixture', {'number': number})
                app.runs.runs.event(b, 'OtherRun', {})
            rows, cursor = [], 0
            while True:
                result = app.dispatch('run.events.page', {'run_id': a, 'after': cursor, 'limit': 3})
                self.assertLessEqual(len(result['events']), 3)
                self.assertTrue(all(event['run_id'] == a for event in result['events']))
                rows.extend(result['events'])
                cursor = result['cursor']
                if not result['has_more']:
                    break
            original = app.dispatch('run.events', {'run_id': a})
            self.assertEqual([r['event_id'] for r in rows], [r['event_id'] for r in original])
            self.assertEqual(app.dispatch('run.events.page', {'run_id': a, 'after': cursor})['events'], [])
            with self.assertRaises(TaskError):
                app.dispatch('run.events.page', {'run_id': a, 'limit': 1001})

    def test_run_list_revision_tracks_events_without_reading_full_details(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task, first, second = self.setup_task(app)
            run = app.create_run(task, defer_inputs=True)
            before = app.dispatch('run.list', {})[0]
            app.runs.runs.event(run['run_id'], 'FixtureChanged', {})
            after = app.dispatch('run.list', {})[0]
            self.assertNotEqual(before['event_revision'], after['event_revision'])
            self.assertNotIn('definition_json', after)
            self.assertNotIn('attempts', after)

    def test_waiting_request_identity_is_checked_atomically_before_writing_inputs(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task, first, second = self.setup_task(app)
            run = app.create_run(task, defer_inputs=True)
            app.coordinator.start(run['run_id'], uid())
            paused = app.coordinator.wait(run['run_id'])
            request = json.loads(paused['request_json'])
            old_id = request['waiting_input']['id']
            request['waiting_input']['id'] = replacement = uid()
            app.runs.runs.update_run_request(run['run_id'], json.dumps(request))
            with self.assertRaises(TaskError) as error:
                app.dispatch('run.inputs', {'run_id': run['run_id'], 'command_id': uid(),
                    'inputs': {'org': 'stale'}, 'expected_input_id': old_id})
            self.assertEqual(error.exception.code, 'INPUT_REQUEST_STALE')
            self.assertEqual(app.runs.request(run['run_id'])['waiting_input']['id'], replacement)
            self.assertNotIn('org', app.runs.input_values(run['run_id'])['task'])
            app.dispatch('run.inputs', {'run_id': run['run_id'], 'command_id': uid(),
                'inputs': {'org': 'current'}, 'expected_input_id': replacement})
            self.assertEqual(app.runs.input_values(run['run_id'])['task']['org'], 'current')

    def setup_task(self, app):
        task=app.repositories.tasks.create_task('human inputs',{'type':'object','properties':{'org':{'type':'string'}},'required':['org']})['task_id']
        first=app.repositories.steps.save_step(task,{'name':'first','step_content':'async def run(ctx, inputs):\n    return ctx.result(data={"org": inputs["org"]})'})
        second=app.repositories.steps.save_step(task,{'name':'second','input_schema':{'type':'object','properties':{'number':{'type':'integer'}},'required':['number']},'step_content':'async def run(ctx, inputs):\n    return ctx.result(data={"number": inputs["number"], "org":inputs["org"]})'})
        for step in [first,second]:
            app.confirm_step_manual(step['step_id'],step['content_hash'])
        return task,first,second

    def test_missing_task_and_step_inputs_pause_before_actions_and_resume_same_run(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task,first,second=self.setup_task(app)
            with self.assertRaises(TaskError):
                app.create_run(task)  # Existing callers retain strict creation semantics.
            run=app.create_run(task,defer_inputs=True)
            app.coordinator.start(run['run_id'],uid(),mode='UNTIL',target_step_id=second['step_id'])
            paused=app.coordinator.wait(run['run_id'])
            self.assertEqual(paused['status'],'PAUSED')
            self.assertFalse(paused['attempts'])
            self.assertEqual(json.loads(paused['request_json'])['waiting_input']['scope'],'task')
            command=uid()
            app.dispatch('run.inputs',{'run_id':run['run_id'],'command_id':command,'inputs':{'org':'one'}})
            app.dispatch('run.inputs',{'run_id':run['run_id'],'command_id':command,'inputs':{'org':'one'}})
            app.coordinator.start(run['run_id'],uid(),mode='UNTIL',target_step_id=second['step_id'])
            paused=app.coordinator.wait(run['run_id'])
            self.assertEqual(paused['status'],'PAUSED')
            self.assertEqual(len(paused['attempts']),1)
            self.assertEqual(paused['attempts'][0]['step_id'],first['step_id'])
            self.assertEqual(json.loads(paused['request_json'])['waiting_input']['step_id'],second['step_id'])
            pid=app.coordinator.process.pid
            with self.assertRaises(TaskError):
                app.coordinator.provide_inputs(run['run_id'],uid(),{'number':'wrong'})
            app.coordinator.provide_inputs(run['run_id'],uid(),{'number':8})
            app.coordinator.start(run['run_id'],uid(),mode='UNTIL',target_step_id=second['step_id'])
            self.assertEqual(app.coordinator.wait(run['run_id'])['status'],'SUCCEEDED')
            self.assertEqual(app.coordinator.process.pid,pid)
            self.assertEqual(app.repositories.results.read_output(run['run_id'],second['step_id']),{'number':8,'org':'one'})
            self.assertEqual(len(app.repositories.runs.run_details(run['run_id'])['attempts']),2)
            app.coordinator.restart(run['run_id'],uid(),second['step_id'],start_step_id=second['step_id'])
            partial=app.coordinator.wait(run['run_id'])
            self.assertEqual(partial['status'],'PAUSED')
            self.assertEqual(json.loads(partial['request_json'])['waiting_input']['step_id'],second['step_id'])
            self.assertEqual(len(partial['attempts']),1)
            app.coordinator.restart(run['run_id'],uid(),second['step_id'])
            restarted=app.coordinator.wait(run['run_id'])
            self.assertEqual(restarted['status'],'PAUSED')
            self.assertEqual(json.loads(restarted['request_json'])['waiting_input']['scope'],'task')
            self.assertEqual(json.loads(restarted['request_json'])['step_inputs'], {})

    def test_bound_required_result_is_not_requested_as_manual_input(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task,first,second=self.setup_task(app)
            second=app.repositories.steps.save_step(task,{**second,
                'input_schema':{'type':'object','properties':{'number':{'type':'integer'},'id':{'type':'string'}},'required':['number','id']},
                'bindings':{'id':{'ref':{'source':'step','step_id':first['step_id'],'pointer':'/org'}}}},second['step_id'],second['content_hash'])
            app.confirm_step_manual(second['step_id'],second['content_hash'])
            run=app.create_run(task,{'org':'one'})
            app.coordinator.start(run['run_id'],uid())
            paused=app.coordinator.wait(run['run_id'])
            waiting=json.loads(paused['request_json'])['waiting_input']
            self.assertEqual(waiting['schema']['required'],['number'])
            self.assertNotIn('id',waiting['schema']['properties'])
            self.assertNotIn('id',waiting['values'])  # Bound result stays in the task DB.
            app.coordinator.provide_inputs(run['run_id'],uid(),{'number':4})
            app.coordinator.start(run['run_id'],uid())
            self.assertEqual(app.coordinator.wait(run['run_id'])['status'],'SUCCEEDED')

    def test_flow_trial_uses_task_inputs_and_only_current_step_override(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task,first,second=self.setup_task(app)
            command=uid()
            run=app.trial_flow(second['step_id'],{'org':'trial'},command,step_inputs={second['step_id']:{'number':5}})
            done=app.coordinator.wait(run['run_id'])
            self.assertEqual(done['status'],'SUCCEEDED',done)
            self.assertEqual(app.repositories.results.read_output(run['run_id'],second['step_id']),{'number':5,'org':'trial'})
            repeated=app.trial_flow(second['step_id'],{'org':'trial'},command,step_inputs={second['step_id']:{'number':5}})
            self.assertEqual(repeated['run_id'],run['run_id'])

    def test_dependency_choices_use_actual_successful_result_and_escape_json_paths(self):
        fields=result_fields({'a/b':{'~key':'base64'},'items':[2]})
        self.assertIn('/a~1b/~0key',fields)
        self.assertEqual(fields['/items/0']['type'],'integer')
        self.assertEqual(len(result_fields(dict.fromkeys(range(200),'x'),limit=8)),8)
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task=app.repositories.tasks.create_task('dependency')['task_id']
            first=app.repositories.steps.save_step(task,{'step_content':'async def run(ctx, inputs):\n    return ctx.result(data={"image_base64":"observed"})'})
            run=app.trial_step(first['step_id'],{},uid())
            app.coordinator.wait(run['run_id'])
            controller=DesktopController(app)
            self.assertEqual(asyncio.run(controller.previous_result(task,first['step_id'])),{'image_base64':'observed'})
            second=app.repositories.steps.save_step(task,{'input_schema':{'type':'object','properties':{'image_base64':{'type':'string'}},'required':['image_base64']},'bindings':{'image_base64':{'ref':{'source':'step','step_id':first['step_id'],'output':'data','pointer':'/image_base64'}}},'step_content':'async def run(ctx, inputs):\n    return ctx.result(data=inputs)'})
            current=asyncio.run(controller.trial(second,{}))
            self.assertEqual(app.coordinator.wait(current['run_id'])['status'],'SUCCEEDED')
            self.assertEqual(app.repositories.results.read_output(current['run_id'],second['step_id'])['image_base64'],'observed')

    def test_partial_restart_preserves_prefix_and_clears_suffix(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('rerun')['task_id']
            steps = [app.repositories.steps.save_step(task, {'name':str(i), 'step_content':f'async def run(ctx, inputs):\n    return ctx.result(data={{"value":{i}}})'}) for i in range(3)]
            env = app.repositories.environments.save_environment('other', {'x':'y'})['environment_id']
            for step in steps:
                app.confirm_step_manual(step['step_id'], step['content_hash'])
            run = app.create_run(task, environment_id=env)
            rid = run['run_id']
            app.coordinator.start(rid, uid())
            original = app.coordinator.wait(rid)
            prefix = original['attempts'][0]['attempt_id']
            worker_pid = app.coordinator.process.pid
            command = uid()
            app.coordinator.restart(rid, command, steps[1]['step_id'], start_step_id=steps[1]['step_id'])
            updated = app.coordinator.wait(rid)
            self.assertEqual(updated['attempts'][0]['attempt_id'], prefix)
            self.assertEqual(app.coordinator.process.pid, worker_pid)
            self.assertEqual(len(updated['attempts']), 2)
            self.assertEqual(app.repositories.results.read_output(rid, steps[0]['step_id']), {'value':0})
            with self.assertRaises(TaskError):
                app.repositories.results.read_output(rid, steps[2]['step_id'])
            app.coordinator.restart(rid, command, steps[1]['step_id'], start_step_id=steps[1]['step_id'])
            self.assertEqual(len(app.coordinator.wait(rid)['attempts']), 2)
            app.coordinator.control(rid, uid(), 'abandon')
            app.repositories.environments.save_environment('updated', {'x':'z'}, environment_id=env)
            self.assertTrue(all(s['validation_state']=='VALIDATED' for s in app.repositories.steps.steps(task)))

    def test_flow_repair_feedback_uses_this_failed_run(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task = app.repositories.tasks.create_task('flow feedback')['task_id']
            app.repositories.steps.save_step(task, {'name':'open', 'step_content':'async def run(ctx, inputs):\n    return ctx.result(data={"opened":True})'})
            second = app.repositories.steps.save_step(task, {'name':'fail', 'step_content':'async def run(ctx, inputs):\n    raise ValueError("THIS_FLOW_FAILURE")'})
            run = app.trial_flow(second['step_id'], {}, uid())
            failed = app.coordinator.wait(run['run_id'])
            self.assertEqual(failed['status'], 'FAILED')
            feedback = asyncio.run(DesktopController(app).trial_feedback(run['run_id'], second['step_id']))
            self.assertIn('THIS_FLOW_FAILURE', json.dumps(feedback))
            self.assertTrue(all(event['run_id']==run['run_id'] for event in feedback['trial_logs']))

    def test_delete_one_execution_preserves_task_and_other_results(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task=app.repositories.tasks.create_task('delete run')['task_id']
            step=app.repositories.steps.save_step(task, {'step_content':'async def run(ctx, inputs):\n    return ctx.result(data={"value":1})'})
            app.confirm_step_manual(step['step_id'],step['content_hash'])
            runs=[]
            for _ in range(2):
                run=app.create_run(task)
                app.coordinator.start(run['run_id'], uid())
                app.coordinator.wait(run['run_id'])
                app.coordinator.control(run['run_id'],uid(),'abandon')
                runs.append(run['run_id'])
            app.dispatch('run.delete',{'run_id':runs[0]})
            self.assertFalse(app.storage.query('SELECT 1 FROM task_runs WHERE run_id=?',(runs[0],)))
            self.assertEqual(app.repositories.results.read_output(runs[1],step['step_id']), {'value':1})
            self.assertEqual(app.repositories.tasks.task(task)['name'], 'delete run')

    def test_pending_popup_reads_local_inputs_not_public_summary(self):
        from unittest.mock import MagicMock, patch
        from taskweave.desktop.workbench import Workbench
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            task,first,second=self.setup_task(app)
            run=app.create_run(task,defer_inputs=True)
            app.coordinator.start(run['run_id'],uid())
            paused=app.coordinator.wait(run['run_id'])
            self.assertNotIn('inputs_json',paused)
            bench=object.__new__(Workbench)
            bench.task_id=task
            bench.controller=DesktopController(app)
            bench.button=MagicMock()
            from taskweave.desktop.components.run_inputs import RunInputDialog
            from taskweave.desktop.state import RunInputState
            bench.run_input_dialog=RunInputDialog(
                bench.controller, RunInputState(), bench.button, bench.trial_variables, lambda:None,
                identity=lambda run_id: ("run", run_id), apply_inputs=lambda *_: None,
                invalidate_signatures=lambda *_: None,
            )
            fake=MagicMock()
            fake.dialog.return_value.is_deleted=False
            with patch('taskweave.desktop.components.run_inputs.ui',fake),patch('taskweave.desktop.components.trial_inputs.ui',fake),patch('taskweave.desktop.forms.ui',fake):
                asyncio.run(bench.pending_inputs(paused))
                asyncio.run(bench.pending_inputs(paused))
                self.assertEqual(fake.dialog.call_count,0)
                open_entry=bench.button.call_args.args[1]
                asyncio.run(open_entry())
                asyncio.run(open_entry())
                self.assertEqual(fake.dialog.call_count,1)
            titles=[call.args[0] for call in fake.expansion.call_args_list]
            self.assertEqual(titles,['环境变量 · 只读','任务变量 · 本次运行输入','步骤变量与依赖 · 本次步骤输入'])

    def test_combined_first_inputs_and_default_environment_persistence(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            controller=DesktopController(app)
            env=app.repositories.environments.save_environment('uat',{})['environment_id']
            asyncio.run(controller.set_default_environment(env))
            self.assertEqual(asyncio.run(DesktopController(app).default_environment()),env)
            task=app.repositories.tasks.create_task('combined',{'type':'object','properties':{'org':{'type':'string'}},'required':['org']})['task_id']
            step=app.repositories.steps.save_step(task,{'input_schema':{'type':'object','properties':{'first':{'type':'integer'}},'required':['first']},'step_content':'async def run(ctx, inputs):\n    return ctx.result(data=inputs)'})
            app.confirm_step_manual(step['step_id'],step['content_hash'])
            run=app.create_run(task,defer_inputs=True)
            app.coordinator.start(run['run_id'],uid())
            waiting=app.coordinator.wait(run['run_id'])
            self.assertEqual(json.loads(waiting['request_json'])['waiting_input']['scope'],'task')
            app.coordinator.provide_inputs(run['run_id'],uid(),{'org':'one'},step_inputs={step['step_id']:{'first':7}})
            app.coordinator.start(run['run_id'],uid())
            done=app.coordinator.wait(run['run_id'])
            self.assertEqual(done['status'],'SUCCEEDED')
            self.assertEqual(app.repositories.results.read_output(run['run_id'],step['step_id']), {'org':'one','first':7})


class ExecutionPrefillTests(CoreFixture):
    def make_run(self, supplied=None):
        task = self.task()
        step = self.step(task, input_schema={'type': 'object', 'properties': {'value': {'type': 'string'}}, 'required': ['value']})
        self.app.confirm_step_manual(step['step_id'], step['content_hash'])
        run = self.app.runs.create(task, defer_inputs=True, step_inputs={step['step_id']: supplied or {}})
        return run['run_id'], step['step_id']

    def test_saved_prefills_replace_clear_and_survive_restart(self):
        rid, sid = self.make_run({'value': 'old'})
        self.app.runs.save_prefills(rid, uid(), {}, {sid: {'value': 'new'}})
        self.assertEqual(self.app.runs.prefills(rid)['steps'][sid], {'value': 'new'})
        self.app.runs.start(rid, uid())
        self.assertEqual(self.app.runs.wait(rid)['status'], 'SUCCEEDED')
        self.app.runs.restart(rid, uid(), sid)
        self.assertEqual(self.app.runs.wait(rid)['status'], 'SUCCEEDED')
        self.assertEqual(self.app.runs.output(rid, sid), {'value': 'new'})
        self.app.runs.save_prefills(rid, uid(), {}, {})
        self.app.runs.restart(rid, uid(), sid)
        self.assertEqual(self.app.runs.wait(rid)['status'], 'PAUSED')
        self.assertEqual(self.app.runs.prefills(rid)['steps'], {})

    def test_temporary_input_is_requested_again_after_restart(self):
        rid, sid = self.make_run()
        self.app.runs.start(rid, uid())
        self.assertEqual(self.app.runs.wait(rid)['status'], 'PAUSED')
        self.app.runs.provide_inputs(rid, uid(), {'value': 'temporary'})
        self.app.runs.start(rid, uid())
        self.assertEqual(self.app.runs.wait(rid)['status'], 'SUCCEEDED')
        self.app.runs.restart(rid, uid(), sid)
        self.assertEqual(self.app.runs.wait(rid)['status'], 'PAUSED')

    def test_saved_prefills_survive_application_reopen(self):
        rid, sid = self.make_run()
        self.app.runs.save_prefills(rid, uid(), {}, {sid: {'value': 'persisted'}})
        self.app.close()
        self.app = Application(self.home, registry_factory='tests._plugin_fixture:build_registry')
        self.assertEqual(self.app.runs.prefills(rid), {'task': {}, 'steps': {sid: {'value': 'persisted'}}})
        self.app.runs.start(rid, uid())
        self.assertEqual(self.app.runs.wait(rid)['status'], 'SUCCEEDED')
        self.assertEqual(self.app.runs.output(rid, sid), {'value': 'persisted'})
