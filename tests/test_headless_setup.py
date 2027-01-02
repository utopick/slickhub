import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / 'setup/setup.sh'


class HeadlessSetupTests(unittest.TestCase):
    def test_remote_node_update_is_a_fixed_mac_only_launchagent_command(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / 'ssh'
            fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            fake.chmod(0o755)
            result = subprocess.run(['bash', str(SETUP), '--remote-update', 'operator@mini.local'],
                env=os.environ | {'PATH': f'{directory}:{os.environ["PATH"]}'}, capture_output=True, text=True, check=True)
            self.assertIn('operator@mini.local', result.stdout)
            self.assertIn('launchctl kickstart -k', result.stdout)
            self.assertIn('uv sync --locked', result.stdout)
            self.assertIn('= Darwin', result.stdout)
            self.assertNotIn('docker compose', result.stdout)
            self.assertNotIn('killall', result.stdout)
            self.assertNotIn('pkill', result.stdout)

    def test_remote_target_cannot_inject_commands_or_ssh_options(self):
        for target in ('operator@mini;whoami', '-oProxyCommand=anything', 'operator@host path'):
            result = subprocess.run(['bash', str(SETUP), '--remote-update', target],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn('plain user@host', result.stderr)


if __name__ == '__main__':
    unittest.main()
