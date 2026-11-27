"""Public upgrade compatibility and the source export boundary."""
import importlib.util
import json
from pathlib import Path
import shutil
import unittest

import test_deployment as fixtures

PACKAGE = Path(__file__).resolve().parents[1]


class PublicReleaseTests(unittest.TestCase):
    setUp = fixtures.DeploymentTests.setUp
    tearDown = fixtures.DeploymentTests.tearDown
    def test_known_public_source_hashes_are_accepted_but_arbitrary_edits_are_not(self):
        compatibility = json.loads((PACKAGE / 'compatible_hashes.json').read_text())
        historical = PACKAGE / 'tests/fixtures/metadata-v1.1.1.yaml'
        target_metadata = self.root / 'data/plugins/astrbot_plugin_task_workspace/metadata.yaml'
        shutil.copy2(historical, target_metadata)
        fixtures.deploy.preflight(self.root, self.site)
        target = self.site / 'astrbot/core/astr_main_agent.py'
        target.write_text(target.read_text() + '\n# unrelated unreviewed local edit\n')
        with self.assertRaisesRegex(RuntimeError, '不一致'):
            fixtures.deploy.preflight(self.root, self.site)
        self.assertEqual(set(compatibility), {
            str(source.relative_to(PACKAGE)) for source, _, _ in fixtures.deploy.sources(self.root, self.site)})

    def test_export_includes_matched_runner_and_excludes_vendor_plugins(self):
        spec = importlib.util.spec_from_file_location('public_release_files', PACKAGE / 'tools/release_files.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        paths = {str(p.relative_to(PACKAGE)) for p in module.release_files()}
        self.assertIn('runner/runner.py', paths)
        self.assertIn('release.json', paths)
        self.assertIn('examples/task_workspace_config.example.json', paths)
        plugins = {p.split('/')[1] for p in paths if p.startswith('plugins/')}
        self.assertEqual(plugins, {'astrbot_plugin_task_workspace', 'astrbot_plugin_bridge_server',
                                   'astrbot_plugin_agent_progress'})
