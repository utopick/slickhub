import asyncio
import time
from unittest.mock import patch

from starlette.requests import Request
import server


def test_active_engine_detection_uses_one_process_snapshot():
    with patch.object(server, '_scan_all_engine_procs', return_value={'wizza': [{'pid': 1}], 'llama-server': []}) as scan:
        assert server._active_inference_engines() == {'wizza'}
        scan.assert_called_once_with(server._NODE_INFERENCE_ENGINE_IDS)


def test_slow_engine_detection_does_not_block_the_async_control_plane():
    async def run():
        def slow_scan():
            time.sleep(.25)
            return {'wizza'}
        async def no_models():
            return {'endpoints': []}
        async def heartbeat():
            started = time.monotonic()
            await asyncio.sleep(.02)
            return time.monotonic() - started
        with patch.object(server, 'load_config', return_value={'download_dir': '/fixture'}), \
             patch.object(server, '_detect_hw_profile', return_value={'gpu_arch': {'arch': 'ada'}, 'vram_gb': 12, 'ram_gb': 32}), \
             patch.object(server, 'scan_local_models', return_value={'models': []}), \
             patch.object(server, 'models', side_effect=no_models), \
             patch.object(server, '_find_engine_path', return_value=None), \
             patch.object(server, '_active_inference_engines', side_effect=slow_scan):
            result, elapsed = await asyncio.gather(server.onboarding_status(), heartbeat())
        assert result['ok']
        assert elapsed < .15, f'Control-plane heartbeat was blocked for {elapsed:.3f}s'
    asyncio.run(run())


def test_peer_info_reads_remote_control_configuration_before_using_it():
    async def snapshot():
        return {'models': [], 'gpu': None}
    async def run():
        request = Request({'type': 'http', 'method': 'GET', 'path': '/api/swarm/info',
                           'headers': [(b'authorization', b'Bearer fixture')]})
        with patch.object(server.swarm, 'verify_token', return_value=True), \
             patch.object(server.swarm, 'self_info', return_value={'id': 'test', 'name': 'test', 'os': 'test'}), \
             patch.object(server.swarm, 'get_local_mac', return_value='00:00:00:00:00:00'), \
             patch.object(server, 'load_config', return_value={'allow_remote_control': False}), \
             patch.object(server, '_swarm_local_snapshot', side_effect=snapshot):
            result = await server.swarm_info(request)
        assert result['allow_remote_control'] is False
    asyncio.run(run())
