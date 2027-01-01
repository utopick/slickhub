"""Guard anti-bucle y presupuesto de <think> para el proxy /v1/chat/completions.

Diseñado para cortar el razonamiento cíclico de Qwen (STQ / MoE) sin tocar
los pesos del modelo ni romper sintaxis de código:
  1) Inyección suave de presence_penalty (solo si el cliente no lo envió).
  2) Opción disable_thinking (chat_template_kwargs.enable_thinking = False) o
     cabecera X-Hub-No-Think: 1.
  3) Opción concise_prompt (añade una instrucción breve al system prompt).
  4) Monitor en streaming: detecta repetición en ventana deslizante y tope de
     caracteres dentro de reasoning_content / <think>.
"""
from __future__ import annotations

import re
from typing import Any

CONCISE_SYSTEM_HINT = (
    "Razonamiento corto y directo: no repitas verificaciones ni reconsideres "
    "decisiones ya tomadas. Pasa rápido a la respuesta final."
)

STEER_RETRY_HINT = (
    "Deja de repetir o sobre-analizar. Responde ahora directamente de forma clara y concisa."
)

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "soft_steer": True,
    "presence_penalty": 0.6,
    "avoid_greedy": False,
    "default_temperature": 0.7,
    "disable_thinking": False,
    "concise_prompt": False,
    "max_thinking_chars": 0,
    "loop_window_chars": 1600,
    "loop_min_chunk": 120,
    "loop_min_repeats": 4,
}

_THINK_OPEN = re.compile(r"<think>", re.IGNORECASE)
_THINK_CLOSE = re.compile(r"</think>", re.IGNORECASE)


def get_settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    raw = (cfg or {}).get("anti_loop")
    merged = dict(DEFAULTS)
    if isinstance(raw, dict):
        for k, default in DEFAULTS.items():
            if k not in raw or raw[k] is None:
                continue
            if isinstance(default, bool):
                merged[k] = bool(raw[k])
            elif isinstance(default, int):
                try:
                    merged[k] = max(0, int(raw[k]))
                except (TypeError, ValueError):
                    pass
            elif isinstance(default, float):
                try:
                    merged[k] = float(raw[k])
                except (TypeError, ValueError):
                    pass
            else:
                merged[k] = raw[k]
    return merged


def apply_request_guards(
    body: dict[str, Any],
    settings: dict[str, Any],
    *,
    no_think_header: bool = False,
) -> dict[str, Any]:
    """Devuelve una copia de `body` con los guards de sampling/prompt aplicados."""
    fwd = dict(body)
    if not settings.get("enabled", True) and not no_think_header:
        return fwd

    if settings.get("enabled", True):
        pp = float(settings.get("presence_penalty") or 0.0)
        if pp > 0 and "presence_penalty" not in fwd:
            fwd["presence_penalty"] = pp

        if settings.get("avoid_greedy"):
            temp = fwd.get("temperature")
            if temp is not None:
                try:
                    if float(temp) <= 0.0:
                        fwd["temperature"] = float(settings.get("default_temperature") or 0.7)
                except (TypeError, ValueError):
                    pass

        if settings.get("concise_prompt"):
            msgs = fwd.get("messages")
            if isinstance(msgs, list):
                new_msgs = [dict(m) if isinstance(m, dict) else m for m in msgs]
                sys_idx = next(
                    (i for i, m in enumerate(new_msgs) if isinstance(m, dict) and m.get("role") == "system"),
                    None,
                )
                if sys_idx is not None:
                    cur = str(new_msgs[sys_idx].get("content") or "")
                    if CONCISE_SYSTEM_HINT not in cur:
                        new_msgs[sys_idx]["content"] = (cur.rstrip() + "\n\n" + CONCISE_SYSTEM_HINT).strip()
                else:
                    new_msgs.insert(0, {"role": "system", "content": CONCISE_SYSTEM_HINT})
                fwd["messages"] = new_msgs

    if settings.get("disable_thinking") or no_think_header:
        ctk = dict(fwd.get("chat_template_kwargs") or {}) if isinstance(fwd.get("chat_template_kwargs"), dict) else {}
        ctk["enable_thinking"] = False
        fwd["chat_template_kwargs"] = ctk

    return fwd


