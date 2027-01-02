"""Exercise the logging streams used by windowless PyInstaller sidecars."""
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import run_server


def test_frozen_windowless_launcher_provides_usable_logging_streams():
    with tempfile.TemporaryDirectory(prefix='slickhub-stream-test-') as directory:
        stream = None
        try:
            with patch.dict(os.environ, {'HUB_DATA_DIR': directory}), \
                 patch.object(sys, 'frozen', True, create=True), \
                 patch.object(sys, 'stdout', None), patch.object(sys, 'stderr', None):
                run_server._configure_frozen_streams()
                stream = sys.stdout
                assert stream is not None and sys.stderr is stream
                assert stream.isatty() is False
                from uvicorn.logging import DefaultFormatter
                formatter = DefaultFormatter()
                assert not formatter.use_colors
                stream.write('fixture startup log\n')
                stream.flush()
        finally:
            if stream is not None:
                stream.close()
        assert 'fixture startup log' in (Path(directory) / 'logs/sidecar.log').read_text()


def test_source_launcher_keeps_existing_streams():
    original = sys.stdout, sys.stderr
    run_server._configure_frozen_streams()
    assert (sys.stdout, sys.stderr) == original
