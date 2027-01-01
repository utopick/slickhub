"""Chequeos rápidos del guard anti-bucle (anti_loop.py). Run: python tests/test_anti_loop.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import anti_loop


def test_apply_request_guards_defaults_and_override() -> None:
    s_def = anti_loop.get_settings({})
    assert s_def["enabled"] is False and s_def["presence_penalty"] == 0.6

    s = anti_loop.get_settings({"anti_loop": {"enabled": True}})
    assert s["enabled"] is True and s["presence_penalty"] == 0.6

    b1 = anti_loop.apply_request_guards({"model": "qwen4", "messages": [{"role": "user", "content": "hi"}]}, s)
    assert b1["presence_penalty"] == 0.6
    assert "chat_template_kwargs" not in b1

    # No sobrescribe valores explícitos del cliente
    b2 = anti_loop.apply_request_guards({"model": "qwen4", "presence_penalty": 0.1, "temperature": 0.0}, s)
    assert b2["presence_penalty"] == 0.1
    assert b2["temperature"] == 0.0  # avoid_greedy=False por defecto

    # avoid_greedy=True reemplaza temperature=0
    s_g = anti_loop.get_settings({"anti_loop": {"enabled": True, "avoid_greedy": True, "default_temperature": 0.7}})
    b3 = anti_loop.apply_request_guards({"model": "qwen4", "temperature": 0.0}, s_g)
    assert b3["temperature"] == 0.7


def test_disable_thinking_and_concise_prompt() -> None:
    s = anti_loop.get_settings({"anti_loop": {"enabled": True, "disable_thinking": False, "concise_prompt": True}})
    b1 = anti_loop.apply_request_guards(
        {"model": "qwen4", "messages": [{"role": "user", "content": "hola"}]},
        s,
        no_think_header=True,
    )
    assert b1["chat_template_kwargs"]["enable_thinking"] is False
    assert b1["messages"][0]["role"] == "system"
    assert anti_loop.CONCISE_SYSTEM_HINT in b1["messages"][0]["content"]

    b2 = anti_loop.apply_request_guards(
        {"model": "qwen4", "messages": [{"role": "system", "content": "Sé breve."}]},
        s,
    )
    assert len(b2["messages"]) == 1 and "Sé breve." in b2["messages"][0]["content"]


def test_repetition_loop_detection() -> None:
    phrase = "Wait, let me double check that step again carefully before answering. "
    mon = anti_loop.LoopMonitor(max_thinking_chars=5000, window_chars=900, min_chunk=40, min_repeats=3)
    assert mon.feed_reasoning(phrase) is None
    assert mon.feed_reasoning(phrase) is None
    assert mon.feed_reasoning(phrase) == "repetition_loop"

    # Texto normal sin ciclos
    normal = anti_loop.LoopMonitor(max_thinking_chars=5000, window_chars=900, min_chunk=40, min_repeats=3)
    assert normal.feed_content("La respuesta es 42 porque la suma de los términos da exactamente ese valor.") is None


def test_inline_think_budget() -> None:
    mon = anti_loop.LoopMonitor(max_thinking_chars=60, window_chars=500, min_chunk=40, min_repeats=3)
    assert mon.feed_content("<think>primero pienso un poco ") is None
    assert mon.feed_content("y ahora sigo pensando demasiado rato más allá del límite permitido</think>hola") == "thinking_budget"


def test_build_steer_retry_body() -> None:
    orig = {
        "model": "qwen4",
        "presence_penalty": 0.4,
        "messages": [{"role": "user", "content": "Explica algo"}],
    }
    s = anti_loop.get_settings({"anti_loop": {"enabled": True, "soft_steer": True, "presence_penalty": 0.6}})
    retry = anti_loop.build_steer_retry_body(orig, s, reason="repetition_loop")
    # No muta el original
    assert len(orig["messages"]) == 1
    assert "chat_template_kwargs" not in orig
    # Reintento con steering
    assert retry["presence_penalty"] >= 0.9
    assert retry["chat_template_kwargs"]["enable_thinking"] is False
    assert retry["messages"][-1]["role"] == "user"
    assert anti_loop.STEER_RETRY_HINT in retry["messages"][-1]["content"]
    # thinking_budget usa mensaje específico
    retry2 = anti_loop.build_steer_retry_body(orig, s, reason="thinking_budget")
    assert "presupuesto" in retry2["messages"][-1]["content"].lower()


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
    print("anti_loop: todos los chequeos pasan")
