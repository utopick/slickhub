"""Test first-run semantics without importing a real Hermes installation or touching it."""
import contextlib
import io
import json
import os
import runpy
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'deploy/central-hub/bootstrap-hermes.py'


class HermesBootstrapTests(unittest.TestCase):
    def run_bootstrap(self, home, password=None):
        captured = {}
        modules = {}
        for name in ('hermes_cli', 'hermes_cli.config', 'hermes_cli.plugins_cmd',
                     'plugins', 'plugins.dashboard_auth', 'plugins.dashboard_auth.basic'):
            module = types.ModuleType(name)
            module.__path__ = []
            modules[name] = module
        modules['hermes_cli.config'].load_config = lambda: {'model': 'upstream-default-model', 'dashboard': {'basic_auth': {'secret': ''}}}
        def save(config):
            captured.update(config)
            home.mkdir(parents=True, exist_ok=True)
            (home / 'config.yaml').write_text(json.dumps(config))
        modules['hermes_cli.config'].save_config = save
        modules['hermes_cli.plugins_cmd'].ensure_basic_auth_plugin_enabled_in_config = lambda config: config.update({'auth_plugin_enabled': True})
        modules['plugins.dashboard_auth.basic'].hash_password = lambda _: 'native-helper-fixture-hash'
        env = dict(os.environ, HERMES_HOME=str(home), HERMES_BOOTSTRAP_ONLY='1')
        env.pop('HERMES_BOOTSTRAP_PASSWORD', None)
        env.pop('HERMES_BOOTSTRAP_USERNAME', None)
        if password is not None:
            env.update(HERMES_BOOTSTRAP_PASSWORD=password, HERMES_BOOTSTRAP_USERNAME='operator')
        output = io.StringIO()
        with patch.dict(sys.modules, modules), patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(output):
            with self.assertRaises(SystemExit) as stopped:
                runpy.run_path(str(SCRIPT))
            self.assertEqual(stopped.exception.code, 0)
        return captured, output.getvalue()

    def test_plain_compose_first_run_generates_private_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            config, output = self.run_bootstrap(home)
            credentials = json.loads((home / 'bootstrap-credentials.json').read_text())
            self.assertEqual(credentials['username'], 'admin')
            self.assertGreaterEqual(len(credentials['password']), 24)
            self.assertNotIn(credentials['password'], output)
            self.assertNotIn(credentials['password'], (home / 'config.yaml').read_text())
            self.assertEqual((home / 'bootstrap-credentials.json').stat().st_mode & 0o777, 0o600)
            self.assertTrue(config['auth_plugin_enabled'])
            self.assertTrue(config['dashboard']['basic_auth']['secret'])
            self.assertEqual(config['providers']['slickhub']['transport'], 'chat_completions')
            self.assertEqual(config['providers']['slickhub']['base_url'], 'http://slickhub-hub:8765/v1')
            self.assertEqual(config['model']['provider'], 'custom:slickhub')

    def test_explicit_password_is_hashed_but_never_persisted_as_plaintext(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            config, output = self.run_bootstrap(home, 'bootstrap-test-password')
            self.assertFalse((home / 'bootstrap-credentials.json').exists())
            self.assertEqual(config['dashboard']['basic_auth']['password_hash'], 'native-helper-fixture-hash')
            self.assertNotIn('bootstrap-test-password', output)
            self.assertNotIn('bootstrap-test-password', (home / 'config.yaml').read_text())

    def test_existing_or_partial_migration_is_not_overwritten(self):
        for existing in ('config.yaml', 'state.db'):
            with tempfile.TemporaryDirectory() as directory:
                home = Path(directory)
                marker = home / existing
                marker.write_text('migration-fixture')
                with patch.dict(os.environ, {'HERMES_HOME': str(home), 'HERMES_BOOTSTRAP_ONLY': '1'}):
                    with self.assertRaises(SystemExit):
                        runpy.run_path(str(SCRIPT))
                self.assertEqual(marker.read_text(), 'migration-fixture')


if __name__ == '__main__':
    unittest.main()
