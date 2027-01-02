(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const dict = {
    en: {
      stage1: '1 · Check the computer', stage2: '2 · Choose a profile', stage3: '3 · Prepare the model', stage4: '4 · Test the model',
      gpu: 'Graphics / VRAM', ram: 'System memory', disk: 'Free disk space', engine: 'Recommended engine', model: 'Recommended model',
      noModel: 'No compatible model is installed yet. Choose a recommendation in step 3 to download and prepare it.',
      choose: 'Choose a complete local model', ready: 'Ready', loading: 'Checking this computer…', noLoaded: 'No loaded model is answering yet. Start the engine and try again.',
      prepared: 'Engine preparation started. Continue to the quick test when it is ready.', syncDone: 'Sync requests completed: ', error: 'Could not complete the step: ',
      testWait: 'Testing…', profileSaved: 'Profile saved.', preparing: 'Preparing engine…', scouting: 'Checking Hugging Face and Reddit…', quickLoad: 'Quick Load', downloading: 'Downloading and preparing…', cacheLabel: 'Cached',
    },
    es: {
      stage1: '1 · Revisar el equipo', stage2: '2 · Elegir perfil', stage3: '3 · Preparar el modelo', stage4: '4 · Probar el modelo',
      gpu: 'Gráficos / VRAM', ram: 'Memoria del sistema', disk: 'Espacio libre en disco', engine: 'Motor recomendado', model: 'Modelo recomendado',
      noModel: 'Todavía no hay un modelo compatible instalado. Elige una recomendación del paso 3 para descargarlo y prepararlo.',
      choose: 'Elige un modelo local completo', ready: 'Listo', loading: 'Comprobando este equipo…', noLoaded: 'Todavía no responde ningún modelo cargado. Inicia el motor y vuelve a probar.',
      prepared: 'Se inició la preparación del motor. Continúa a la prueba cuando esté listo.', syncDone: 'Solicitudes de sincronización terminadas: ', error: 'No se pudo completar el paso: ',
      testWait: 'Probando…', profileSaved: 'Perfil guardado.', preparing: 'Preparando el motor…', scouting: 'Buscando en Hugging Face y Reddit…', quickLoad: 'Carga rápida', downloading: 'Descargando y preparando…', cacheLabel: 'En caché',
    },
  };
  const profileNames = { speed: { en: 'Speed', es: 'Velocidad' }, balanced: { en: 'Balanced', es: 'Equilibrio' }, accuracy: { en: 'Accuracy', es: 'Precisión' } };
  let status = null;
  let step = 1;
  const storedProfile = localStorage.getItem('slickhub_onboarding_profile');
  let profile = ['speed', 'balanced', 'accuracy'].includes(storedProfile) ? storedProfile : 'balanced';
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
    if (step === 3) scout();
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
  function renderScout(items) {
    const list = $('simpleScoutList');
    list.replaceChildren();
    for (const suggestion of items || []) {
      const row = document.createElement('div'); row.className = 'simple-scout-item';
      const label = document.createElement('span');
      label.textContent = `${suggestion.repo} · ${suggestion.filename} · ${suggestion.size_human}${suggestion.reddit_mentions ? ` · Reddit ${suggestion.reddit_mentions}` : ''}`;
      const button = document.createElement('button'); button.className = 'sm primary'; button.textContent = text('quickLoad');
      button.addEventListener('click', () => quickLoad(suggestion));
      row.append(label, button); list.append(row);
    }
  }
  async function scout() {
    $('simpleScoutStatus').textContent = text('scouting');
    try {
      const result = await json('/api/scout');
      renderScout(result.suggestions || []);
      const redditWarning = result.sources?.reddit && result.sources.reddit !== 'ok'
        ? (lang() === 'es' ? ` · Reddit no disponible (${result.sources.reddit})` : ` · Reddit unavailable (${result.sources.reddit})`) : '';
      $('simpleScoutStatus').textContent = result.error || `${(result.suggestions || []).length} · ${result.cached ? text('cacheLabel') : 'HF'}${redditWarning}`;
    } catch (error) { $('simpleScoutStatus').textContent = `${text('error')}${error.message}`; }
  }
  const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  async function quickLoad(suggestion) {
    $('simpleScoutStatus').textContent = text('downloading');
    try {
      const started = await json('/api/quick-load', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ...suggestion, expected_size: suggestion.expected_size || suggestion.size_bytes }) });
      let job = started.job;
      while (job && !['completed', 'error'].includes(job.status)) {
        const dl = job.download;
        const progress = dl ? ` · ${dl.pct || 0}% (${dl.downloaded_human || '0 B'} / ${dl.total_human || '?'})` : '';
        $('simpleScoutStatus').textContent = `${text('downloading')} · ${job.status}${progress}`;
        await delay(2500);
        job = (await json(`/api/quick-load/${encodeURIComponent(job.id)}`)).job;
      }
      if (job?.status === 'completed') {
        const failedSync = Object.entries(job.sync || {}).filter(([, result]) => !result?.ok).map(([name]) => name);
        $('simpleScoutStatus').textContent = failedSync.length
          ? (lang() === 'es' ? `Modelo preparado; falló la sincronización de ${failedSync.join(', ')}.` : `Model prepared; ${failedSync.join(', ')} sync failed.`)
          : (lang() === 'es' ? 'Modelo preparado y agentes sincronizados.' : 'Model prepared and agents synced.');
        showStep(4);
        await refresh();
      } else {
        $('simpleScoutStatus').textContent = `${text('error')}${job?.error || 'Quick Load failed'}`;
      }
    } catch (error) { $('simpleScoutStatus').textContent = `${text('error')}${error.message}`; }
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
  async function waitForPrepare(jobId) {
    while (true) {
      await delay(2000);
      const current = await json(`/api/onboarding/status?profile=${encodeURIComponent(profile)}`);
      const job = current.prepare;
      if (!job || job.id !== jobId) continue;
      $('simpleMessage').textContent = `${text('preparing')} · ${job.status}`;
      if (job.status === 'ready') return job;
      if (job.status === 'error') throw new Error(job.error || 'Preparation failed');
    }
  }
  async function prepare() {
    const select = $('simpleModelSelect');
    const modelPath = select.value;
    if (!modelPath) { $('simpleMessage').textContent = text('noModel'); return; }
    const engine = select.selectedOptions[0]?.dataset.engine || status?.recommendation?.engine;
    $('simpleMessage').textContent = text('loading');
    try {
      const result = await json('/api/onboarding/prepare', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ engine, model_path: modelPath }) });
      const prepared = result.job?.id ? await waitForPrepare(result.job.id) : null;
      $('simpleMessage').textContent = prepared?.action === 'kept_running'
        ? (lang() === 'es' ? 'El motor ya estaba activo; no se reinició ni se cambió su modelo.' : 'The engine was already running; its model was left unchanged.')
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
    $('simpleMessage').textContent = text('syncDone') + results.map((item) => item.status === 'fulfilled' && item.value?.ok !== false ? 'OK' : 'ERR').join(' · ');
  }
  function init() {
    $('btnSimpleMode').addEventListener('click', () => mode(!document.body.classList.contains('simple-mode')));
    $('btnSimpleRefresh').addEventListener('click', refresh);
    $('simpleScan').addEventListener('click', refresh);
    $('simpleBack').addEventListener('click', () => showStep(step - 1));
    $('simpleNext').addEventListener('click', () => step === 3 ? prepare() : showStep(step + 1));
    $('simplePrepare').addEventListener('click', prepare);
    $('simpleTest').addEventListener('click', quickTest);
    $('simpleSync').addEventListener('click', syncAgents);
    $('simpleOpenCatalog').addEventListener('click', () => { mode(false); if (typeof window.switchTab === 'function') window.switchTab('models'); });
    $('simpleScout').addEventListener('click', scout);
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
