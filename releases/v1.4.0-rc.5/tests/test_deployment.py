import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

PACKAGE=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('dual_deploy',PACKAGE/'deploy.py')
deploy=importlib.util.module_from_spec(spec);spec.loader.exec_module(deploy)

class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)/'root';self.site=Path(self.tmp.name)/'site'
        for src,target,baseline in deploy.sources(self.root,self.site):
            if baseline.exists():
                target.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(baseline,target)
        self.config=self.root/'data/config/astrbot_plugin_task_workspace_config.json'
        self.config.parent.mkdir(parents=True,exist_ok=True)
        self.original={'enabled':True,'allowed_sessions':['test:FriendMessage:admin'],'default_permission':'read-only','unrelated':'preserve'}
        scope = {'kind':'user','platform':'test','bot':'test-bot','user_id':'admin'}
        self.original['cid_policy'] = {'access': {
            'super_admins': [scope], 'workspace_owners': [],
            'admissions': [{'target': scope, 'enabled': True}]}}
        self.config.write_text(json.dumps(self.original))
        self.core_config = self.root / 'data/cmd_config.json'
        self.core_config.write_text(json.dumps({'platform_settings': {
            'enable_id_white_list': True,
            'id_whitelist': self.original['allowed_sessions']}}))
        self.db=self.root/'data/plugin_data/astrbot_plugin_task_workspace/task_workspace.db'
        self.db.parent.mkdir(parents=True,exist_ok=True)
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE sentinel(value TEXT)');conn.execute("INSERT INTO sentinel VALUES('before')")
        self.core_db = self.root/'data/data_v4.db'
        with sqlite3.connect(self.core_db) as conn:
            conn.execute('CREATE TABLE sentinel(value TEXT)');conn.execute("INSERT INTO sentinel VALUES('core-before')")

    def tearDown(self):self.tmp.cleanup()

    def test_apply_and_complete_rollback(self):
        deploy.preflight(self.root,self.site)
        with patch.object(deploy,'ensure_stopped'):
            deploy.apply(self.root,self.site)
        config=json.loads(self.config.read_text(encoding='utf-8-sig'))
        self.assertEqual(config['default_permission'],'read-only')
        self.assertEqual(config['unrelated'],'preserve')
        self.assertTrue((self.site/'astrbot/core/workspace_runtime.py').exists())
        with sqlite3.connect(self.db) as conn:conn.execute("UPDATE sentinel SET value='after'")
        with sqlite3.connect(self.core_db) as conn:conn.execute("UPDATE sentinel SET value='core-after'")
        backup=next((self.db.parent/'deploy_backups').iterdir())
        deploy.restore(backup)
        self.assertEqual(json.loads(self.config.read_text()),self.original)
        self.assertEqual((self.site/'astrbot/core/workspace_runtime.py').read_bytes(),
                         (PACKAGE/'baseline/astrbot/core/workspace_runtime.py').read_bytes())
        with sqlite3.connect(self.db) as conn:self.assertEqual(conn.execute('SELECT value FROM sentinel').fetchone()[0],'before')
        with sqlite3.connect(self.core_db) as conn:self.assertEqual(conn.execute('SELECT value FROM sentinel').fetchone()[0],'core-before')
        deploy.preflight(self.root,self.site)

    def test_reject_newer_local_edits(self):
        target=self.site/'astrbot/core/astr_main_agent.py'
        target.write_text(target.read_text()+'\n# a newer user edit\n')
        with self.assertRaisesRegex(RuntimeError,'不一致'):deploy.preflight(self.root,self.site)

    def test_reject_mismatched_candidate_and_plugin_versions(self):
        package = Path(self.tmp.name) / 'version-candidate'
        metadata = package / 'plugins/astrbot_plugin_task_workspace/metadata.yaml'
        metadata.parent.mkdir(parents=True)
        metadata.write_text('version: v1.4.0-rc.1\n')
        (package / 'release.json').write_text(json.dumps({
            'version': 'v1.4.0-rc.2', 'directory': package.name}))
        with patch.object(deploy, 'PACKAGE', package):
            with self.assertRaisesRegex(RuntimeError, '版本不一致'):
                deploy.preflight(self.root, self.site)

    def test_reject_raw_private_ids_even_for_legacy_administrators(self):
        self.core_config.write_text(json.dumps({'platform_settings': {
            'enable_id_white_list': True, 'id_whitelist': ['admin'],
            'wl_ignore_admin_on_friend': True}}))
        with self.assertRaisesRegex(RuntimeError, '完整会话白名单'):
            deploy.preflight(self.root, self.site)

    def test_no_implicit_migration_of_old_administrators(self):
        self.original.pop('cid_policy')
        self.config.write_text(json.dumps(self.original))
        with self.assertRaisesRegex(RuntimeError, '不自动转换旧管理员'):
            deploy.preflight(self.root, self.site)

    def test_independent_owner_config_replaces_old_admin_flag(self):
        self.original['require_admin_private'] = False
        self.config.write_text(json.dumps(self.original))
        _, actual = deploy.preflight(self.root, self.site)
        self.assertEqual(actual['cid_policy']['access']['workspace_owners'], [])
        self.assertFalse(actual['require_admin_private'])
