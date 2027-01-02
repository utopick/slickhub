"""Check the actual scout-to-Quick-Load contract and background metadata schedule."""
import asyncio
from unittest.mock import patch

import server
from core.adapters.model_scout import _model_entries


def test_scout_suggestion_matches_quick_load_request_schema():
    hw = {'gpu_arch': {'arch': 'ada', 'label': 'Ada'}, 'vram_gb': 12, 'ram_gb': 32}
    entries = _model_entries('fixture/model', [{'path': 'model.gguf', 'size': 2 * 1024**3}], hw, 'balanced')
    assert entries
    request = server.QuickLoadRequest.model_validate(entries[0])
    assert request.expected_size == 2 * 1024**3
    assert request.hf_path == 'model.gguf'


def test_mlx_auto_selection_uses_complete_folder_and_aggregate_size(tmp_path):
    folder = tmp_path / 'mlx-model'
    folder.mkdir()
    (folder / 'config.json').write_text('{}')
    first = folder / 'model-00001-of-00002.safetensors'
    second = folder / 'model-00002-of-00002.safetensors'
    first.write_bytes(b'1234')
    models = [{'path': str(first), 'ext': '.safetensors', 'size_bytes': 4, 'loadable': True}]
    assert server._node_selection_candidates(models) == []
    second.write_bytes(b'56789')
    models.append({'path': str(second), 'ext': '.safetensors', 'size_bytes': 5, 'loadable': True})
    candidates = server._node_selection_candidates(models)
    assert len(candidates) == 1
    assert candidates[0]['path'] == str(folder)
    assert candidates[0]['size_bytes'] == 9


def test_scout_background_is_metadata_only_periodic_and_can_be_disabled():
    async def run(enabled):
        delays, calls = [], []
        async def sleep(seconds):
            delays.append(seconds)
            if len(delays) == 3:
                raise asyncio.CancelledError
        async def scout(*_args, **_kwargs):
            calls.append('metadata')
            return {'ok': True}
        with patch.object(server, 'load_config', return_value={'model_scout_enabled': enabled}), \
             patch.object(server, 'api_scout', side_effect=scout), \
             patch.object(server.asyncio, 'sleep', side_effect=sleep):
            try:
                await server._model_scout_loop()
            except asyncio.CancelledError:
                pass
        assert delays == [30, 21600, 21600]
        assert len(calls) == (2 if enabled else 0)
    asyncio.run(run(True))
    asyncio.run(run(False))


def test_quick_load_rejects_embedded_credentials_and_invalid_ports():
    async def run():
        for host in ('user:password@huggingface.co', 'huggingface.co:wrong', 'huggingface.co:8080'):
            request = server.QuickLoadRequest(repo='fixture/model', filename='model.gguf', hf_path='model.gguf',
                url=f'https://{host}/fixture/model/resolve/main/model.gguf', expected_size=1024**3)
            with patch.object(server, 'start_download') as download:
                try:
                    await server.api_quick_load(request)
                except server.HTTPException as error:
                    assert error.status_code == 400
                else:
                    raise AssertionError('unsafe download address was accepted')
                download.assert_not_called()
    asyncio.run(run())
