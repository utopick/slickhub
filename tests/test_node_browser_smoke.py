"""Real Chrome navigation with mocked API responses; no engines, downloads or user data."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_browser_smoke import ROOT, unused_port

FIXTURE = r"""
(() => {
 const original=window.fetch;
 const hw={gpu_name:'Test GPU',vram_gb:8,ram_gb:16,disk_free_gb:100,gpu_arch:{arch:'ada',label:'Test'},disk_label:'Test disk'};
 const local={name:'fixture.gguf',path:'/test/fixture.gguf',ext:'.gguf',size_bytes:1073741824,loadable:true};
 window.testApiCalls=[];
 const empty={ok:true,available:false,installed:false,running:false,status:'stopped',engines:[],models:[],endpoints:[],items:[],peers:[],nodes:[],events:[],results:[],downloads:[],frontends:[],paths:[],logs:[],interfaces:[],gpus:[],stats:{},gpu:{},hardware:hw,config:{},local:{models:[],total_human:'0 B'}};
 window.fetch=async (input, options={})=>{
   const url=new URL(typeof input==='string'?input:input.url,location.href), path=url.pathname;
   if(!path.startsWith('/api/')&&!path.startsWith('/v1/'))return original(input,options);
   window.testApiCalls.push({path,method:options.method||'GET',body:options.body||''});
   let data={...empty};
   if(path==='/api/config')data={scan_paths:[],endpoints:[],download_dir:'/test',model_extensions:['.gguf'],hf_token:'',hub_port:8765};
   if(path==='/api/swarm/mode')data={ok:true,swarm_mode:'hub',central_hub_url:'ws://127.0.0.1:8765/ws/node',branch_mode:true,hub_status:'connected',central_hub_inference_enabled:true};
   if(path==='/api/swarm/status')data={ok:true,peers:[],self:{name:'Test node'},online:0};
   if(path==='/api/onboarding/status')data={ok:true,hardware:hw,models:[local],recommendation:{model:'fixture',model_path:local.path,engine:'llama-server'},prepare:{id:'prepare-test',status:'ready',action:'engine_started'},downloads:[]};
   if(path==='/api/onboarding/prepare')data={ok:true,job:{id:'prepare-test',status:'preparing'}};
   if(path==='/api/scout')data={ok:true,cached:true,suggestions:[{repo:'fixture/model',filename:'fixture.gguf',hf_path:'fixture.gguf',size_bytes:1073741824,size_human:'1 GB',url:'https://huggingface.co/fixture/model/resolve/main/fixture.gguf',engine:'llama-server'}]};
   if(path==='/api/quick-load')data={ok:true,job:{id:'quick-test',status:'completed',sync:{hermes:{ok:true},pi:{ok:true}}}};
   if(path==='/v1/models')data={data:[{id:'fixture',loaded:true}]};
   if(path==='/v1/chat/completions')data={choices:[{message:{content:'READY'}}]};
   return new Response(JSON.stringify(data),{status:200,headers:{'Content-Type':'application/json'}});
 };
 window.WebSocket=class {static OPEN=1;static CONNECTING=0;constructor(){this.readyState=0;setTimeout(()=>{this.readyState=1;this.onopen?.({});},0)}send(){}close(){this.readyState=3}addEventListener(){}};
})();
"""


async def exercise(debug_port, port):
    page = next(p for p in httpx.get(f'http://127.0.0.1:{debug_port}/json/list').json() if p['type'] == 'page')
    failures = []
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
                    failures.append(msg['params'])
                if msg.get('method') == 'Runtime.consoleAPICalled' and msg['params']['type'] == 'error':
                    failures.append(msg['params'])
                if msg.get('id') == wanted:
                    assert 'error' not in msg, msg
                    return msg.get('result', {})
        async def js(expression):
            result = await rpc('Runtime.evaluate', {'expression': expression, 'awaitPromise': True, 'returnByValue': True})
            assert 'exceptionDetails' not in result, result
            return result.get('result', {}).get('value')
        async def until(expression):
            for _ in range(120):
                if await js(expression):
                    return
                await asyncio.sleep(.1)
            raise AssertionError(f'Node browser condition timed out: {expression}; errors={failures}')
        await rpc('Runtime.enable')
        await rpc('Page.enable')
        await rpc('Network.enable')
        await rpc('Network.setBlockedURLs', {'urls': ['http://127.0.0.1:9120/*']})
        await rpc('Emulation.setDeviceMetricsOverride', {'width':390,'height':844,'deviceScaleFactor':1,'mobile':True})
        await rpc('Page.addScriptToEvaluateOnNewDocument', {'source': FIXTURE})
        await rpc('Page.navigate', {'url': f'http://127.0.0.1:{port}/static/index.html'})
        await until("document.body?.classList.contains('simple-mode') && document.querySelectorAll('#simpleResources > div').length===4")
        assert await js("[...document.querySelectorAll('[data-simple-stage]')].filter(e=>getComputedStyle(e).display!=='none').length===1")
        layout = await js("({width:document.documentElement.scrollWidth,overflow:[...document.querySelectorAll('body *')].filter(e=>e.getBoundingClientRect().right>391&&getComputedStyle(e).display!=='none').slice(0,12).map(e=>[e.id,e.className,e.getBoundingClientRect().width])})")
        assert layout['width'] <= 391, layout
        await js("document.getElementById('simpleNext').click()")
        await until("!document.querySelector('[data-simple-stage=\"2\"]').hidden")
        await js("document.querySelector('[data-profile=\"speed\"]').click()")
        await until("testApiCalls.some(x=>x.path==='/api/onboarding/profile'&&x.body.includes('speed'))")
        await js("document.getElementById('simpleNext').click()")
        await until("!document.querySelector('[data-simple-stage=\"3\"]').hidden")
        await js("document.getElementById('simpleNext').click()")
        await until("!document.querySelector('[data-simple-stage=\"4\"]').hidden")
        assert await js("testApiCalls.some(x=>x.path==='/api/onboarding/prepare')")
        await js("document.getElementById('simpleTest').click()")
        await until("document.getElementById('simpleOutput').textContent==='READY'")
        await js("document.getElementById('simpleBack').click();document.getElementById('simpleScout').click()")
        await until("!!document.querySelector('#simpleScoutList button')")
        await js("document.querySelector('#simpleScoutList button').click()")
        await until("testApiCalls.some(x=>x.path==='/api/quick-load')&&!document.querySelector('[data-simple-stage=\"4\"]').hidden")
        assert await js("JSON.parse(testApiCalls.find(x=>x.path==='/api/quick-load').body).expected_size===1073741824")
        await js("document.getElementById('btnSimpleMode').click()")
        await until("!document.body.classList.contains('simple-mode')&&document.getElementById('page-panel').classList.contains('active')")
        await js("document.querySelector('[data-tab=\"hermes-web\"]').click()")
        await until("document.getElementById('page-hermes-web').classList.contains('active')")
        assert await js("document.getElementById('hermesWebHost').value==='http://127.0.0.1:9120/'")
        assert await js("getComputedStyle(document.getElementById('hermesWebNotice')).display!=='none'")
        await js("setUiTheme('classic');document.getElementById('btnLang').click()")
        await until("document.documentElement.lang==='es'")
        assert await js("document.documentElement.getAttribute('data-ui-theme')==='classic'")
        assert not failures, failures
        print('ok  Chrome node mobile wizard, prepare/test, scouting/Quick Load, Advanced/Hermes, ES/EN and CLASSIC')


def main():
    chrome = os.environ.get('CHROME_BIN') or shutil.which('google-chrome') or shutil.which('chromium')
    if not chrome:
        candidate = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
        chrome = str(candidate) if candidate.exists() else None
    if not chrome:
        print('SKIP: Chrome is not installed')
        return
    with tempfile.TemporaryDirectory(prefix='slickhub-node-browser-') as scratch:
        profile = Path(scratch) / 'chrome'
        port = unused_port()
        server = subprocess.Popen([sys.executable,'-m','http.server',str(port),'--bind','127.0.0.1','--directory',str(ROOT)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        browser = None
        try:
            for _ in range(100):
                try:
                    if httpx.get(f'http://127.0.0.1:{port}/static/index.html').status_code==200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(.1)
            browser = subprocess.Popen([chrome,'--headless=new','--remote-debugging-port=0',f'--user-data-dir={profile}','--no-first-run','--no-default-browser-check','--disable-background-networking','--disable-sync','--mute-audio','about:blank'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            for _ in range(100):
                active = profile / 'DevToolsActivePort'
                if active.exists():
                    break
                time.sleep(.1)
            asyncio.run(exercise(int(active.read_text().splitlines()[0]),port))
        finally:
            for proc in (browser,server):
                if proc is not None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()


if __name__=='__main__':
    main()
