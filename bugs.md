# Bugs

## [macOS] La app se queda en blanco al arrancar tras actualizarla

- **Fecha:** 2027-01-02
- **Plataforma:** macOS (Apple Silicon, `/Applications/SlickHub.app`)
- **Versión:** `v0.2.5` (tras actualizar desde `v0.2.4`)
- **Estado:** Abierto
- **Descripción:** Al abrir `SlickHub.app` inmediatamente después de reemplazar `/Applications/SlickHub.app` con la nueva versión, la ventana de Tauri se queda en blanco.
- **Notas / posibles causas a revisar:**
  - Carrera entre la apertura de la ventana Tauri (`http://127.0.0.1:8765`) y el arranque del sidecar `slickhub-server`.
  - Proceso `slickhub-server` previo aún vivo o puerto `8765` ocupado / caché de WebKit tras el reemplazo del bundle.
  - Verificar si cerrar y volver a abrir la app o esperar a que el sidecar responda (`/api/health` / retry en `src-tauri/src/main.rs`) evita la pantalla en blanco.
