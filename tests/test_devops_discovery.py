"""Installed entry points and strict declarations for optional devops plugins."""
from importlib.metadata import entry_points
import unittest
from taskweave.core.validation import TaskError, validate
from taskweave.plugins.registry import Registry


class DevopsDiscoveryTests(unittest.TestCase):
    def test_process_entry_point_and_contract(self):
        entries = list(entry_points(group='taskweave.plugins'))
        if not any(entry.name=='process' for entry in entries):
            self.skipTest('process extra not installed')
        factory = next(entry.load() for entry in entries if entry.name == 'process')
        plugin = factory()
        registry = Registry([plugin])
        self.assertEqual(registry.versions, {'process': '0.1.0'})
        self.assertEqual(set(registry.actions), {'process.check_environment', 'process.run', 'process.collect_artifacts'})
        self.assertFalse(registry.providers)
        self.assertIn('process.file', registry.handlers)
        self.assertIn('process.command_failure', registry.handlers)
        self.assertEqual(registry.actions['process.run'].spec.effect, 'WRITE')
        self.assertFalse(registry.actions['process.run'].spec.retry_safe)
        self.assertGreaterEqual(registry.actions['process.run'].spec.timeout_ms, 1800000)
        registry.contributions(list(registry.actions))
        for action in registry.actions.values():
            with self.subTest(action=action.spec.id), self.assertRaises(TaskError):
                validate({'unexpected': True}, action.spec.input_schema)
        self.assertIn('process.environment', plugin.authoring(list(registry.actions)).context_provider_ids)

    def test_ssh_entry_point_and_contract(self):
        entries=list(entry_points(group='taskweave.plugins'))
        if not any(entry.name=='ssh' for entry in entries):
            self.skipTest('ssh extra is not installed; use --extra ssh for its discovery check')
        factory=next(entry.load() for entry in entries if entry.name=='ssh')
        plugin=factory()
        registry=Registry([plugin])
        self.assertEqual(registry.versions,{'ssh':'0.1.0'})
        self.assertEqual(set(registry.actions),{'ssh.'+name for name in ('check_connection','exec','run_script','stat','list_directory','read_file','read_logs','checksum','upload','download','mkdir','move','remove')})
        self.assertEqual(set(registry.providers),{'ssh.connection'})
        self.assertEqual(set(registry.handlers),{'ssh.file','ssh.command_failure','ssh.transfer_failure'})
        self.assertEqual(set(registry.tools),{'ssh.inspect_server'})
        registry.contributions(list(registry.actions))
        for name,action in registry.actions.items():
            with self.subTest(action=name),self.assertRaises(TaskError):
                validate({'unexpected':True},action.spec.input_schema)
            self.assertEqual(action.spec.resource_ids,('ssh.connection',))
            if name in ('ssh.exec','ssh.run_script','ssh.upload','ssh.mkdir','ssh.move','ssh.remove'):
                self.assertEqual(action.spec.effect,'WRITE'); self.assertFalse(action.spec.retry_safe)
        self.assertIn('ssh.server',plugin.authoring(list(registry.actions)).context_provider_ids)

    def test_baota_entry_point_and_contract(self):
        entries=list(entry_points(group='taskweave.plugins'))
        names = {entry.name for entry in entries}
        self.assertNotIn('baota_dashboard', names)
        if 'bt_panel' not in names:
            self.skipTest('bt_panel extra not installed')
        plugin=next(entry.load() for entry in entries if entry.name=='bt_panel')()
        registry=Registry([plugin])
        self.assertEqual(registry.versions,{'bt_panel':'0.1.0'})
        self.assertEqual(len(registry.actions),33)
        self.assertEqual(set(registry.providers),{'bt_panel.connection'})
        self.assertEqual(set(registry.handlers),{'bt_panel.json','bt_panel.operation_failure'})
        self.assertEqual(set(registry.tools),{'bt_panel.inspect_sites'})
        registry.contributions(list(registry.actions))
        for action in registry.actions.values():
            self.assertEqual(action.spec.resource_ids,('bt_panel.connection',))
            with self.assertRaises(TaskError): validate({'unexpected':True},action.spec.input_schema)
            if action.spec.effect=='WRITE': self.assertFalse(action.spec.retry_safe)
        self.assertIn('bt_panel.site',plugin.authoring(list(registry.actions)).context_provider_ids)

    def test_wordpress_entry_point_and_contract(self):
        entries=list(entry_points(group='taskweave.plugins'))
        if not any(entry.name=='wordpress' for entry in entries):
            self.skipTest('wordpress extra not installed')
        plugin=next(entry.load() for entry in entries if entry.name=='wordpress')()
        registry=Registry([plugin])
        self.assertEqual(registry.versions,{'wordpress':'0.1.0'})
        self.assertEqual(len(registry.actions),53)
        self.assertEqual(set(registry.providers),{'wordpress.site'})
        self.assertEqual(set(registry.handlers),{'wordpress.file','wordpress.json','wordpress.operation_failure'})
        registry.contributions(list(registry.actions))
        for action in registry.actions.values():
            self.assertEqual(action.spec.resource_ids,('wordpress.site',))
            with self.assertRaises(TaskError): validate({'unexpected':True},action.spec.input_schema)
            if action.spec.effect=='WRITE': self.assertFalse(action.spec.retry_safe)

    def test_uniapp_entry_point_and_contract(self):
        entries=list(entry_points(group='taskweave.plugins'))
        self.assertTrue(any(entry.name=='uniapp' for entry in entries),'Install uniapp extra for scoped discovery')
        plugin=next(entry.load() for entry in entries if entry.name=='uniapp')();registry=Registry([plugin])
        self.assertEqual(registry.versions,{'uniapp':'0.1.0'})
        self.assertEqual(set(registry.actions),{'uniapp.'+n for n in ('inspect','build','check_artifact','run_tests','collect_report')})
        self.assertEqual(set(registry.providers),{'uniapp.project'});self.assertEqual(set(registry.handlers),{'uniapp.file','uniapp.json','uniapp.operation_failure'})
        registry.contributions(list(registry.actions))
        for name,action in registry.actions.items():
            self.assertEqual(action.spec.resource_ids,('uniapp.project',))
            with self.assertRaises(TaskError):validate({'unexpected':True},action.spec.input_schema)
            if name in ('uniapp.build','uniapp.run_tests'):self.assertEqual(action.spec.effect,'WRITE');self.assertFalse(action.spec.retry_safe)
        self.assertIn('uniapp.project',plugin.authoring(list(registry.actions)).context_provider_ids)

    def test_wechat_entry_point_and_contract(self):
        entries=list(entry_points(group='taskweave.plugins'))
        names = {entry.name for entry in entries}
        self.assertIn('miniprogram', names)
        self.assertNotIn('wechat_dev', names)
        plugin=next(entry.load() for entry in entries if entry.name=='miniprogram')()
        registry=Registry([plugin])
        from tests.test_miniprogram import NAMES,MINIMUM,RELEASE_NAMES
        self.assertEqual(registry.versions,{'miniprogram':'0.1.0'})
        self.assertEqual(set(registry.actions),{'miniprogram.'+name for name in NAMES+RELEASE_NAMES})
        self.assertEqual(set(registry.providers),{'miniprogram.simulator'})
        self.assertEqual(set(registry.handlers),{'miniprogram.file','miniprogram.image','miniprogram.json','miniprogram.operation_failure'})
        self.assertIn('miniprogram.screenshot',registry.views)
        registry.contributions(list(registry.actions))
        for action in registry.actions.values():
            valid=MINIMUM[action.name];validate(valid,action.spec.input_schema)
            with self.subTest(action=action.spec.id),self.assertRaises(TaskError):validate({**valid,'unexpected':True},action.spec.input_schema)
            if action.spec.effect=='WRITE':self.assertFalse(action.spec.retry_safe)

