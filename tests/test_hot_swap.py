"""Keep the Windows hot-swap build aligned with the release sidecar build."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class HotSwapTests(unittest.TestCase):
    def test_release_hidden_imports_and_entrypoint_match(self):
        workflow = (ROOT / '.github/workflows/release.yml').read_text()
        script = (ROOT / 'setup/hot-swap-server.ps1').read_text()
        imports = set(re.findall(r'--hidden-import\s+([\w.]+)', workflow))
        self.assertTrue(imports)
        self.assertEqual(imports, set(re.findall(r'--hidden-import\s+([\w.]+)', script)))
        for flag in ('--onefile', '--noconsole', '--workpath', '--specpath', '--add-data'):
            self.assertIn(flag, script)
        self.assertIn('run_server.py', script)

    def test_repo_root_is_resolved_after_parameter_binding(self):
        script = (ROOT / 'setup/hot-swap-server.ps1').read_text()
        self.assertIn("[string]$RepoRoot = '',", script)
        self.assertIn('$RepoRoot = Split-Path -Parent $PSScriptRoot', script)

    def test_hot_swap_is_path_scoped_and_checks_wizza(self):
        script = (ROOT / 'setup/hot-swap-server.ps1').read_text()
        self.assertIn("$_.Name -eq 'slickhub-server.exe'", script)
        self.assertGreaterEqual(script.count('[string]::Equals($_.ExecutablePath, $installed'), 2)
        self.assertIn('foreach ($id in $wizzaBefore)', script)
        self.assertIn('/api/swarm/mode', script)
        self.assertIn('previous sidecar restored', script)
        self.assertNotRegex(script, r'Stop-Process\s+-Name')
        self.assertNotIn('taskkill', script.lower())
        self.assertIn('Invoke-CimMethod -ClassName Win32_Process -MethodName Create', script)
        self.assertIn('EnvironmentVariables = [string[]]$environment', script)
        self.assertNotIn('Start-Process -FilePath $installed', script)


if __name__ == '__main__':
    unittest.main()
