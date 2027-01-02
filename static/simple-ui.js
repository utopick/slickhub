(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const dict = {
    en: {
      stage1: '1 · Check the computer', stage2: '2 · Choose a profile', stage3: '3 · Prepare the model', stage4: '4 · Test the model',
      gpu: 'Graphics / VRAM', ram: 'System memory', disk: 'Free disk space', engine: 'Recommended engine', model: 'Recommended model',
      noModel: 'No compatible complete model is installed yet. Open Models to download one, then return here.',
      choose: 'Choose a complete local model', ready: 'Ready', loading: 'Checking this computer…', noLoaded: 'No loaded model is answering yet. Start the engine and try again.',
      prepared: 'Engine preparation started. Continue to the quick test when it is ready.', syncDone: 'Sync requests completed: ', error: 'Could not complete the step: ',
      testWait: 'Testing…', profileSaved: 'Profile saved.',
    },
    es: {
      stage1: '1 · Revisar el equipo', stage2: '2 · Elegir perfil', stage3: '3 · Preparar el modelo', stage4: '4 · Probar el modelo',
      gpu: 'Gráficos / VRAM', ram: 'Memoria del sistema', disk: 'Espacio libre en disco', engine: 'Motor recomendado', model: 'Modelo recomendado',
      noModel: 'Todavía no hay un modelo completo compatible instalado. Abre Modelos, descarga uno y vuelve aquí.',
      choose: 'Elige un modelo local completo', ready: 'Listo', loading: 'Comprobando este equipo…', noLoaded: 'Todavía no responde ningún modelo cargado. Inicia el motor y vuelve a probar.',
      prepared: 'Se inició la preparación del motor. Continúa a la prueba cuando esté listo.', syncDone: 'Solicitudes de sincronización terminadas: ', error: 'No se pudo completar el paso: ',
      testWait: 'Probando…', profileSaved: 'Perfil guardado.',
    },
  };
  const profileNames = { speed: { en: 'Speed', es: 'Velocidad' }, balanced: { en: 'Balanced', es: 'Equilibrio' }, accuracy: { en: 'Accuracy', es: 'Precisión' } };
  let status = null;
  let step = 1;
  let profile = localStorage.getItem('slickhub_onboarding_profile') || 'balanced';
  let currentLang = '';
  const lang = () => document.documentElement.lang === 'es' ? 'es' : 'en';
  const text = (key) => (dict[lang()] || dict.en)[key];
  const prettyBytes = (n) => n ? `${(Number(n) / 1024 ** 3).toFixed(1)} GB` : '--';

  function showStep(next) {
    step = Math.max(1, Math.min(4, next));
    document.querySelectorAll('[data-simple-stage]').forEach((el) => { el.hidden = Number(el.dataset.simpleStage) !== step; });
    $('simpleBack').disabled = step === 1;
    $('simpleNext').hidden = step === 4;
    $('simpleNext').textContent = lang() === 'es' ? (step === 3 ? 'Preparar motor' : 'Continuar') : (step === 3 ? 'Prepare engine' : 'Continue');
    $('simpleStepDots').replaceChildren(...[1, 2, 3, 4].map((n) => {
      const dot = document.createElement('i'); dot.className = `simple-dot${n <= step ? ' done' : ''}`; return dot;
    }));
  }
  function mode(simple) {
    document.body.classList.toggle('simple-mode', simple);
    $('btnSimpleMode').textContent = simple
      ? (lang() === 'es' ? 'Modo avanzado' : 'Advanced mode')
      : (lang() === 'es' ? 'Modo sencillo' : 'Simple mode');
    localStorage.setItem('slickhub_ui_mode', simple ? 'simple' : 'advanced');
    if (simple) {
      document.querySelectorAll('.page').forEach((p) => p.classList.toggle('active', p.id === 'page-simple'));
      refresh();
    } else if (typeof window.switchTab === 'function') {
      window.switchTab('panel');
    }
  }
  async function json(url, options) {
    const response = await fetch(url, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
    return data;
  }
  function renderResources() {
    if (!status) return;
    const hw = status.hardware || {};
    const entries = [
      [text('gpu'), `${hw.gpu_name || '--'} · ${hw.vram_gb || 0} GB`],
      [text('ram'), `${hw.ram_gb || 0} GB`],
      [text('disk'), `${hw.disk_free_gb || 0} GB · ${hw.disk_label || '--'}`],
      [text('engine'), status.recommendation?.engine || '--'],
    ];
    $('simpleResources').replaceChildren(...entries.map(([label, value]) => {
      const cell = document.createElement('div'); cell.className = 'simple-resource';
      const caption = document.createElement('span'); caption.textContent = label;
      const content = document.createElement('b'); content.textContent = value;
      cell.append(caption, content); return cell;
    }));
    $('simpleState').textContent = status.recommendation?.model
      ? `${text('ready')} · ${status.recommendation.model}`
      : text('noModel');
    document.querySelectorAll('[data-profile]').forEach((button) => button.classList.toggle('selected', button.dataset.profile === profile));
    $('simpleProfileResult').textContent = `${profileNames[profile][lang()]} · ${status.recommendation?.model || text('noModel')}`;
    const select = $('simpleModelSelect');
    const candidates = (status.models || []).filter((model) => model.loadable);
    select.replaceChildren();
    const recommendation = status.recommendation?.model_path;
    if (!candidates.length) {
      const option = document.createElement('option'); option.value = ''; option.textContent = text('noModel'); select.append(option);
    } else {
      for (const model of candidates) {
        const option = document.createElement('option'); option.value = model.path;
        option.textContent = `${model.name} · ${prettyBytes(model.size_bytes)}`;
        option.dataset.engine = model.ext === '.safetensors' ? 'mlx-lm' : 'llama-server';
        select.append(option);
      }
      if (recommendation) select.value = recommendation;
    }
    $('simpleModelInfo').textContent = status.recommendation?.fit?.reason || '';
  }
  async function refresh() {
    $('simpleState').textContent = text('loading');
    try {
      status = await json(`/api/onboarding/status?profile=${encodeURIComponent(profile)}`);
      renderResources();
      currentLang = lang();
    } catch (error) { $('simpleMessage').textContent = `${text('error')}${error.message}`; }
  }
  async function selectProfile(value) {
    profile = value;
    localStorage.setItem('slickhub_onboarding_profile', profile);
    try {
      await json('/api/onboarding/profile', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ profile }) });
      $('simpleMessage').textContent = text('profileSaved');
      await refresh();
    } catch (error) { $('simpleMessage').textContent = `${text('error')}${error.message}`; }
  }
  async function prepare() {
    const select = $('simpleModelSelect');
    const modelPath = select.value;
    if (!modelPath) { $('simpleMessage').textContent = text('noModel'); return; }
    const engine = select.selectedOptions[0]?.dataset.engine || status?.recommendation?.engine;
    $('simpleMessage').textContent = text('loading');
    try {
      const result = await json('/api/onboarding/prepare', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ engine, model_path: modelPath }) });
      $('simpleMessage').textContent = result.action === 'engine_install_started'
        ? (lang() === 'es' ? 'La instalación del motor se inició. Espera a que termine y vuelve a preparar.' : 'Engine installation started. Wait for it to finish, then prepare again.')
        : text('prepared');
      showStep(4);
    } catch (error) { $('simpleMessage').textContent = `${text('error')}${error.message}`; }
  }
  async function quickTest() {
    const output = $('simpleOutput');
    output.textContent = text('testWait');
    try {
      const models = await json('/v1/models');
      const selected = (models.data || []).find((item) => item.loaded) || (models.data || [])[0];
      if (!selected) { output.textContent = text('noLoaded'); return; }
      const answer = await json('/v1/chat/completions', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ model: selected.id, messages: [{ role: 'user', content: $('simplePrompt').value || 'Reply with: READY' }], max_tokens: 96, stream: false }) });
      output.textContent = answer.choices?.[0]?.message?.content || JSON.stringify(answer);
    } catch (error) { output.textContent = `${text('error')}${error.message}`; }
  }
  async function syncAgents() {
    const results = await Promise.allSettled([
      json('/api/hermes/sync-models', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }),
      json('/api/pi/sync-models', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }),
    ]);
    $('simpleMessage').textContent = text('syncDone') + results.map((item) => item.status === 'fulfilled' ? 'OK' : 'ERR').join(' · ');
  }
  function init() {
    $('btnSimpleMode').addEventListener('click', () => mode(!document.body.classList.contains('simple-mode')));
    $('btnSimpleRefresh').addEventListener('click', refresh);
    $('simpleScan').addEventListener('click', refresh);
    $('simpleBack').addEventListener('click', () => showStep(step - 1));
    $('simpleNext').addEventListener('click', () => showStep(step + 1));
    $('simplePrepare').addEventListener('click', prepare);
    $('simpleTest').addEventListener('click', quickTest);
    $('simpleSync').addEventListener('click', syncAgents);
    $('simpleOpenCatalog').addEventListener('click', () => { mode(false); if (typeof window.switchTab === 'function') window.switchTab('models'); });
    document.querySelectorAll('[data-profile]').forEach((button) => button.addEventListener('click', () => selectProfile(button.dataset.profile)));
    $('simpleModelSelect').addEventListener('change', () => {
      const model = (status?.models || []).find((item) => item.path === $('simpleModelSelect').value);
      $('simpleModelInfo').textContent = model?.size_human || '';
    });
    showStep(1);
    mode(localStorage.getItem('slickhub_ui_mode') !== 'advanced');
    window.setInterval(() => { if (currentLang !== lang()) { currentLang = lang(); renderResources(); showStep(step); } }, 800);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
})();
