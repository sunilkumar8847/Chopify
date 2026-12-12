"""Tests can never touch the real Chopify folder, a real account or the network.

The guard is proven on a decoy folder. The real path is only compared as text:
if the guard were broken, these tests must not be what damages it.
"""
import os
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import conftest
import youtube_auth

REPO = Path(__file__).resolve().parents[1]


def test_every_config_path_is_temporary():
    real = conftest.REAL_CONFIG
    assert conftest.is_protected(real) and conftest.is_protected(real / "uploads.json")
    assert Path(os.environ["APPDATA"]) != real.parent
    assert not conftest.is_protected(youtube_auth.config_dir())


def test_a_protected_folder_cannot_be_read_or_changed(tmp_path, monkeypatch):
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    (decoy / "uploads.json").write_text("genuine")
    (tmp_path / "other").write_text("x")
    monkeypatch.setattr(conftest, "PROTECTED", [*conftest.PROTECTED, conftest._normal(decoy)])
    for use in (lambda: (decoy / "uploads.json").write_text("x"),
                lambda: (decoy / "uploads.json").read_text(),
                lambda: (decoy / "uploads.json").unlink(),
                lambda: (decoy / "sub").mkdir(),
                lambda: os.replace(tmp_path / "other", decoy / "uploads.json"),
                lambda: sqlite3.connect(decoy / "ai_usage.db"),
                lambda: youtube_auth._write_secret(decoy / "youtube_client.bin", {})):
        with pytest.raises(AssertionError, match="real Chopify folder"):
            use()
    monkeypatch.undo()
    assert [p.name for p in decoy.iterdir()] == ["uploads.json"]
    assert (decoy / "uploads.json").read_text() == "genuine"


def test_the_network_is_blocked():
    with pytest.raises(AssertionError, match="reach the network"):
        socket.create_connection(("203.0.113.1", 443), timeout=1)     # documentation address


def test_without_chopify_config_the_code_refuses_instead_of_using_appdata(monkeypatch):
    monkeypatch.delenv("CHOPIFY_CONFIG")
    with pytest.raises(RuntimeError, match="CHOPIFY_CONFIG"):
        youtube_auth.config_dir()


def test_a_script_outside_the_tests_folder_cannot_reach_appdata(tmp_path):
    # How the real folder was once changed: a test run elsewhere that imports
    # the project's tests but never loads tests/conftest.py.
    script = tmp_path / "elsewhere" / "test_script.py"
    script.parent.mkdir()
    script.write_text(f"import sys\nsys.path[:0] = [{str(REPO)!r}, {str(REPO / 'tests')!r}]\n"
                      "from test_youtube import *\n")
    appdata = tmp_path / "appdata"
    (appdata / "Chopify").mkdir(parents=True)
    env = {k: v for k, v in os.environ.items()
           if k not in ("CHOPIFY_CONFIG", "PYTEST_VERSION", "PYTEST_CURRENT_TEST")}
    out = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c",
                          os.devnull, "--rootdir", str(script.parent), str(script), "-k",
                          "contains_secrets or redrafted"],
                         env={**env, "APPDATA": str(appdata)}, capture_output=True, text=True)
    assert "2 errors" in out.stdout and "CHOPIFY_CONFIG" in out.stdout, out.stdout[-800:]
    assert list((appdata / "Chopify").iterdir()) == []