# Approved design action tables: process39-41/ssh51-56/baota66-71/WP85-94/uniapp106-110/wechat120-127.
APPROVED_DEVOPS_ACTIONS = {'process': ['process.check_environment', 'process.run', 'process.collect_artifacts'],
 'ssh': ['ssh.check_connection',
         'ssh.exec',
         'ssh.run_script',
         'ssh.stat',
         'ssh.list_directory',
         'ssh.read_file',
         'ssh.read_logs',
         'ssh.checksum',
         'ssh.upload',
         'ssh.download',
         'ssh.mkdir',
         'ssh.move',
         'ssh.remove'],
 'bt_panel': ['bt_panel.check_connection',
                     'bt_panel.system_status',
                     'bt_panel.list_software',
                     'bt_panel.list_php_versions',
                     'bt_panel.list_sites',
                     'bt_panel.create_site',
                     'bt_panel.configure_site',
                     'bt_panel.set_site_status',
                     'bt_panel.list_domains',
                     'bt_panel.add_domain',
                     'bt_panel.remove_domain',
                     'bt_panel.get_site_config',
                     'bt_panel.set_site_config',
                     'bt_panel.get_rewrite',
                     'bt_panel.set_rewrite',
                     'bt_panel.set_php_version',
                     'bt_panel.check_config',
                     'bt_panel.reload_service',
                     'bt_panel.list_databases',
                     'bt_panel.create_database',
                     'bt_panel.set_database_credentials',
                     'bt_panel.set_database_access',
                     'bt_panel.delete_database',
                     'bt_panel.get_certificate',
                     'bt_panel.deploy_certificate',
                     'bt_panel.request_certificate',
                     'bt_panel.renew_certificate',
                     'bt_panel.set_https',
                     'bt_panel.create_backup',
                     'bt_panel.list_backups',
                     'bt_panel.restore_backup',
                     'bt_panel.task_status',
                     'bt_panel.read_logs'],
 'wordpress': ['wordpress.check_environment',
               'wordpress.is_installed',
               'wordpress.core_download',
               'wordpress.core_install',
               'wordpress.core_update',
               'wordpress.verify_checksums',
               'wordpress.config_create',
               'wordpress.config_get',
               'wordpress.config_set',
               'wordpress.option_get',
               'wordpress.option_set',
               'wordpress.set_permalink_structure',
               'wordpress.list_themes',
               'wordpress.install_theme',
               'wordpress.activate_theme',
               'wordpress.update_theme',
               'wordpress.delete_theme',
               'wordpress.list_plugins',
               'wordpress.install_plugin',
               'wordpress.activate_plugin',
               'wordpress.deactivate_plugin',
               'wordpress.update_plugin',
               'wordpress.delete_plugin',
               'wordpress.list_posts',
               'wordpress.create_post',
               'wordpress.update_post',
               'wordpress.delete_post',
               'wordpress.list_terms',
               'wordpress.create_term',
               'wordpress.update_term',
               'wordpress.delete_term',
               'wordpress.list_menus',
               'wordpress.create_menu',
               'wordpress.delete_menu',
               'wordpress.add_menu_item',
               'wordpress.update_menu_item',
               'wordpress.delete_menu_item',
               'wordpress.list_media',
               'wordpress.import_media',
               'wordpress.update_media',
               'wordpress.delete_media',
               'wordpress.list_users',
               'wordpress.create_user',
               'wordpress.set_user_role',
               'wordpress.set_user_password',
               'wordpress.delete_user',
               'wordpress.db_export',
               'wordpress.db_import',
               'wordpress.backup',
               'wordpress.restore',
               'wordpress.search_replace',
               'wordpress.cache_flush',
               'wordpress.set_maintenance_mode'],
 'uniapp': ['uniapp.inspect',
            'uniapp.build',
            'uniapp.check_artifact',
            'uniapp.run_tests',
            'uniapp.collect_report'],
 'miniprogram': ['miniprogram.check_environment',
                'miniprogram.connect',
                'miniprogram.disconnect',
                'miniprogram.current_page',
                'miniprogram.page_stack',
                'miniprogram.navigate',
                'miniprogram.observe',
                'miniprogram.get_element',
                'miniprogram.get_page_data',
                'miniprogram.tap',
                'miniprogram.input',
                'miniprogram.scroll',
                'miniprogram.touch',
                'miniprogram.call_component_method',
                'miniprogram.assert_page',
                'miniprogram.assert_element',
                'miniprogram.assert_page_data',
                'miniprogram.wait_for',
                'miniprogram.get_storage',
                'miniprogram.set_storage',
                'miniprogram.remove_storage',
                'miniprogram.clear_storage',
                'miniprogram.mock_method',
                'miniprogram.restore_mock',
                'miniprogram.screenshot',
                'miniprogram.read_logs', 'miniprogram.preview', 'miniprogram.upload']}

