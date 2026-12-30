"""Tests para hermes_plugins.py (autoconfiguración y despliegue de Hindsight).

Run: python tests/test_hermes_plugins.py
"""

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import hermes_plugins


def test_upsert_hermes_memory_section_preserves_other_sections() -> None:
    sample = (
        "# Hermes config\n"
        "model:\n"
        "  provider: local\n"
        "  base_url: http://127.0.0.1:8765/v1\n"
        "providers:\n"
        "  local:\n"
        "    transport: chat_completions\n"
    )
    updated = hermes_plugins.upsert_hermes_memory_section(
        sample,
        provider="hindsight",
        memory_enabled=True,
        user_profile_enabled=False,
    )
    assert "base_url: http://127.0.0.1:8765/v1" in updated
    assert "transport: chat_completions" in updated
    parsed = hermes_plugins.parse_hermes_memory_section(updated)
    assert parsed["provider"] == "hindsight"
    assert parsed["memory_enabled"] is True
    assert parsed["user_profile_enabled"] is False

    # Updating again preserves custom keys inside memory:
    with_extra = updated + "  custom_flag: keep_me\n"
    reupdated = hermes_plugins.upsert_hermes_memory_section(
        with_extra,
        provider=None,
        memory_enabled=True,
        user_profile_enabled=True,
    )
    parsed2 = hermes_plugins.parse_hermes_memory_section(reupdated)
    assert "provider" not in parsed2
    assert parsed2["custom_flag"] == "keep_me"
    assert parsed2["user_profile_enabled"] is True


def test_upsert_env_file_preserves_existing_keys() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        env_path = Path(tmp) / ".env"
        env_path.write_text("# comment\nTELEGRAM_BOT_TOKEN=abc123\nHINDSIGHT_API_KEY=old\n", encoding="utf-8")
        hermes_plugins.upsert_env_file(env_path, {"HINDSIGHT_API_KEY": "new_secret", "EXTRA": "val"})
        content = env_path.read_text(encoding="utf-8")
        assert "TELEGRAM_BOT_TOKEN=abc123" in content
        assert "HINDSIGHT_API_KEY=new_secret" in content
        assert "HINDSIGHT_API_KEY=old" not in content
        assert "EXTRA=val" in content
        keys = hermes_plugins.read_env_keys(env_path)
        assert {"TELEGRAM_BOT_TOKEN", "HINDSIGHT_API_KEY", "EXTRA"} == keys


def test_deploy_and_disable_hindsight_local_embedded() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / ".hermes"
        (home / "plugins" / "hindsight").mkdir(parents=True)
        res = hermes_plugins.deploy_hindsight(
            hermes_home=home,
            hermes_exe=None,
            mode="local_embedded",
            bank_id="my bank!",
            install_plugin=True,
            llm_model="test-model",
        )
        assert res["ok"] is True
        cfg = json.loads((home / "hindsight" / "config.json").read_text(encoding="utf-8"))
        assert cfg["mode"] == "local_embedded"
        assert cfg["bank_id"] == "my-bank-"
        assert cfg["llm_provider"] == "openai_compatible"
        assert cfg["llm_base_url"] == "http://127.0.0.1:8765/v1"
        assert cfg["llm_model"] == "test-model"
        assert res["status"]["llm_model"] == "test-model"
        yaml_text = (home / "config.yaml").read_text(encoding="utf-8")
        assert "provider: hindsight" in yaml_text
        assert res["status"]["active"] is True
        assert res["status"]["configured"] is True

        dis = hermes_plugins.disable_hindsight(hermes_home=home)
        assert dis["ok"] is True
        assert dis["status"]["active"] is False


def test_deploy_hindsight_cloud_writes_env_and_url() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / ".hermes"
        (home / "plugins" / "hindsight").mkdir(parents=True)
        res = hermes_plugins.deploy_hindsight(
            hermes_home=home,
            mode="cloud",
            bank_id="work",
            api_key="hs_secret_123",
        )
        assert res["ok"] is True
        cfg = json.loads((home / "hindsight" / "config.json").read_text(encoding="utf-8"))
        assert cfg["mode"] == "cloud"
        assert cfg["api_url"] == hermes_plugins.HINDSIGHT_CLOUD_URL
        assert res["status"]["has_api_key"] is True


def test_deploy_hindsight_docker_invokes_docker_run() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / ".hermes"
        (home / "plugins" / "hindsight").mkdir(parents=True)

        class FakeProc:
            returncode = 0
            stdout = ""
            stderr = ""

        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return FakeProc()

        with patch("hermes_plugins.shutil.which", return_value="docker"), patch("hermes_plugins.subprocess.run", side_effect=fake_run):
            res = hermes_plugins.deploy_hindsight(
                hermes_home=home,
                mode="local_external",
                api_url="http://127.0.0.1:8888",
                deploy_container=True,
                llm_model="qwen4",
                hub_port=8765,
            )
        assert res["ok"] is True
        run_cmds = [c for c in calls if len(c) > 1 and c[1] == "run"]
        assert len(run_cmds) == 1
        cmd_str = " ".join(run_cmds[0])
        assert "8888:8888" in cmd_str
        assert "http://host.docker.internal:8765/v1" in cmd_str
        assert "HINDSIGHT_API_LLM_MODEL=qwen4" in cmd_str


def test_deploy_hindsight_restarts_gateway() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / ".hermes"
        (home / "plugins" / "hindsight").mkdir(parents=True)

        class FakeProc:
            returncode = 0
            stdout = ""
            stderr = ""

        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            return FakeProc()

        with patch("hermes_plugins.subprocess.run", side_effect=fake_run):
            res = hermes_plugins.deploy_hindsight(
                hermes_home=home,
                hermes_exe="hermes.exe",
                mode="local_embedded",
                llm_model="m1",
                restart=True,
            )
        assert any(c[1:] == ["gateway", "restart"] for c in calls), calls
        assert any("Gateway" in s for s in res["steps"])

        calls.clear()
        with patch("hermes_plugins.subprocess.run", side_effect=fake_run):
            hermes_plugins.deploy_hindsight(
                hermes_home=home,
                hermes_exe="hermes.exe",
                mode="local_embedded",
                llm_model="m1",
                restart=False,
            )
        assert not any(c[1:] == ["gateway", "restart"] for c in calls)


if __name__ == "__main__":
    test_upsert_hermes_memory_section_preserves_other_sections()
    test_upsert_env_file_preserves_existing_keys()
    test_deploy_and_disable_hindsight_local_embedded()
    test_deploy_hindsight_cloud_writes_env_and_url()
    test_deploy_hindsight_docker_invokes_docker_run()
    test_deploy_hindsight_restarts_gateway()
    print("All hermes_plugins tests passed!")