def build_steer_retry_body(
    fwd: dict[str, Any],
    settings: dict[str, Any],
    *,
    reason: str | None = None,
) -> dict[str, Any]:
    """Construye una petición de reintento (Soft-Steer) para sacar al modelo del bucle."""
    retry = dict(fwd)
    pp = float(fwd.get("presence_penalty") or 0.0)
    base_pp = float(settings.get("presence_penalty") or 0.6)
    retry["presence_penalty"] = min(1.5, max(pp, base_pp, 0.9))

    ctk = dict(retry.get("chat_template_kwargs") or {}) if isinstance(retry.get("chat_template_kwargs"), dict) else {}
    ctk["enable_thinking"] = False
    retry["chat_template_kwargs"] = ctk

    msgs = retry.get("messages")
    if isinstance(msgs, list):
        new_msgs = [dict(m) if isinstance(m, dict) else m for m in msgs]
        hint = STEER_RETRY_HINT
        if reason == "thinking_budget":
            hint = "Se agotó el presupuesto de razonamiento. Omite el análisis interno y da directamente la respuesta final concisa."
        if not (new_msgs and isinstance(new_msgs[-1], dict) and new_msgs[-1].get("content") == hint):
            new_msgs.append({"role": "user", "content": hint})
        retry["messages"] = new_msgs

    return retry


def detect_repetition(text: str, min_chunk: int = 48, min_repeats: int = 3) -> bool:
    """Detecta si un bloque cercano al final de `text` se repite >= min_repeats veces."""
    if min_chunk <= 0 or min_repeats < 2 or len(text) < min_chunk * min_repeats:
        return False
    tail_len = len(text)
    step = max(8, min_chunk // 3)
    # Probar algunos anclajes cerca del final (barato en streaming)
    start_floor = max(0, tail_len - min_chunk * 4)
    for end in range(tail_len, start_floor + min_chunk - 1, -step):
        needle = text[end - min_chunk:end]
        if not needle.strip():
            continue
        if text.count(needle) >= min_repeats:
            return True
    return False


class LoopMonitor:
    """Monitor incremental por petición para razonamiento cíclico y tope de <think>."""

    def __init__(
        self,
        *,
        max_thinking_chars: int = 12000,
        window_chars: int = 900,
        min_chunk: int = 48,
        min_repeats: int = 3,
    ) -> None:
        self.max_thinking_chars = max(0, int(max_thinking_chars))
        self.window_chars = max(200, int(window_chars))
        self.min_chunk = max(16, int(min_chunk))
        self.min_repeats = max(2, int(min_repeats))
        self.reasoning_chars = 0
        self._reasoning_tail = ""
        self._content_tail = ""
        self._in_think_tag = False
        self.tripped_reason: str | None = None

    def _trim(self, buf: str) -> str:
        if len(buf) > self.window_chars:
            return buf[-self.window_chars:]
        return buf

    def feed_reasoning(self, chunk: str) -> str | None:
        if self.tripped_reason or not chunk:
            return self.tripped_reason
        self.reasoning_chars += len(chunk)
        self._reasoning_tail = self._trim(self._reasoning_tail + chunk)
        if self.max_thinking_chars and self.reasoning_chars > self.max_thinking_chars:
            self.tripped_reason = "thinking_budget"
        elif detect_repetition(self._reasoning_tail, self.min_chunk, self.min_repeats):
            self.tripped_reason = "repetition_loop"
        return self.tripped_reason

    def feed_content(self, chunk: str) -> str | None:
        if self.tripped_reason or not chunk:
            return self.tripped_reason
        # Seguimiento básico de <think>...</think> incrustado en content
        pos = 0
        while pos < len(chunk):
            if self._in_think_tag:
                m = _THINK_CLOSE.search(chunk, pos)
                if m:
                    res = self.feed_reasoning(chunk[pos:m.start()])
                    self._in_think_tag = False
                    pos = m.end()
                    if res:
                        return res
                else:
                    return self.feed_reasoning(chunk[pos:])
            else:
                m = _THINK_OPEN.search(chunk, pos)
                if m:
                    plain = chunk[pos:m.start()]
                    if plain:
                        self._content_tail = self._trim(self._content_tail + plain)
                    self._in_think_tag = True
                    pos = m.end()
                else:
                    plain = chunk[pos:]
                    self._content_tail = self._trim(self._content_tail + plain)
                    break
        if detect_repetition(self._content_tail, self.min_chunk, self.min_repeats):
            self.tripped_reason = "repetition_loop"
        return self.tripped_reason
