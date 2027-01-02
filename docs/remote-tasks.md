# Remote inference boundary

The Hub signs each task for the approved node and includes a request ID and absolute deadline. The worker checks the signature, node ID, expiry and replay cache before forwarding a normalized OpenAI chat request to its loopback inference endpoint. It never interprets a remote message as a command, file operation or arbitrary URL.

Each node permits two active requests and eight waiting requests. Admission is FIFO and bounded even when requests arrive simultaneously. The generation budget is 65,536 reserved output tokens per minute, with 2,048 output tokens by default and a maximum of 32,768 per request. Cancelled or expired queue entries release their reservations. Input is separately bounded to 256 KiB and 128 messages; this is a byte/message limit, not a model-specific prompt-token count. An absolute deadline of at most 180 seconds includes queueing and inference, and both HTTP and MCP use the same limits.

The local **Accept remote inference** switch rejects remote tasks. Changing it restarts only the outgoing Hub connection and cancels that connection's active tasks; it does not stop any inference engine. Requests already waiting also recheck the switch before dispatch. The local `proxy_guard` configuration remains authoritative: block mode rejects the request, while flag mode permits it. Only action, event ID and match count reach the Hub's persisted alert history, not the prompt or a private snippet.

OpenAI function declarations, tool-call history and structured-output schemas can be forwarded as bounded JSON inference data. They are not executed by the worker. Names, shapes and call IDs are checked, and external schema references, multimedia URLs and arbitrary runtime fields are rejected. This keeps Hermes' tool-aware model requests working without adding a remote tool runner. The caller remains responsible for any later, separately authorized tool execution outside this inference boundary.

This is not an operating-system sandbox for the installed model server or its plugins. Those runtimes must be trusted or separately isolated with the operating system/container configuration appropriate to the engine. A malicious local engine is outside the protocol's protection. Use WSS when the Hub connection crosses an untrusted network and keep each node's token private.

Updated workers reject unsigned tasks by default. An old Hub can be used temporarily only with the explicit local `central_hub_allow_legacy_unsigned: true` migration setting; remove that exception after upgrading the Hub. New Hubs include signed envelopes while retaining the ordinary body for older workers. The Hub exposes each updated worker's advertised protocol and limits through `/api/nodes`.

# Límite de inferencia remota

El Hub firma las tareas para cada nodo y el worker comprueba identidad, caducidad y repetición antes de llamar a su endpoint local. No ejecuta comandos ni operaciones sobre archivos, y no acepta una URL arbitraria como destino. Cada nodo limita la concurrencia a dos tareas, mantiene una cola de ocho y reserva hasta 65.536 tokens de salida por minuto. El límite de entrada es de bytes y mensajes, no una cuenta exacta de tokens del prompt.

El interruptor local permite bloquear la inferencia remota sin parar motores. Las reglas locales de `proxy_guard` siguen aplicándose, y el historial central recibe únicamente metadatos de las alertas. Las definiciones de herramientas de OpenAI y sus resultados son datos JSON para el modelo: el worker no ejecuta esas herramientas. Los runtimes instalados deben ser de confianza o aislarse por separado; estas comprobaciones no sustituyen a un sandbox del sistema operativo.
