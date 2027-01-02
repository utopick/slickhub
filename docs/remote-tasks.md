# Remote inference tasks

The Hub signs each task for the approved node and includes a request ID and deadline. The worker checks the signature, node ID, expiry and replay cache before forwarding the chat-completion body to its local inference endpoint. The Hub and worker do not normalize or reject the request based on its fields, tool history, message count or body size. The model server may reject a request it does not support.

Each node permits two active requests and eight waiting requests. Admission is FIFO, and the token quota reserves up to 65,536 output tokens per minute. Reservation accounting uses the request's `max_tokens` or `max_completion_tokens` value when it is a positive integer; otherwise it uses the default reservation of 2,048. This accounting does not rewrite the request body. Tasks have a deadline of at most 180 seconds, including queueing and inference.

The local **Accept remote inference** switch can reject remote tasks without stopping inference engines. Requests waiting in the queue check the switch again before dispatch. The local `proxy_guard` remains active: block mode rejects matching messages, while flag mode allows them and reports only alert metadata to the Hub. The worker forwards tool definitions and tool-call history as model input; it does not execute tools.

The worker only sends inference to its configured loopback chat-completion endpoint. Request bodies are signed as part of the task, and the worker verifies the signature before forwarding them. These checks do not make an installed model server or its plugins an operating-system sandbox. Keep that runtime trusted or isolate it separately, and use WSS when the Hub connection crosses an untrusted network.

Updated workers reject unsigned tasks by default. An old Hub can be used temporarily only with the explicit local `central_hub_allow_legacy_unsigned: true` migration setting; remove that exception after upgrading the Hub. The Hub exposes each worker's advertised protocol and limits through `/api/nodes`.

# Tareas de inferencia remota

El Hub firma cada tarea e incluye el identificador del nodo, un ID de petición y una fecha límite. El worker comprueba la firma, el nodo, la caducidad y que la petición no se haya repetido antes de reenviar el cuerpo de chat completions al motor local. El Hub y el worker no normalizan ni rechazan el cuerpo por sus campos, el historial de herramientas, el número de mensajes o su tamaño. El servidor del modelo puede rechazar campos que no admita.

Cada nodo permite dos tareas activas y ocho en cola. La admisión es FIFO y la cuota contabiliza hasta 65.536 tokens de salida reservados por minuto. Para esa contabilidad se usa `max_tokens` o `max_completion_tokens` si es un entero positivo; en caso contrario se reserva el valor predeterminado de 2.048. Esto no modifica el cuerpo de la petición. El plazo máximo de una tarea es de 180 segundos, incluida la espera en cola y la inferencia.

El interruptor local **Accept remote inference** puede rechazar tareas remotas sin parar los motores. Las peticiones en cola vuelven a comprobar el interruptor antes de enviarse. `proxy_guard` sigue activo: el modo de bloqueo rechaza mensajes coincidentes y el modo de aviso los permite y envía al Hub solo metadatos de la alerta. El worker reenvía las definiciones de herramientas y su historial como entrada del modelo, pero no ejecuta esas herramientas.

El worker solo envía inferencias al endpoint local configurado. La petición forma parte de la tarea firmada y el worker comprueba esa firma antes de reenviarla. Estas comprobaciones no convierten al servidor del modelo ni a sus plugins en un sandbox del sistema operativo. Mantén ese motor bajo confianza o aíslalo por separado, y usa WSS si la conexión con el Hub atraviesa una red no confiable.

Los workers actualizados rechazan tareas sin firma de forma predeterminada. Un Hub antiguo solo se puede usar temporalmente con la opción local explícita `central_hub_allow_legacy_unsigned: true`; quítala después de actualizar el Hub. El Hub muestra el protocolo y los límites anunciados por cada worker en `/api/nodes`.