class ApprovedDevopsSetTests(unittest.TestCase):
    def test_all_declared_capabilities_are_registered_and_valid(self):
        from jsonschema import Draft202012Validator
        entries={entry.name:entry for entry in entry_points(group="taskweave.plugins")}
        self.assertTrue(set(APPROVED_DEVOPS_ACTIONS)<=set(entries),"all six extras are required; no skips")
        registry=Registry([entries[name].load()() for name in APPROVED_DEVOPS_ACTIONS])
        expected={action for names in APPROVED_DEVOPS_ACTIONS.values() for action in names}
        self.assertEqual(set(registry.actions),expected)
        self.assertEqual(len(expected),135)
        self.assertEqual(registry.versions,{name:"0.1.0" for name in APPROVED_DEVOPS_ACTIONS})
        for name,action in registry.actions.items():
            with self.subTest(action=name):
                self.assertEqual(action.spec.id,name);Draft202012Validator.check_schema(action.spec.input_schema);Draft202012Validator.check_schema(action.spec.output_schema)
                self.assertEqual(action.spec.input_schema.get("additionalProperties"),False)
                self.assertTrue(set(action.spec.resource_ids)<=set(registry.providers))
        registry.contributions(sorted(expected))
        for handler in registry.handlers.values():
            self.assertEqual(handler.schema()["version"],1)
        self.assertEqual(set(registry.providers),{"ssh.connection","bt_panel.connection","wordpress.site","uniapp.project","miniprogram.simulator"})
        for plugin in registry.plugins:
            self.assertTrue(plugin.authoring(sorted(expected)).instructions)
