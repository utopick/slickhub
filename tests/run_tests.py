"""Run every plain-function and unittest test without adding a pytest dependency.

Each module runs in a separate process to isolate its config, environment and globals.
Use `uv run python tests/run_tests.py --browser` to include disposable Chrome tests.
"""
from __future__ import annotations

import argparse
import inspect
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


def run_one(path: Path) -> None:
    namespace = runpy.run_path(str(path), run_name="slickhub_test_module")
    count = 0
    for name, value in list(namespace.items()):
        if name.startswith("test_") and inspect.isfunction(value):
            parameters = inspect.signature(value).parameters
            if any(p.default is inspect.Parameter.empty and p.kind not in
                   (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD) and key != 'tmp_path'
                   for key, p in parameters.items()):
                raise RuntimeError(f"{path.name}:{name} needs an unsupported test fixture")
            with tempfile.TemporaryDirectory(prefix='slickhub-test-fixture-') as directory:
                value(**({'tmp_path': Path(directory)} if 'tmp_path' in parameters else {}))
            count += 1
            print(f"ok  {path.name}:{name}", flush=True)
        elif inspect.isclass(value) and issubclass(value, unittest.TestCase) and value is not unittest.TestCase:
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(value)
            count += suite.countTestCases()
            if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
                raise SystemExit(1)
    if not count:
        raise RuntimeError(f"No tests collected in {path.name}; refusing a false pass")
    print(f"PASS {path.name}: {count} test(s)", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--one", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--browser", action="store_true", help="Include a real disposable Chrome smoke test")
    args = parser.parse_args()
    if args.one:
        run_one(args.one)
        return
    files = sorted(TESTS.glob("test_*.py"))
    for path in files:
        if path.name.endswith('_browser_smoke.py'):
            continue
        with tempfile.TemporaryDirectory(prefix='slickhub-test-data-') as directory:
            env = os.environ | {'HUB_DATA_DIR': directory, 'HUB_ENGINES_DIR': str(Path(directory) / 'engines'),
                                'HUB_DOWNLOAD_DIR': str(Path(directory) / 'models')}
            subprocess.run([sys.executable, str(Path(__file__).resolve()), "--one", str(path)], cwd=ROOT, env=env, check=True)
    for path in sorted(TESTS.glob("*.test.js")):
        subprocess.run(["node", "--test", str(path)], cwd=ROOT, check=True)
    browser_files = sorted(TESTS.glob('*_browser_smoke.py'))
    if args.browser:
        for path in browser_files:
            subprocess.run([sys.executable, str(path)], cwd=ROOT, check=True)
    print(f"All {len(files) - len(browser_files)} Python test modules and JavaScript tests passed.")


if __name__ == "__main__":
    main()
