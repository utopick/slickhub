(function (root) {
  'use strict';

  function automaticHermesUrl(mode) {
    if (!mode || mode.swarm_mode !== 'hub' || !mode.central_hub_url) return 'http://127.0.0.1:9120/';
    try {
      const hub = new URL(mode.central_hub_url);
      hub.protocol = 'http:';
      hub.port = '9120';
      hub.pathname = '/';
      hub.search = '';
      hub.hash = '';
      hub.username = '';
      hub.password = '';
      return hub.href;
    } catch {
      return 'http://127.0.0.1:9120/';
    }
  }

  function resolveHermesUrl(mode, userOverride) {
    return String(userOverride || '').trim() || automaticHermesUrl(mode);
  }

  function frameNotice(lang) {
    return lang === 'es'
      ? 'El iframe puede estar bloqueado por CSP o X-Frame-Options. La carga no se puede confirmar desde otro origen. Usa Abrir en navegador si no ves Hermes.'
      : 'The iframe may be blocked by CSP or X-Frame-Options. Cross-origin framing cannot be confirmed here. Use Open in browser if Hermes is not visible.';
  }

  function mixedContentNotice(lang) {
    return lang === 'es'
      ? 'El contenido HTTP de Hermes puede estar bloqueado en esta página segura. Usa Abrir en navegador o configura HTTPS.'
      : 'HTTP Hermes content may be blocked on this secure page. Use Open in browser or configure HTTPS.';
  }

  function invalidUrlNotice(lang) {
    return lang === 'es'
      ? 'Introduce una dirección HTTP o HTTPS válida.'
      : 'Enter a valid HTTP(S) address.';
  }

  function unsafeUrlNotice(lang) {
    return lang === 'es'
      ? 'Solo se permiten direcciones HTTP(S) sin credenciales incluidas.'
      : 'Only HTTP(S) addresses without embedded credentials are allowed.';
  }

  const api = { automaticHermesUrl, resolveHermesUrl, frameNotice, mixedContentNotice, invalidUrlNotice, unsafeUrlNotice };
  root.SlickHubHermesWeb = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
