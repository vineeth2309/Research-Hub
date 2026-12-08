import pytest


@pytest.fixture(autouse=True)
def _keep_agent_setup_in_tmp(tmp_path, monkeypatch):
    """`hub agent create` writes runner files and starts a service: keep every test inside its own folder."""
    monkeypatch.setenv("HUB_RUNNER_HOME", str(tmp_path / "runner-home"))
    monkeypatch.setenv("HUB_AGENTS_HOME", str(tmp_path / "agents-home"))
    monkeypatch.setenv("HUB_RUNNER_NO_SERVICE", "1")
