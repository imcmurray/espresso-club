"""Settings, admin credentials loading and startup refusal (spec AC 1-10)."""

from __future__ import annotations

import json
import logging
import os
import traceback

import pytest

from .flow_helpers import run_app

MARKER = "zq7-secret-marker"
ROOT = os.geteuid() == 0

NOT_JSON = {
    "bad-json": f'{{"username": "{MARKER}", '.encode(),
    "not-utf8": b"\xff\xfe" + MARKER.encode() + b"\x80",
    "deeply-nested": b"[" * 200_000,
}
NOT_OBJECT = {
    "list": json.dumps([MARKER]).encode(),
    "string": json.dumps(MARKER).encode(),
    "number": b"12345",
    "null": b"null",
}


def _obj(**fields):
    return json.dumps({"extra": MARKER, **fields}).encode()


BAD_FIELDS = {
    "no-user": _obj(password=MARKER),
    "empty-user": _obj(username="", password=MARKER),
    "int-user": _obj(username=5, password=MARKER),
    "list-user": _obj(username=[MARKER], password=MARKER),
    "null-user": _obj(username=None, password=MARKER),
    "no-pass": _obj(username=MARKER),
    "empty-pass": _obj(username=MARKER, password=""),
    "int-pass": _obj(username=MARKER, password=5),
    "dict-pass": _obj(username=MARKER, password={"a": MARKER}),
    "null-pass": _obj(username=MARKER, password=None),
}
UNUSABLE = {**NOT_JSON, **NOT_OBJECT, **BAD_FIELDS}


def _load(path):
    from main import load_admin_credentials
    return load_admin_credentials(str(path))


def _start(monkeypatch, tmp_path, ln, scenario, **env):
    run_app(monkeypatch, tmp_path, ln, scenario, env=env)


def _assert_refused(path):
    with pytest.raises(RuntimeError) as info:
        _load(path)
    assert str(path) in str(info.value)
    return info.value


# --- settings (AC 1-3) -----------------------------------------------------

def test_settings_defaults(monkeypatch):
    monkeypatch.delenv("LNBITS_CREDENTIALS_FILE", raising=False)
    monkeypatch.delenv("PHOENIXD_CONF_FILE", raising=False)
    from config import Settings
    settings = Settings(_env_file=None)
    assert settings.lnbits_credentials_file == "/lnbits-data/admin.json"
    assert settings.phoenixd_conf_file == "/phoenixd-data/phoenix.conf"


def test_settings_env_override(monkeypatch):
    monkeypatch.setenv("LNBITS_CREDENTIALS_FILE", "/x/creds.json")
    monkeypatch.setenv("PHOENIXD_CONF_FILE", "/y/p.conf")
    from config import Settings
    settings = Settings(_env_file=None)
    assert settings.lnbits_credentials_file == "/x/creds.json"
    assert settings.phoenixd_conf_file == "/y/p.conf"


def test_discover_password(tmp_path):
    from phoenixd_client import discover_password
    conf = tmp_path / "p.conf"
    conf.write_text("chain=mainnet\nhttp-password=pw-abc123\n")
    assert discover_password(str(conf)) == "pw-abc123"
    assert discover_password(str(tmp_path / "absent.conf")) is None


def test_app_reads_configured_phoenix_conf(monkeypatch, tmp_path, fake_ln):
    conf = tmp_path / "p.conf"
    conf.write_text("http-password=pw-from-setting\n")
    seen = []

    async def scenario(env):
        seen.append(env.state.phoenixd.password)

    _start(monkeypatch, tmp_path, fake_ln, scenario,
           PHOENIXD_CONF_FILE=str(conf),
           LNBITS_CREDENTIALS_FILE=str(tmp_path / "none.json"))
    assert seen == ["pw-from-setting"]


def test_missing_phoenix_conf_log_names_path(
        monkeypatch, tmp_path, fake_ln, caplog):
    conf = tmp_path / "absent-phoenix.conf"

    async def scenario(env):
        pass

    with caplog.at_level(logging.DEBUG):
        _start(monkeypatch, tmp_path, fake_ln, scenario,
               PHOENIXD_CONF_FILE=str(conf),
               LNBITS_CREDENTIALS_FILE=str(tmp_path / "none.json"))
    assert str(conf) in caplog.text


