# Independent review through MCP

Hermes and Pi can use the Hub's native MCP connection to ask a second model for a review. This is an advisory text-only review, not permission to change files or publish anything. It does not execute the submitted code and cannot establish that tests passed.

Configure the existing `slickhub_swarm` MCP connection with the Hub URL and an `Authorization: Bearer <HUB_API_KEY>` header. Inside the Docker network the URL is `http://slickhub-hub:8765/mcp`; outside Docker use your Hub's HTTPS address. Keep the actual key in the client's private configuration, never in a diff or commit. The node's existing Hermes/Pi synchronization installs the native MCP connection; no extra Python plugin or dependency is needed.

1. Call `swarm_list_models` to get the exact IDs of currently online models.
2. Choose a reviewer different from the model that wrote the change. A different machine is preferable when available.
3. Remove credentials, private prompts and personal data from the diff. Call `swarm_review` with `model`, `diff`, optional `context` containing requirements and test evidence, and optional `author_model`. The tool rejects an identical author/reviewer ID and oversized inputs.
4. Check each finding against the actual code. Run the proposed tests yourself, fix accepted findings and ask for another review when appropriate. The operator, not the reviewer, decides whether to merge or publish.

For example, the `tools/call` parameters are:

```json
{
  "name": "swarm_review",
  "arguments": {
    "model": "mac-mini/reviewer-model",
    "author_model": "desktop/author-model",
    "diff": "--- a/example.py\n+++ b/example.py\n@@ -1 +1 @@\n-print(1)\n+print(2)",
    "context": "Review compatibility and missing tests. No tests have been run."
  }
}
```

The response contains `role: reviewer`, `advisory_only: true` and the model's review. The requested JSON verdict and findings are model-generated text, not a validated approval certificate. Submitted material is marked as untrusted, but prompt instructions alone are not a security sandbox. The worker's inference-only execution boundary is what prevents this tool from executing shell commands or changing host files.

# Revisión independiente mediante MCP

Hermes y Pi pueden usar su conexión MCP nativa al Hub para pedir una revisión a otro modelo. Configura `slickhub_swarm` con la URL del Hub y la cabecera `Authorization: Bearer <HUB_API_KEY>`. Dentro de Docker la URL es `http://slickhub-hub:8765/mcp`; fuera, usa la dirección HTTPS del Hub. La sincronización existente instala esta conexión sin otro plugin de Python.

Consulta `swarm_list_models`, elige un modelo distinto del autor y elimina los secretos del diff. Llama a `swarm_review` con `model`, `diff`, `context` opcional y `author_model` opcional. Comprueba los hallazgos contra el código y ejecuta los tests por tu cuenta. La revisión no modifica archivos, no acredita que los tests hayan pasado y nunca autoriza una publicación. El texto generado no sustituye al aislamiento del worker ni a la decisión de quien mantiene el proyecto.
