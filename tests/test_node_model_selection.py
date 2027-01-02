"""Pure tests for on-disk node model selection; never starts an engine."""
from core.domain.node_model_selection import select_node_model


def test_prefers_loaded_model_even_when_disk_model_is_better_fit() -> None:
    choice = select_node_model(
        [{"name": "new.gguf", "path": "/models/new.gguf", "ext": ".gguf", "size_bytes": 1_000_000_000, "loadable": True}],
        {"gpu_arch": {"arch": "ada", "label": "Ada"}, "vram_gb": 24, "ram_gb": 64},
        {"llama-server"}, set(), [{"id": "active-qwen", "formula": "ollama", "loaded": True}],
    )
    assert choice == {"action": "keep_loaded", "engine": "ollama", "model": "active-qwen", "model_path": ""}


def test_selects_fitting_local_gguf_and_avoids_running_or_wizza_engine() -> None:
    choice = select_node_model(
        [
            {"name": "small.gguf", "path": "/models/small.gguf", "ext": ".gguf", "size_bytes": 2 * 1024**3, "loadable": True, "modified": 1},
            {"name": "too-big.gguf", "path": "/models/big.gguf", "ext": ".gguf", "size_bytes": 100 * 1024**3, "loadable": True, "modified": 2},
        ],
        {"gpu_arch": {"arch": "ada", "label": "Ada"}, "vram_gb": 12, "ram_gb": 32},
        {"llama-server", "wizza"}, set(), [],
    )
    assert choice and choice["engine"] == "llama-server"
    assert choice["model_path"] == "/models/small.gguf"
    assert choice["action"] == "start_engine"
    assert select_node_model(
        [{"name": "small.gguf", "path": "/models/small.gguf", "ext": ".gguf", "size_bytes": 2 * 1024**3, "loadable": True}],
        {"gpu_arch": {"arch": "ada", "label": "Ada"}, "vram_gb": 12, "ram_gb": 32},
        {"llama-server"}, {"llama-server"}, [],
    ) is None


def test_profile_changes_size_tradeoff_within_same_fit_tier() -> None:
    models = [
        {"name": "small.gguf", "path": "/small.gguf", "ext": ".gguf", "size_bytes": 2 * 1024**3, "loadable": True},
        {"name": "large.gguf", "path": "/large.gguf", "ext": ".gguf", "size_bytes": 6 * 1024**3, "loadable": True},
    ]
    hw = {"gpu_arch": {"arch": "ada", "label": "Ada"}, "vram_gb": 12, "ram_gb": 32}
    speed = select_node_model(models, hw, {"llama-server"}, set(), [], "speed")
    accuracy = select_node_model(models, hw, {"llama-server"}, set(), [], "accuracy")
    assert speed and speed["model"] == "small.gguf"
    assert accuracy and accuracy["model"] == "large.gguf"


def test_balanced_profile_differs_from_speed_and_accuracy() -> None:
    hw = {'gpu_arch': {'arch': 'ada', 'label': 'Ada'}, 'vram_gb': 16, 'ram_gb': 32}
    models = [{'name': f'{size}.gguf', 'path': f'/{size}.gguf', 'ext': '.gguf',
               'size_bytes': size * 1024**3, 'loadable': True} for size in (2, 8, 10)]
    choices = {profile: select_node_model(models, hw, {'llama-server'}, set(), [], profile)['model']
               for profile in ('speed', 'balanced', 'accuracy')}
    assert choices == {'speed': '2.gguf', 'balanced': '8.gguf', 'accuracy': '10.gguf'}


def test_no_safe_engine_means_no_start() -> None:
    assert select_node_model(
        [{"name": "x.gguf", "path": "/x.gguf", "ext": ".gguf", "size_bytes": 2 * 1024**3, "loadable": True}],
        {"gpu_arch": {"arch": "cpu", "label": "CPU"}, "vram_gb": 0, "ram_gb": 2},
        {"wizza"}, set(), [],
    ) is None
