# Guided node setup

New browser profiles open in Simple mode. The header button switches back to the full Advanced interface, and both modes retain the existing themes, including CLASSIC. Simple mode keeps the hardware summary available through four steps.

1. Check the detected GPU/unified memory, RAM and free disk space.
2. Choose Speed, Balanced or Accuracy. Recommendations favour smaller models, a middle-sized fit or the largest fitting model respectively, while keeping an already-loaded model rather than restarting it.
3. Choose a complete local GGUF, or select a scouting recommendation for Quick Load. The existing resumable downloader handles the model; engine installation and preparation report their progress before the wizard advances.
4. Send a short test prompt and synchronize Hermes/Pi. A sync failure is reported separately from successful model preparation.

The guided downloader currently uses GGUF with llama-server. Automatic selection on joining a Hub can also use an installed MLX LM engine with a complete local safetensors directory; it checks all shards and passes the directory, not an individual shard, to MLX. Existing inference engines are left running. Wizza is never stopped or restarted, and an active Wizza blocks Quick Load from starting another engine.

The scout refreshes metadata after startup and then every six hours, caches it locally, and never downloads model weights on its own. It asks Hugging Face specifically for GGUF models and checks the hardware fit before offering them. Reddit activity is an optional ranking signal. During live validation Hugging Face returned recommendations, but Reddit rejected unauthenticated requests with HTTP 403 (and rate-limited its public feed); the UI reports that source as unavailable and continues using HF. No proxy or access-control workaround is used. Set `model_scout_enabled` to false in private node configuration to disable scheduled scouting.

The Hermes Web tab derives port 9120 from the Hub hostname in branch mode and defaults to localhost in standalone/ad-hoc mode. An explicit address overrides that choice. Because browsers cannot reliably diagnose cross-origin iframe failures, the fallback explanation and Open in browser button remain available even after a frame load event. HTTPS pages may block an HTTP iframe; configure HTTPS or open Hermes separately rather than weakening browser protections.

Run `uv run python tests/run_tests.py --browser` for the maintained Python, JavaScript and disposable Chrome checks. API/engine/download operations in the node browser test are mocked, so the test cannot change real engines or download weights. The Hub browser test uses a separate temporary account and data directory. Both tests delete their Chrome profiles after Chrome exits.

# Configuración guiada del nodo

El modo sencillo muestra cuatro pasos: revisar recursos, elegir Velocidad/Equilibrio/Precisión, preparar o descargar el modelo y probar una pregunta. El botón de la cabecera conserva el acceso a la interfaz avanzada y a CLASSIC. Quick Load reutiliza las descargas reanudables, prepara llama-server y sincroniza los agentes; no toca Wizza ni reemplaza un motor activo sin avisar.

El scout consulta metadatos cada seis horas y no descarga pesos por su cuenta. Reddit puede rechazar peticiones sin autenticar; en ese caso se muestra el aviso y se conservan las recomendaciones de Hugging Face. La pestaña Hermes mantiene un botón para abrir la app fuera del iframe cuando CSP, X-Frame-Options o contenido mixto impiden verla integrada.
