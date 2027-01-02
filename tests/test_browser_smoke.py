"""Exercise the Central Hub gate in a real, disposable headless Chrome.

Uses the already-installed httpx/websockets packages and skips if Chrome is absent.
No personal Chrome profile, real account, model, or engine is used.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import websockets

ROOT = Path(__file__).resolve().parents[1]


def unused_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


async def exercise(debug_port: int, hub_port: int):
    pages = httpx.get(f'http://127.0.0.1:{debug_port}/json/list').json()
    page = next(p for p in pages if p['type'] == 'page')
    exceptions = []
    async with websockets.connect(page['webSocketDebuggerUrl']) as ws:
        serial = 0

        async def rpc(method, params=None):
            nonlocal serial
            serial += 1
            wanted = serial
            await ws.send(json.dumps({'id': wanted, 'method': method, 'params': params or {}}))
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 15))
                if msg.get('method') == 'Runtime.exceptionThrown':
                    exceptions.append(msg['params'])
                if msg.get('id') == wanted:
                    assert 'error' not in msg, msg
                    return msg.get('result', {})

        async def js(expression):
            result = await rpc('Runtime.evaluate', {'expression': expression, 'awaitPromise': True, 'returnByValue': True})
            assert 'exceptionDetails' not in result, result
            return result.get('result', {}).get('value')

        async def until(expression):
            for _ in range(100):
                if await js(expression):
                    return
                await asyncio.sleep(.1)
            raise AssertionError(f'Browser condition timed out: {expression}')

        await rpc('Runtime.enable')
        await rpc('Page.enable')
        await rpc('Page.addScriptToEvaluateOnNewDocument', {'source': '''
            window.protectedRequests=[];
            const originalFetch=window.fetch;
            window.fetch=(url,options)=>{
                if(['/api/nodes','/api/audit','/v1/models','/api/traffic'].some(path=>String(url).startsWith(path)))
                    protectedRequests.push(String(url));
                return originalFetch(url,options);
            };
            if(!sessionStorage.getItem('legacy-fixture-seeded')){
                localStorage.setItem('slickhub_hub_api_key','browser-test-bootstrap');
                sessionStorage.setItem('legacy-fixture-seeded','1');
            }
        '''})
        await rpc('Page.navigate', {'url': f'http://127.0.0.1:{hub_port}/'})
        await until('!!document.getElementById("gsigil") && !!document.getElementById("gsigil").src && document.getElementById("gsigil").complete && !document.getElementById("gb").disabled && !!document.getElementById("gateform").onsubmit')
        assert await js('/challenge|reto/i.test(document.getElementById("gsigil").alt)')
        # A dashboard refresh while anonymous must not change first-run setup to login.
        await js('refresh()')
        assert await js('document.getElementById("gk").style.display !== "none"')
        assert await js("document.getElementById('gk').value==='browser-test-bootstrap' && localStorage.getItem('slickhub_hub_api_key')==='browser-test-bootstrap'")
        await js('new Promise(resolve=>setTimeout(resolve,2200))')
        assert await js('protectedRequests.length===0'), 'Protected endpoints polled before login'
        # A wrong installation key must stay explained after CAPTCHA renewal, without polling 401s.
        await js('''document.getElementById('gu').value='browser-test';
            document.getElementById('gp').value='browser-test-password';
            document.getElementById('gk').value='wrong-installation-key';
            document.getElementById('gc').value='AX47';
            document.getElementById('gateform').requestSubmit();''')
        await until('/installation key|clave de instalación/i.test(document.getElementById("ge").textContent) && !document.getElementById("gb").disabled')
        await js('new Promise(resolve=>setTimeout(resolve,2200))')
        assert await js('protectedRequests.length===0'), 'Failed setup restarted protected polling'
        assert await js('/installation key|clave de instalación/i.test(document.getElementById("ge").textContent)')
        issued = httpx.post(f'http://127.0.0.1:{hub_port}/auth/setup-link',
            headers={'Authorization':'Bearer browser-test-bootstrap'},json={})
        assert issued.status_code == 200
        setup_token = issued.json()['setup_token']
        await rpc('Page.navigate', {'url': f'http://127.0.0.1:{hub_port}/?setup=1#setup={setup_token}'})
        await until('!!document.getElementById("gateform")?.onsubmit && !document.getElementById("gb").disabled && document.getElementById("gk").style.display === "none"')
        assert await js('document.getElementById("gk").style.display === "none"')
        await js('''document.getElementById('gu').value='browser-test';
            document.getElementById('gp').value='browser-test-password';
            document.getElementById('gc').value='AX47';
            document.getElementById('gateform').requestSubmit();''')
        await until('document.getElementById("gate").style.display === "none"')
        assert await js("location.hash==='' && location.search==='' && localStorage.getItem('slickhub_hub_api_key')===null")
        assert 'slickhub_session' not in await js('document.cookie')
        assert await js('document.getElementById("gp").value === ""')
        tools = await js('''fetch('/mcp',{method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({jsonrpc:'2.0',id:1,method:'tools/list'})}).then(r=>r.json())''')
        assert 'swarm_review' in [t['name'] for t in tools['result']['tools']]
        # Untrusted node IDs must remain data inside approval/revocation handlers.
        assert await js('''(async()=>{
            const oldFetch=window.fetch, oldDecide=window.decide;
            const id="node');globalThis.untrustedNodeExecuted=true;//";
            let received=null;
            try {
                window.fetch=(url,options)=>url==='/api/nodes'
                    ? Promise.resolve(new Response(JSON.stringify({nodes:[{id,name:'Untrusted node',os:'test',online:true,models:[]}],pending:[]})))
                    : oldFetch(url,options);
                await refresh();
                window.decide=(node)=>{received=node};
                document.querySelector('#nodesBody button').click();
                return received===id && !globalThis.untrustedNodeExecuted;
            } finally {window.fetch=oldFetch;window.decide=oldDecide;}
        })()''')
        # Reload into an existing session, then emulate expiry by removing its cookie.
        previous_loader = (await rpc('Page.getFrameTree'))['frameTree']['frame']['loaderId']
        await rpc('Page.reload')
        for _ in range(100):
            if (await rpc('Page.getFrameTree'))['frameTree']['frame']['loaderId'] != previous_loader:
                break
            await asyncio.sleep(.05)
        else:
            raise AssertionError('Chrome did not reload the document')
        await until('!!window.showAuthGate && document.getElementById("gate").style.display === "none" && !!document.getElementById("gateform").onsubmit')
        await rpc('Network.clearBrowserCookies')
        await js('refresh()')
        await until('document.getElementById("gate").style.display !== "none"')
        await until('!!document.getElementById("gsigil") && !!document.getElementById("gsigil").src && document.getElementById("gsigil").complete && !document.getElementById("gb").disabled')
        await js('''document.getElementById('gu').value='browser-test';
            document.getElementById('gp').value='browser-test-password';
            document.getElementById('gc').value='AX47';
            document.getElementById('gateform').requestSubmit();''')
        await until('document.getElementById("gate").style.display === "none"')
        await js("setTheme('classic')")
        assert await js("document.documentElement.dataset.theme === 'classic'")
        await js('hubLogout()')
        await until('!!document.getElementById("gate") && document.getElementById("gate").style.display !== "none"')
        assert not exceptions, exceptions


def main():
    chrome = os.environ.get('CHROME_BIN') or shutil.which('google-chrome') or shutil.which('chromium')
    if not chrome:
        mac_chrome = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
        chrome = str(mac_chrome) if mac_chrome.exists() else None
    if not chrome:
        print('SKIP: Chrome is not installed')
        return
    with tempfile.TemporaryDirectory(prefix='slickhub-browser-') as scratch:
        scratch = Path(scratch)
        port = unused_port()
        env = dict(os.environ, HUB_DATA_DIR=str(scratch / 'data'), HUB_API_KEY='browser-test-bootstrap')
        with (scratch / 'server.log').open('w') as log:
            runner = "import hub_central, uvicorn; hub_central._new_captcha_answer = lambda: 'AX47'; uvicorn.run(hub_central.app, host='127.0.0.1', port=int(__import__('os').environ['TEST_HUB_PORT']))"
            env['TEST_HUB_PORT'] = str(port)
            server = subprocess.Popen([sys.executable, '-c', runner], cwd=ROOT, env=env, stdout=log, stderr=log)
            browser = None
            try:
                for _ in range(100):
                    try:
                        if httpx.get(f'http://127.0.0.1:{port}/health').status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    if server.poll() is not None:
                        raise AssertionError((scratch / 'server.log').read_text())
                    time.sleep(.1)
                profile = scratch / 'chrome'
                browser = subprocess.Popen([chrome, '--headless=new', '--remote-debugging-port=0', f'--user-data-dir={profile}', '--no-first-run', '--no-default-browser-check', '--disable-background-networking', '--disable-sync', '--mute-audio', 'about:blank'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for _ in range(100):
                    active = profile / 'DevToolsActivePort'
                    if active.exists():
                        break
                    time.sleep(.1)
                debug_port = int(active.read_text().splitlines()[0])
                asyncio.run(exercise(debug_port, port))
                print('ok  Chrome gate bootstrap, session reload/expiry, login/logout, MCP, CLASSIC and console')
            finally:
                for proc in (browser, server):
                    if proc is not None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
        # TemporaryDirectory removes the closed browser profile and all test data.


if __name__ == '__main__':
    main()
