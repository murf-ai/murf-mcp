from pathlib import Path

import pytest

from murf_mcp import storage
from murf_mcp.murf_api import MurfService
from murf_mcp.retry import RetryPolicy
from murf_fakes import FakeMurf

FAST_RETRIES = RetryPolicy(max_attempts=3, base_delay=0.001, max_delay=0.005, max_retry_after=1)


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch, tmp_path):
    """No test sees or changes the developer's Murf settings or output folder."""
    for name in ("MURF_API_KEY", "MURF_MODEL_VERSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(storage, "SETTINGS_FILE", tmp_path / "config" / "settings.json")
    monkeypatch.setattr(storage, "OUTPUT_ROOT", (tmp_path / "unused-root").resolve())


@pytest.fixture
def output_root(tmp_path, monkeypatch) -> Path:
    """A private output folder in place of ~/Desktop/murf-mcp-outputs."""
    root = (tmp_path / "murf-mcp-outputs").resolve()
    monkeypatch.setattr(storage, "OUTPUT_ROOT", root)
    return root


@pytest.fixture
def fake_murf() -> FakeMurf:
    return FakeMurf()


@pytest.fixture
async def service(fake_murf):
    murf = MurfService("test-key", transport=fake_murf.transport, policy=FAST_RETRIES)
    yield murf
    await murf.aclose()
