"""Tests for AMD RDNA4/Radeon detection, engine compatibility, and Ocak/llama-server registration."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core.domain import hardware as hw
import server


def test_detect_amd_rdna4_and_rdna3() -> None:
    arch4 = hw.detect_gpu_arch("AMD Radeon RX 9070 XT")
    assert arch4["arch"] == "rdna4"
    assert "RDNA 4" in arch4["label"]

    arch3 = hw.detect_gpu_arch("AMD Radeon RX 7900 XTX")
    assert arch3["arch"] == "rdna3"

    arch_gen = hw.detect_gpu_arch("AMD Radeon Graphics")
    assert arch_gen["arch"] == "amd"


def test_amd_engine_compat() -> None:
    rdna4 = hw.detect_gpu_arch("AMD Radeon RX 9070 XT")

    tempest = hw.engine_arch_compat("tempest", rdna4)
    assert tempest["status"] == "ok" and tempest["recommended"] is True

    radiance = hw.engine_arch_compat("radiance", rdna4)
    assert radiance["status"] in ("ok", "off")

    ocak = hw.engine_arch_compat("ocak", rdna4)
    assert ocak["status"] == "ok" and ocak["recommended"] is True

    llama = hw.engine_arch_compat("llama-server", rdna4)
    assert llama["status"] == "ok" and llama["recommended"] is True

    wizza = hw.engine_arch_compat("wizza", rdna4)
    assert wizza["status"] == "off" and wizza["recommended"] is False

    basalt = hw.engine_arch_compat("basalt-ada", rdna4)
    assert basalt["status"] == "off"


def test_amd_model_fit_16gb_vram_32gb_ram() -> None:
    rdna4 = hw.detect_gpu_arch("AMD Radeon RX 9070 XT")
    profile = {"vram_gb": 16.0, "ram_gb": 32.0, "disk_tier": "nvme", "disk_mb_s": 3500, "gpu_arch": rdna4}

    fit_14b = hw.evaluate_model_fit({"title": "Qwen 14B Q4_K_M", "size_human": "8.8 GB", "formula": "llama-server"}, profile)
    assert fit_14b["tier"] == "vram" and fit_14b["recommended"] is True

    fit_moe = hw.evaluate_model_fit({"title": "Qwen3 30B-A3B Q4_K_M", "size_human": "18.5 GB", "formula": "ocak"}, profile)
    assert fit_moe["tier"] == "ram_offload" and fit_moe["recommended"] is True

    fit_basalt_nvidia = hw.evaluate_model_fit({"title": "Qwen4.basalt", "filename": "qwen4.basalt", "size_human": "10 GB", "formula": "basalt-ada"}, profile)
    assert fit_basalt_nvidia["tier"] == "incompatible"

    fit_basalt_tempest = hw.evaluate_model_fit({"title": "Muse Glimmer 1.5", "filename": "Muse-Glimmer-1.5-30B-STQ-2.50bpw-Attn3.00.basalt", "size_human": "12.4 GiB", "formula": "tempest"}, profile)
    assert fit_basalt_tempest["tier"] == "vram" and fit_basalt_tempest["recommended"] is True


def test_server_registers_ocak_and_llama_server() -> None:
    assert "ocak" in server.ENGINE_SPECS
    assert server.ENGINE_SPECS["ocak"]["port"] == 8091
    assert "llama-server" in server.ENGINE_SPECS
    assert server.ENGINE_SPECS["llama-server"]["port"] == 8081
    assert "tempest" in server.ENGINE_SPECS
    assert server.ENGINE_SPECS["tempest"]["port"] == 8092
    assert "radiance" in server.ENGINE_SPECS
    assert server.ENGINE_SPECS["radiance"]["port"] == 8093
    assert server.ENGINE_SPECS["radiance"]["os"] == ["linux"]
    catalog_ids = {m["id"] for m in server.CURATED_CATALOG}
    assert {
        "tempest-qwen4-nvfp4",
        "tempest-muse-stq-250",
        "tempest-qwen4-abliterated",
        "tempest-qwen38-flash-next",
        "ocak-qwen38-flash-next-gguf",
        "tempest-gemma4-basalt",
        "ocak-gemma4-26b-a4b",
        "tempest-nemochonk-95b",
        "ocak-nemochonk-gguf",
        "tempest-muse-glimmer-official",
        "llama-muse-glimmer-meta-gguf",
        "ocak-qwen3-30b-a3b",
        "llama-qwen3-14b",
        "llama-mistral-small-24b",
        "basalt-gemma4-pack",
        "wizza-gemma4-26b-a4b",
        "wizza-gemma4-12b-qat",
        "mlx-gemma4-31b-4bit",
    }.issubset(catalog_ids)
    assert callable(server.engine_install_all)
    assert callable(server.engine_backup_status)
    assert callable(server.list_mirrored_engines)
    assert callable(server.download_mirrored_engine_file)
    assert callable(server.swarm_list_models)
    assert callable(server.swarm_download_model_file)
    assert callable(server.swarm_model_download)
    mirror_eids = {s["eid"] for s in server._ENGINE_MIRROR_SOURCES}
    assert {"basalt-ada", "basalt-ampere", "wizza", "qengine", "ocak", "llama-server", "tempest", "radiance", "ollama", "comfyui"}.issubset(mirror_eids)


def test_hydrate_catalog_matches_swarm_sources() -> None:
    swarm_idx = [
        {
            "peer_id": "p1",
            "peer_name": "Workstation-9070XT",
            "name": "Qwen4-35B-A3B-NVFP4.basalt",
            "path": "/models/jesdga__Qwen4-35B-A3B-Basalt/Qwen4-35B-A3B-NVFP4.basalt",
            "size_bytes": 28000000000,
            "size_human": "26.1 GiB",
            "repo_hint": "jesdga/Qwen4-35B-A3B-Basalt",
        }
    ]
    entry = {
        "id": "tempest-qwen4-nvfp4",
        "repo": "jesdga/Qwen4-35B-A3B-Basalt",
        "filename": "Qwen4-35B-A3B-NVFP4.basalt",
    }
    hydrated = server._hydrate_catalog_item(entry, Path("."), None, swarm_idx)
    assert len(hydrated["swarm_sources"]) == 1
    assert hydrated["swarm_sources"][0]["peer_name"] == "Workstation-9070XT"
    valid_os = {"windows", "linux", "macos"}
    for eid, spec in server.ENGINE_SPECS.items():
        os_list = spec.get("os")
        assert isinstance(os_list, list) and len(os_list) > 0, f"{eid} missing os tag"
        assert set(os_list).issubset(valid_os), f"{eid} has invalid os tag: {os_list}"


if __name__ == "__main__":
    test_detect_amd_rdna4_and_rdna3()
    test_amd_engine_compat()
    test_amd_model_fit_16gb_vram_32gb_ram()
    test_server_registers_ocak_and_llama_server()
    test_hydrate_catalog_matches_swarm_sources()
    print("OK: test_amd_hardware")
