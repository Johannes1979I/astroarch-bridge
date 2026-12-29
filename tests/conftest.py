"""pytest fixtures - registra plugin asyncio."""
import os
import pytest

# Forza una directory temp per i token-file durante test
os.environ.setdefault("ASTROARCH_TOKEN", "test-token")
os.environ.setdefault("ASTROARCH_LOG_LEVEL", "WARNING")
# Mai il live stack o le sessioni salvate della macchina di chi lancia i test
import tempfile  # noqa: E402
_TMP = tempfile.mkdtemp(prefix="astroarch-test-")
os.environ.setdefault("ASTROARCH_LIVESTACK_DIR", os.path.join(_TMP, "livestack"))
os.environ.setdefault("ASTROARCH_OBSERVATION_RUNS_FILE", os.path.join(_TMP, "observation_runs.json"))
os.environ.setdefault("ASTROARCH_WEB_SEED_FILE", os.path.join(_TMP, "web_seed.json"))


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"