# --- missing file (AC 4) ---------------------------------------------------

def test_missing_file_returns_none(tmp_path):
    assert _load(tmp_path / "absent.json") is None


def test_path_below_a_regular_file_returns_none(tmp_path):
    (tmp_path / "plain").write_text("x")
    assert _load(tmp_path / "plain" / "admin.json") is None


def test_missing_file_app_starts_with_open_admin(
        monkeypatch, tmp_path, fake_ln, caplog):
    path = tmp_path / "absent-admin.json"
    statuses = []

    async def scenario(env):
        statuses.append((await env.client.get("/admin")).status_code)

    with caplog.at_level(logging.WARNING):
        _start(monkeypatch, tmp_path, fake_ln, scenario,
               LNBITS_CREDENTIALS_FILE=str(path))
    assert statuses == [200]
    assert any(r.levelno >= logging.WARNING and str(path) in r.getMessage()
               for r in caplog.records)


# --- unusable file (AC 5-8, 10) --------------------------------------------

def test_directory_at_path_raises(tmp_path):
    path = tmp_path / "admin.json"
    path.mkdir()
    _assert_refused(path)


@pytest.mark.skipif(ROOT, reason="root can read a mode-000 file")
def test_mode_000_file_raises(tmp_path):
    path = tmp_path / "admin.json"
    path.write_text(json.dumps({"username": "u", "password": "p"}))
    path.chmod(0)
    _assert_refused(path)


@pytest.mark.skipif(ROOT, reason="root can search a mode-000 directory")
def test_inaccessible_parent_directory_raises(tmp_path):
    parent = tmp_path / "locked"
    parent.mkdir()
    path = parent / "admin.json"
    path.write_text(json.dumps({"username": "u", "password": "p"}))
    parent.chmod(0)
    try:
        _assert_refused(path)
    finally:
        parent.chmod(0o700)


@pytest.mark.parametrize("content", list(UNUSABLE.values()),
                         ids=list(UNUSABLE))
def test_unusable_content_raises_without_leaking(tmp_path, content):
    path = tmp_path / "admin.json"
    path.write_bytes(content)
    error = _assert_refused(path)
    formatted = "".join(traceback.format_exception(
        type(error), error, error.__traceback__))
    assert MARKER not in str(error)
    assert MARKER not in formatted
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__


@pytest.mark.parametrize("kind", ["directory", "bad-json", "empty-pass"])
def test_unusable_file_stops_startup_before_database(
        monkeypatch, tmp_path, fake_ln, kind):
    path = tmp_path / "admin.json"
    if kind == "directory":
        path.mkdir()
    else:
        path.write_bytes(UNUSABLE[kind])
    started = []

    async def scenario(env):
        started.append(True)

    with pytest.raises(RuntimeError) as info:
        _start(monkeypatch, tmp_path, fake_ln, scenario,
               LNBITS_CREDENTIALS_FILE=str(path))
    assert str(path) in str(info.value)
    assert not started
    assert not (tmp_path / "espresso.sqlite3").exists()


# --- valid file (AC 9) -----------------------------------------------------

def test_valid_file_returns_pair(tmp_path):
    path = tmp_path / "admin.json"
    path.write_text(json.dumps(
        {"username": "boss", "password": "s3cret", "other": 1}))
    assert _load(path) == ("boss", "s3cret")


def test_valid_file_protects_admin(monkeypatch, tmp_path, fake_ln, caplog):
    path = tmp_path / "admin.json"
    path.write_text(json.dumps({"username": "boss", "password": MARKER}))
    statuses = []

    async def scenario(env):
        statuses.append((await env.client.get("/admin")).status_code)
        statuses.append((await env.client.get(
            "/admin", auth=("boss", "wrong"))).status_code)
        statuses.append((await env.client.get(
            "/admin", auth=("boss", MARKER))).status_code)

    with caplog.at_level(logging.DEBUG):
        _start(monkeypatch, tmp_path, fake_ln, scenario,
               LNBITS_CREDENTIALS_FILE=str(path))
    assert statuses == [401, 401, 200]
    # httpx/asyncio do not log request headers, so any hit is from the app.
    assert MARKER not in caplog.text
