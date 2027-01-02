# SlickHub: handover

## Estado del Hub

La instalación central está en `oscar@192.168.100.10`, en `~/slickhub`. Los servicios `slickhub-hub` y `hermes-central` están activos. El Hub se reconstruyó desde el código del checkout y responde saludable en el puerto 8765. Hermes conserva el modelo local `wizza/atomicchat__qwen4-35b-a3b-uncensored-gguf` y apunta al Hub.

El rechazo venía de la validación del cuerpo de inferencia en el Hub y el worker. Se quitó esa validación y el Hub se reconstruyó. La salud del Hub y sus dos conexiones de nodos se confirmaron después del reinicio. Hermes volvió a llegar al Hub, pero sus logs mostraron que el worker Windows aún estaba ejecutando la versión vieja y devolvía `Only bounded text inference is permitted`. El código local del worker ya reenvía el cuerpo sin normalizar; falta instalar esa versión en Windows y reiniciar solo el sidecar SlickHub. No se ha confirmado todavía una petición real de Hermes exitosa.

La suite completa pasó: 25 módulos Python, 7 pruebas JavaScript y 2 pruebas Rust. Incluye una petición sintética de más de 256 KiB reenviada sin cambios. Aún no se ha confirmado una petición real de Hermes exitosa.

## Resumen de cambios del sprint

| Área | Cambios incluidos | Estado y verificación |
|---|---|---|
| Hub Central y acceso | Hub en Docker, admisión y revocación de nodos, Webapp bilingüe, sesiones, CAPTCHA, enlaces temporales de alta, pairing QR de un solo uso y controles de intentos. | En el host está activo y saludable. Los tests del Hub cubren autenticación, pairing y WebSocket. |
| Inferencia entre Hub y nodos | Tareas firmadas, límites de concurrencia y cuota, expiración, cancelación, anti-replay y kill switch local. Los cuerpos pasan sin normalización. | Tests dirigidos pasan. El Hub ya está actualizado; el worker Windows aún debe recibir el cambio y reiniciarse. Hermes real todavía no está verificado. |
| Compatibilidad Hermes | Hermes usa el endpoint Chat Completions del Hub. El Hub y el worker reenvían los cuerpos sin validación de campos o tamaño. | Pendiente de actualizar y reiniciar el sidecar Windows para probar el recorrido real desde Hermes. |
| MCP y Swarm | Servidor MCP con lista de modelos, consulta y revisión de solo lectura; sincronización de proveedores y manejo de nodos y modelos en línea. | Tests de MCP y Swarm pasan. El catálogo `/v1/models` agrega modelos de los nodos conectados, incluidos nodos remotos. |
| Selección, scouting y Quick Load | Selección de modelo local según hardware, scouting con caché y recomendaciones filtradas, y flujo de descarga, preparación, arranque y sincronización. | Tests de selección, scouting y carga rápida pasan con fixtures; no se descargaron pesos reales en esas pruebas. |
| Configuración inicial de Hermes | Bootstrap con las APIs propias de Hermes para Webapp y autenticación, contraseña privada de primer uso y configuración MCP. La reparación conserva la configuración existente. | Se eliminó el proveedor catch-all que el bootstrap agregaba y se dejó de reemplazar el modelo seleccionado. No se modificó el modelo de la instalación existente. |
| Instalación y mantenimiento | Despliegue guiado, diagnóstico, reparación, migración y actualización remota del Hub; actualización remota de nodos macOS con comandos acotados. | Tests de scripts y simulación SSH pasan. No se publicaron cambios a GitHub. |
| Escritorio y actualizador | App Tauri/headless, persistencia de datos, importación/exportación de backup y base del actualizador firmado. | Tests Rust de derivación/verificación pasan. Para una publicación firmada real todavía hace falta configurar el secreto de firma del propietario. |
| Asistente del nodo | Flujo guiado de escaneo, perfil, preparación del motor y prueba; mejoras del sidecar Windows para instalación y persistencia tras cerrar SSH. | Tests de onboarding y contratos pasan; el sprint registró una verificación real adicional en Windows. |

## Por qué aparecieron referencias a OpenAI

El commit `961118a` añadió al bootstrap de instalaciones nuevas un proveedor Hermes llamado `slickhub`, con el Hub como `base_url`, `transport: chat_completions` y `key_env: OPENAI_API_KEY`; además lo seleccionó como modelo predeterminado. La justificación técnica fue que el Hub habla un formato compatible con OpenAI Chat Completions. Eso no conecta con la API remota de OpenAI ni trae modelos de OpenAI, pero sí fue una decisión no pedida: creó un proveedor genérico y podía reemplazar la selección local de Hermes. Se retiró del bootstrap y del script de reparación.

Hay otra fuente de confusión: `/v1/models` enumera modelos de todos los nodos conectados. En la comprobación del host aparecían el modelo del PC con NVIDIA y otro de `macbook-air.local`. Son modelos servidos por nodos del Swarm mediante la API compatible, no modelos descargados de OpenAI. No se desconectó el MacBook ni se cambió ese catálogo porque eso podría alterar el Swarm; queda pendiente acordar si Hermes debe ver solo una lista local.

## Cambios desplegados directamente en el host

El Hub se reconstruyó después de quitar la validación del cuerpo. También se copiaron los cambios de bootstrap, reparación y Compose para que los próximos arranques no fuercen un proveedor o modelo. Se restauró `server.py` del checkout remoto al contenido de `HEAD` después de detectar que una copia intermedia había incluido un cambio que no correspondía al servicio del Hub. El contenedor final no usa ese cambio. No se tocaron claves ni credenciales.

El host mantiene cambios copiados directamente para el Hub; la actualización del worker Windows debe hacerse desde el checkout de SlickHub en ese equipo con `setup/hot-swap-server.ps1`, una vez que ese checkout tenga estos cambios.

## Pendiente

1. Confirmar con el propietario si Hermes debe mostrar únicamente modelos del nodo local o si debe seguir mostrando todos los nodos conectados.
2. Si el catálogo local-only es el objetivo, implementar esa separación sin quitar el enrutamiento del Swarm.
3. Actualizar el checkout del worker Windows y ejecutar `setup/hot-swap-server.ps1`; comprobar después una petición real de Hermes.
4. No parar ni reiniciar Wizza durante el hot-swap del sidecar.
