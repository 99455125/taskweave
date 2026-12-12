import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from taskweave.application.service import Application
from taskweave.core.validation import TaskError, automatic_inputs
from taskweave.desktop.forms import SchemaEditor, ValueForm
from taskweave.infrastructure.sqlite_storage import uid

class VariablesTests(unittest.TestCase):
    def test_local_environment_task_defaults_and_trials_without_bindings(self):
        before = dict(os.environ)
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            environment = app.repositories.environments.save_environment('本地', {'loginurl':'https://example.test/login', 'orgcode':'env-code', 'orgsecret':'test-local-secret'})['environment_id']
            task = app.repositories.tasks.create_task('登录参数', {'type':'object','properties': {'orgcode':{'type':'string','default':'task-code'}, 'orgsecret':{'type':'string','default':'task-secret'}}})['task_id']
            source = '''async def run(ctx, inputs):
    assert inputs["loginurl"] == "https://example.test/login"
    assert inputs["orgcode"] == "task-code"
    assert inputs["orgsecret"] == "task-secret"
    return ctx.result(data={"parameters_ok": True})
'''
            step = app.repositories.steps.save_step(task, {'step_content':source})
            app.confirm_step_manual(step['step_id'],step['content_hash'],environment)
            formal = app.create_run(task, {}, environment)
            app.coordinator.start(formal['run_id'], uid())
            self.assertEqual(app.coordinator.wait(formal['run_id'])['status'], 'SUCCEEDED')
            app.coordinator.control(formal['run_id'], uid(), 'abandon')
            trial = app.trial_step(step['step_id'], {}, uid(), environment)
            self.assertEqual(app.coordinator.wait(trial['run_id'])['status'], 'SUCCEEDED')
            prompt = app.dispatch('step.generate', {'step_id':step['step_id'], 'expected_hash':step['content_hash'], 'environment_id':environment,'export_only':True})['prompt']
            self.assertIn('orgsecret', prompt)
            self.assertIn('available_variables', prompt)
        self.assertEqual(dict(os.environ), before)

    def test_declared_required_task_variable_can_come_from_environment(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            env = app.repositories.environments.save_environment('local', {'loginurl':'https://example.test'})['environment_id']
            task = app.repositories.tasks.create_task('env task', {'type':'object','properties':{'loginurl':{'type':'string'}},'required':['loginurl'],'additionalProperties':False})['task_id']
            step = app.repositories.steps.save_step(task, {'step_content':'async def run(ctx, inputs):\n    return ctx.result(data={"url": inputs["loginurl"]})'})
            app.confirm_step_manual(step['step_id'],step['content_hash'],env)
            run = app.create_run(task, {}, env)
            self.assertEqual(json.loads(app.repositories.runs.run(run['run_id'])['inputs_json'])['loginurl'], 'https://example.test')

    def test_environment_change_updates_defaults_and_preserves_edits(self):
        form = object.__new__(ValueForm)
        form.schema = {'properties':{'url':{'type':'string'},'code':{'type':'string'}}}
        url, code = SimpleNamespace(value='old-url'), SimpleNamespace(value='edited-code')
        form.controls = {'url':('string',url),'code':('string',code)}
        form.defaults = {'url':'old-url','code':'old-code'}
        form.apply_defaults({'url':'new-url','code':'new-code'})
        self.assertEqual(url.value,'new-url')
        self.assertEqual(code.value,'edited-code')

    def test_value_form_rejects_empty_required_string(self):
        form = object.__new__(ValueForm)
        form.schema = {
            'type': 'object',
            'properties': {'url': {'type': 'string'}},
            'required': ['url'],
        }
        form.controls = {'url': ('string', SimpleNamespace(value=''))}
        with self.assertRaisesRegex(TaskError, 'url 为必录项'):
            form.values()

    def test_input_precedence_and_closed_schema(self):
        schema={'type':'object','properties':{'x':{'type':'string'}},'additionalProperties':False}
        self.assertEqual(automatic_inputs(schema, {'x':'env','extra':1}, {'x':'task'}, {'x':'step'}), {'x':'step'})

    def test_step_default_overrides_task_and_environment(self):
        schema={'type':'object','properties':{'x':{'type':'string','default':'step'}},'additionalProperties':False}
        self.assertEqual(automatic_inputs(schema, {'x':'env'}, {'x':'task'}, {}), {'x':'step'})

    def test_empty_parameter_rows_do_not_block_saving(self):
        editor=object.__new__(SchemaEditor)
        editor.original={'type':'object','properties':{}}
        def row(name,default='',description=''):
            return (SimpleNamespace(value=name),SimpleNamespace(value='string'),SimpleNamespace(value=default),SimpleNamespace(value=description),SimpleNamespace(value=False),{'type':'string'})
        editor.rows=[row(''),row('loginurl','https://example.test')]
        self.assertEqual(list(editor.schema()['properties']), ['loginurl'])

    def test_parameter_description_is_persisted_in_schema(self):
        editor=object.__new__(SchemaEditor)
        editor.original={'type':'object','properties':{}}
        editor.rows=[(
            SimpleNamespace(value='org_code'), SimpleNamespace(value='string'),
            SimpleNamespace(value=''), SimpleNamespace(value='登录机构代码'),
            SimpleNamespace(value=True), {'type':'string'},
        )]
        schema=editor.schema()
        self.assertEqual(schema['properties']['org_code']['description'], '登录机构代码')
        self.assertEqual(schema['required'], ['org_code'])

    def test_environment_variable_descriptions_are_persisted(self):
        with tempfile.TemporaryDirectory() as home, Application(home) as app:
            saved=app.repositories.environments.save_environment('uat', {'org_code':'000027'}, descriptions={'org_code':'登录机构代码'})
            row=next(item for item in app.repositories.environments.list_environments() if item['environment_id']==saved['environment_id'])
            self.assertEqual(json.loads(row['descriptions_json']), {'org_code':'登录机构代码'})


class ManualInputPriorityTests(unittest.TestCase):
    task_schema = {'type': 'object', 'properties': {
        'final_action': {'type': 'string', 'default': 'task-default'},
        'audit_action': {'type': 'string', 'default': 'task-audit'},
        'return_level': {'type': 'integer', 'default': 2},
        'enabled': {'type': 'boolean', 'default': True},
        'audit_comment': {'type': 'string', 'default': 'task-comment'}}}
    step_schema = {'type': 'object', 'properties': {
        'final_action': {'type': 'string', 'default': 'save'},
        'audit_action': {'type': 'string', 'default': 'step-audit'},
        'return_level': {'type': 'integer', 'default': 1},
        'enabled': {'type': 'boolean', 'default': True},
        'audit_comment': {'type': 'string', 'default': 'step-comment'}}}

    def test_supported_execution_entries_preserve_manual_priority(self):
        from taskweave.presentation.debug import TrialInputDraft
        manual = {'final_action': 'submit', 'audit_action': 'return', 'return_level': 0,
                  'enabled': False, 'audit_comment': ''}
        local = {'final_action': 'save', 'audit_action': 'step-audit', 'return_level': 1,
                 'enabled': True, 'audit_comment': 'step-comment'}
        for mode in ('formal', 'flow_trial', 'single_trial', 'structured'):
            for task_values, step_values, expected in (({}, {}, local), (manual, {}, manual),
                    (manual, local, local), (local, manual, manual), ({'final_action': 'task-default'}, {}, {**local, 'final_action': 'task-default'})):
                with self.subTest(mode=mode, task=task_values, step=step_values), tempfile.TemporaryDirectory() as home, Application(home) as app:
                    task = app.repositories.tasks.create_task('priority', self.task_schema)['task_id']
                    step = app.repositories.steps.save_step(task, {'input_schema': self.step_schema,
                        'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)'})
                    app.confirm_step_manual(step['step_id'], step['content_hash'])
                    if mode == 'single_trial':
                        draft = TrialInputDraft()
                        draft.task.configure(self.task_schema, {})
                        draft.step.configure(self.step_schema, {})
                        draft.task.apply(task_values)
                        draft.step.apply(step_values)
                        run = app.steps.trial(step['step_id'], draft.manual_values(), uid())
                    elif mode == 'flow_trial':
                        run = app.steps.trial_flow(step['step_id'], task_values, uid(), step_inputs={step['step_id']: step_values})
                    else:
                        if mode == 'structured':
                            app.tasks.save_flow(task, {'version': 2, 'root': {'id': 'root', 'kind': 'sequence', 'children': [
                                {'id': 'each', 'kind': 'foreach', 'name': '列表遍历', 'items': {'literal': [1]}, 'body': {'id': 'body', 'kind': 'sequence', 'children': [
                                    {'id': step['step_id'], 'kind': 'action', 'step_id': step['step_id']} ]}}]}}, app.repositories.tasks.definition_hash(task))
                        run = app.runs.create(task, task_values, step_inputs={step['step_id']: step_values})
                        app.runs.start(run['run_id'], uid())
                    done = app.runs.wait(run['run_id'])
                    self.assertEqual(done['status'], 'SUCCEEDED', done)
                    result = app.runs.output(run['run_id'], step['step_id'])
                    self.assertEqual(result, [expected] if mode == 'structured' else expected)

    def test_explicit_step_equal_to_default_is_not_discarded(self):
        from taskweave.presentation.startup_inputs import StartupInputDraft
        draft = StartupInputDraft()
        draft.configure(self.task_schema, [{'step_id': 'step', 'input_schema': self.step_schema}], {})
        self.assertEqual(draft.task_values(), {})
        self.assertEqual(draft.step_values(), {})
        draft.task.change('final_action', 'submit')
        draft.steps['step'].change('final_action', 'save')
        self.assertEqual(draft.task_values(), {'final_action': 'submit'})
        self.assertEqual(draft.step_values(), {'step': {'final_action': 'save'}})

    def test_task_pause_supplement_is_manual_and_binding_still_wins(self):
        for binding in ({}, {'final_action': {'literal': 'bound'}}):
            with self.subTest(binding=binding), tempfile.TemporaryDirectory() as home, Application(home) as app:
                task = app.repositories.tasks.create_task('pause', {'type': 'object', 'properties': {'final_action': {'type': 'string'}}, 'required': ['final_action']})['task_id']
                step = app.repositories.steps.save_step(task, {'input_schema': {'type': 'object', 'properties': {'final_action': {'type': 'string', 'default': 'save'}}},
                    'bindings': binding, 'step_content': 'async def run(ctx, inputs):\n    return ctx.result(data=inputs)'})
                app.confirm_step_manual(step['step_id'], step['content_hash'])
                rid = app.runs.create(task, defer_inputs=True)['run_id']
                app.runs.start(rid, uid())
                self.assertEqual(app.runs.wait(rid)['status'], 'PAUSED')
                app.runs.provide_inputs(rid, uid(), {'final_action': 'submit'})
                app.runs.start(rid, uid())
                self.assertEqual(app.runs.wait(rid)['status'], 'SUCCEEDED')
                self.assertEqual(app.runs.output(rid, step['step_id'])['final_action'], 'bound' if binding else 'submit')
