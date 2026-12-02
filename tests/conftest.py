"""Shared test setup."""
import pytest


@pytest.fixture(autouse=True)
def _no_real_llm(monkeypatch):
    # Tests must never call a real Ollama server, even if one is running on
    # the developer's machine. Tests that exercise judging inject a fake
    # provider instead.
    monkeypatch.setenv("CHOPIFY_LLM_DISABLED", "1")


@pytest.fixture(autouse=True)
def _no_model_downloads(monkeypatch):
    # Tests never download detection models. The visual check of selected
    # stories (local CPU detectors) is off unless a test turns it on.
    monkeypatch.setenv("CHOPIFY_NO_MODEL_DOWNLOAD", "1")
    monkeypatch.setenv("CHOPIFY_VISUAL_CHECK", "0")


@pytest.fixture(autouse=True)
def _software_encoder(monkeypatch):
    # Deterministic encoder in tests (no GPU needed, no probe encode).
    monkeypatch.setenv("CHOPIFY_ENCODER", "x264")


@pytest.fixture(autouse=True)
def _isolated_youtube_config(monkeypatch, tmp_path_factory):
    # Tests never read or write the real YouTube sign-in or upload queue.
    monkeypatch.setenv("CHOPIFY_CONFIG", str(tmp_path_factory.mktemp("config")))


@pytest.fixture(autouse=True)
def _isolated_logs(monkeypatch, tmp_path_factory):
    # Tests never write to the real logs/ folder.
    monkeypatch.setenv("CHOPIFY_LOG_DIR", str(tmp_path_factory.mktemp("logs")))
    for name in ("CHOPIFY_PROJECT_ID", "CHOPIFY_JOB_ID", "CHOPIFY_REQUEST_ID"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _legacy_youtube_paths(monkeypatch, request):
    # YouTube downloads are always on. Older tests also exercise monitoring of
    # other channels (yt-dlp listing), which is opt-in: they run with it on;
    # tests marked ``compliance_default`` see the real default (off).
    monkeypatch.delenv("CHOPIFY_YOUTUBE_DOWNLOADS", raising=False)
    if request.node.get_closest_marker("compliance_default"):
        monkeypatch.delenv("CHOPIFY_YOUTUBE_MONITORING", raising=False)
    else:
        monkeypatch.setenv("CHOPIFY_YOUTUBE_MONITORING", "1")


@pytest.fixture(autouse=True)
def _scheduler_flag(monkeypatch, request):
    # The persistent scheduler (Phase 2) is on by default. Tests written for
    # the legacy in-memory job lanes (still available with the flag off) run
    # with it off; tests marked ``scheduler`` exercise the new default.
    monkeypatch.setenv("CHOPIFY_FEATURE_SCHEDULER",
                       "1" if request.node.get_closest_marker("scheduler") else "0")


_REAL_LOGS = {}
_SESSION_ENV = {}


def _real_log_dir():
    from pathlib import Path
    return Path(__file__).resolve().parent.parent / "logs"


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "scheduler: run with the Phase 2 persistent scheduler (the default)")
    config.addinivalue_line(
        "markers", "compliance_default: run with external channel monitoring at its real default (off)")
    # Session-wide isolation underneath the per-test fixtures above: a
    # background thread that outlives its test (after monkeypatch restored the
    # environment) still logs and keeps its config in temporary folders, never
    # in the real logs/ folder or %APPDATA%\Chopify.
    import os
    import tempfile
    session = tempfile.mkdtemp(prefix="chopify-tests-")
    for name, sub in (("CHOPIFY_LOG_DIR", "logs"), ("CHOPIFY_CONFIG", "config")):
        _SESSION_ENV[name] = os.environ.get(name)
        os.makedirs(os.path.join(session, sub), exist_ok=True)
        os.environ[name] = os.path.join(session, sub)
    # Remember the size of the real log files to check the end of the run.
    real = _real_log_dir()
    if real.is_dir():
        for path in real.glob("*.jsonl"):
            _REAL_LOGS[path.name] = path.stat().st_size


def pytest_sessionfinish(session, exitstatus):
    """Fail the run if this test process wrote a line to the real logs.
    Only lines with this process id count: a Studio you are running at the
    same time keeps writing its own lines there."""
    import os
    for name, value in _SESSION_ENV.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    real = _real_log_dir()
    if not real.is_dir():
        return
    marker = f'"pid": {os.getpid()},'
    leaked = []
    for path in real.glob("*.jsonl"):
        with path.open("rb") as handle:
            handle.seek(_REAL_LOGS.get(path.name, 0))
            leaked += [line for line in handle.read().decode("utf-8", "replace").splitlines()
                       if marker in line]
    if leaked:
        print(f"\nTests wrote {len(leaked)} line(s) to the real logs folder {real}:")
        for line in leaked[:5]:
            print("  " + line[:200])
        session.exitstatus = 1


ENV_NAMES = ("GROQ_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "NVIDIA_API_KEY",
             "CHOPIFY_YOUTUBE_API_KEY", "CHOPIFY_AI_FREE_ONLY", "CHOPIFY_AI_ALLOW_PAID",
             "CHOPIFY_AI_DAILY_BUDGET_USD", "CHOPIFY_AI_MONTHLY_BUDGET_USD",
             "CHOPIFY_AI_LOCAL_FALLBACK", "CHOPIFY_GROQ_PLAN")


@pytest.fixture(autouse=True)
def _isolated_env_file(monkeypatch, tmp_path_factory):
    # Tests never read the real .env (your API keys) or provider variables
    # set in Windows; a test that needs a .env writes its own.
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHOPIFY_ENV_FILE", str(tmp_path_factory.mktemp("env") / ".env"))
    import envconfig
    envconfig.load(force=True)


@pytest.fixture(autouse=True)
def _no_real_publishing(monkeypatch):
    # Publishing adapters reach the network only through
    # publishing.transport.request. Tests inject a fake transport; anything
    # that falls through to the real one fails instead of contacting
    # Instagram, TikTok, X or a storage service (no posts, no API credits).
    from publishing import transport

    def blocked(method, url, headers=None, body=None, timeout=None):
        raise AssertionError(f"Test tried to reach the network: {method} {url.split('?')[0]}")
    monkeypatch.setattr(transport, "default", blocked)
