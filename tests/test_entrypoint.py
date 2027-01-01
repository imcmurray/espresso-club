"""app/entrypoint.sh with stubbed commands, and Dockerfile checks (AC 11-22)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT_DIR / "app" / "entrypoint.sh"
DOCKERFILE = ROOT_DIR / "app" / "Dockerfile"
OWNER = "10001:10001"

# Logs "CALL", each argument, then "--files--" and what is in the private dir.
CHOWN_STUB = """
{ echo CALL; for a in "$@"; do printf '%s\\n' "$a"; done; echo --files--
  ls -A "$ESPRESSO_PRIVATE_DIR" 2>/dev/null || true; } >> "$LOG_DIR/chown"
exit ${CHOWN_EXIT:-0}
"""

SETPRIV_STUB = """
printf '%s\\n' "$@" > "$LOG_DIR/setpriv"
while [ "$#" -gt 0 ]; do
    a=$1; shift
    [ "$a" = "--" ] && break
done
exec "$@"
"""

PROBE = """
echo $$ > "$LOG_DIR/pid"
umask > "$LOG_DIR/umask"
printf '%s\\n' "${LNBITS_CREDENTIALS_FILE-<unset>}" > "$LOG_DIR/creds_var"
printf '%s\\n' "${PHOENIXD_CONF_FILE-<unset>}" > "$LOG_DIR/phoenix_var"
: > "$LOG_DIR/args"
for a in "$@"; do printf '%s\\0' "$a" >> "$LOG_DIR/args"; done
exit ${PROBE_EXIT:-0}
"""


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


class Sandbox:
    def __init__(self, tmp_path):
        self.log = tmp_path / "log"
        self.bin = tmp_path / "bin"
        self.data = tmp_path / "data"
        self.private = tmp_path / "run" / "espresso"
        self.creds_dir = tmp_path / "lnbits"
        self.phoenix_dir = tmp_path / "phoenixd"
        for d in (self.log, self.bin, self.data, self.private.parent,
                  self.creds_dir, self.phoenix_dir):
            d.mkdir()
        self.creds = self.creds_dir / "admin.json"
        self.phoenix = self.phoenix_dir / "phoenix.conf"
        self.probe = tmp_path / "probe.sh"
        self.probe.write_text(PROBE)
        self.stub("id", 'echo "${FAKE_UID}"; exit ${ID_EXIT:-0}')
        self.stub("stat", 'printf "%s\\n" "$*" >> "$LOG_DIR/stat"; '
                          'echo "${FAKE_OWNER}"; exit ${STAT_EXIT:-0}')
        self.stub("chown", CHOWN_STUB)
        self.stub("setpriv", SETPRIV_STUB)
        real_cp = shutil.which("cp")
        self.stub("cp", 'umask >> "$LOG_DIR/cp_umask"\n'
                        '[ "${CP_EXIT:-0}" = 0 ] || exit "$CP_EXIT"\n'
                        f'exec {real_cp} "$@"')

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)

    def sources(self, creds=True, phoenix=True):
        if creds:
            self.creds.write_text('{"username": "u", "password": "p"}\n')
            self.creds.chmod(0o644)
        if phoenix:
            self.phoenix.write_text("http-password=abc\n")
            self.phoenix.chmod(0o640)

    def run(self, *args, uid=0, owner=0, umask=0o022, **extra):
        shutil.rmtree(self.log)
        self.log.mkdir()
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "LOG_DIR": str(self.log),
            "FAKE_UID": str(uid),
            "FAKE_OWNER": str(owner),
            "ESPRESSO_DATA_DIR": str(self.data),
            "ESPRESSO_PRIVATE_DIR": str(self.private),
            "LNBITS_CREDENTIALS_FILE": str(self.creds),
            "PHOENIXD_CONF_FILE": str(self.phoenix),
            **{k: str(v) for k, v in extra.items()},
        }
        proc = subprocess.Popen(
            ["sh", str(ENTRYPOINT), "sh", str(self.probe), *args],
            env=env, cwd=self.log, umask=umask,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            out, err = proc.communicate(timeout=60)
        finally:
            proc.kill()
        return subprocess.CompletedProcess(proc.pid, proc.returncode, out, err)

    def read(self, name):
        path = self.log / name
        return path.read_text() if path.exists() else None

    def var(self, name):
        return self.read(name).rstrip("\n")

    def ran(self):
        return (self.log / "pid").exists()

    def args(self):
        return (self.log / "args").read_bytes().decode().split("\0")[:-1]

    def chowns(self):
        """[(arguments, names in the private dir at call time)]"""
        calls = []
        for block in (self.read("chown") or "").split("CALL\n")[1:]:
            args, files = block.split("--files--\n")
            calls.append((args.splitlines(), files.splitlines()))
        return calls

    def data_chowns(self):
        return [a for a, _ in self.chowns() if str(self.data) in a]

    def owned(self, path):
        """Was `path` given to the app user, by name or recursively?"""
        for args, files in self.chowns():
            if OWNER not in args:
                continue
            if str(path) in args:
                return True
            recursive = any(a.startswith("-") and "R" in a for a in args)
            if (recursive and str(self.private) in args
                    and path.name in files):
                return True
        return False


@pytest.fixture
def box(tmp_path):
    return Sandbox(tmp_path)


def _snapshot(directory):
    return {p.name: (p.read_bytes(), _mode(p), p.stat().st_mtime_ns)
            for p in directory.iterdir()}


def _ok(result):
    assert result.returncode == 0, result.stderr


# --- root (AC 11-14, 16) ---------------------------------------------------

def test_root_prepares_data_and_private_copies(box):
    box.sources()
    before = _snapshot(box.creds_dir), _snapshot(box.phoenix_dir)
    _ok(box.run())

    data = box.data_chowns()
    assert data, "chown not called on the data directory"
    assert any(OWNER in a and any(x.startswith("-") and "R" in x for x in a)
               for a in data)

    creds, phoenix = box.private / "admin.json", box.private / "phoenix.conf"
    assert creds.read_bytes() == box.creds.read_bytes()
    assert phoenix.read_bytes() == box.phoenix.read_bytes()
    assert _mode(creds) == 0o400
    assert _mode(phoenix) == 0o400
    assert _mode(box.private) == 0o700
    for path in (box.private, creds, phoenix):
        assert box.owned(path), f"{path} not given to {OWNER}"

    assert box.var("creds_var") == str(creds)
    assert box.var("phoenix_var") == str(phoenix)
    # AC 12: sources and their directories untouched
    assert (_snapshot(box.creds_dir), _snapshot(box.phoenix_dir)) == before
    for source_dir in (box.creds_dir, box.phoenix_dir):
        assert not any(str(source_dir) in x
                       for a, _ in box.chowns() for x in a)


def test_copies_are_made_under_umask_077(box):
    box.sources()
    _ok(box.run(umask=0o022))
    masks = box.read("cp_umask").split()
    assert len(masks) >= 2
    assert all(int(m, 8) & 0o077 == 0o077 for m in masks), masks


def test_root_without_sources(box):
    _ok(box.run())
    assert box.ran()
    assert not (box.private / "admin.json").exists()
    assert not (box.private / "phoenix.conf").exists()
    assert box.var("creds_var") == str(box.creds)
    assert box.var("phoenix_var") == str(box.phoenix)


@pytest.mark.parametrize("present", ["creds", "phoenix"])
def test_root_with_one_source(box, present):
    box.sources(creds=present == "creds", phoenix=present == "phoenix")
    _ok(box.run())
    copies = {"creds": box.private / "admin.json",
              "phoenix": box.private / "phoenix.conf"}
    sources = {"creds": box.creds, "phoenix": box.phoenix}
    for name, copy in copies.items():
        assert copy.exists() == (name == present)
        expected = copy if name == present else sources[name]
        assert box.var(f"{name}_var") == str(expected)


def test_root_data_already_owned(box):
    box.sources()
    _ok(box.run(owner=10001))
    assert box.data_chowns() == []
    assert (box.private / "admin.json").exists()
    assert (box.private / "phoenix.conf").exists()
    assert str(box.data) in box.read("stat")


def test_root_uses_setpriv(box):
    _ok(box.run())
    args = box.read("setpriv").splitlines()
    options = args[:args.index("--")]
    for option in ("--reuid=10001", "--regid=10001", "--clear-groups"):
        assert option in options


# --- non-root (AC 15) ------------------------------------------------------

def test_non_root_does_nothing_but_exec(box):
    box.sources()
    _ok(box.run(uid=1000))
    assert box.ran()
    assert box.chowns() == []
    assert box.read("setpriv") is None
    assert not box.private.exists()
    assert box.var("creds_var") == str(box.creds)
    assert box.var("phoenix_var") == str(box.phoenix)


# --- process, arguments, umask (AC 17, 18, 21) -----------------------------

@pytest.mark.parametrize("uid", [0, 1000], ids=["root", "user"])
def test_same_process_and_exit_status(box, uid):
    box.sources()
    result = box.run(uid=uid, PROBE_EXIT=7)
    assert result.returncode == 7, result.stderr
    assert int(box.read("pid")) == result.args


@pytest.mark.parametrize("uid", [0, 1000], ids=["root", "user"])
def test_arguments_unchanged(box, uid):
    args = ["two words", "", "--flag=a b", "*", "$HOME", "--", "last"]
    _ok(box.run(*args, uid=uid))
    assert box.args() == args


@pytest.mark.parametrize("uid", [0, 1000], ids=["root", "user"])
@pytest.mark.parametrize("mask", [0o022, 0o027], ids=["022", "027"])
def test_umask_preserved(box, uid, mask):
    box.sources()
    _ok(box.run(uid=uid, umask=mask))
    assert int(box.read("umask"), 8) == mask


# --- restart (AC 19) -------------------------------------------------------

def test_second_run_refreshes_copies(box):
    box.sources()
    _ok(box.run())
    box.creds.write_text('{"username": "new", "password": "new"}\n')
    box.phoenix.unlink()
    _ok(box.run(owner=10001))
    copy = box.private / "admin.json"
    assert copy.read_bytes() == box.creds.read_bytes()
    assert _mode(copy) == 0o400
    assert not os.path.lexists(box.private / "phoenix.conf")
    assert box.var("phoenix_var") == str(box.phoenix)


@pytest.mark.parametrize("source", [True, False], ids=["source", "no-source"])
def test_symlinks_at_copy_paths_are_replaced(box, tmp_path, source):
    box.sources(creds=source, phoenix=source)
    box.private.mkdir()
    targets = []
    for name in ("admin.json", "phoenix.conf"):
        target = tmp_path / f"target-{name}"
        target.write_text("keep me")
        target.chmod(0o644)
        (box.private / name).symlink_to(target)
        targets.append(target)
    _ok(box.run())
    for target in targets:
        assert target.read_text() == "keep me"
        assert _mode(target) == 0o644
    for name in ("admin.json", "phoenix.conf"):
        copy = box.private / name
        assert not copy.is_symlink()
        assert copy.exists() == source


def test_directory_at_copy_path_is_removed(box):
    box.sources()
    (box.private / "admin.json" / "junk").mkdir(parents=True)
    _ok(box.run())
    assert (box.private / "admin.json").is_file()


# --- failures (AC 20, behaviour 10) ----------------------------------------

@pytest.mark.parametrize("failure, owner", [
    ("ID_EXIT", 0),
    ("STAT_EXIT", 0),
    ("CHOWN_EXIT", 0),      # fails on the data directory
    ("CHOWN_EXIT", 10001),  # fails on the private directory or a copy
    ("CP_EXIT", 10001),
], ids=["id", "stat", "chown-data", "chown-private", "cp"])
def test_failing_root_step_stops_the_script(box, failure, owner):
    box.sources()
    result = box.run(owner=owner, **{failure: 1})
    assert result.returncode != 0
    assert not box.ran()


# --- Dockerfile (AC 22) ----------------------------------------------------

def _instructions():
    text = re.sub(r"\\\n", " ", DOCKERFILE.read_text())
    return [line.strip() for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")]


def test_dockerfile_user_data_and_entrypoint():
    lines = _instructions()
    runs = " ; ".join(x for x in lines if x.startswith("RUN "))
    assert re.search(r"groupadd\b[^;&]*10001[^;&]*\bespresso\b", runs)
    assert re.search(r"useradd\b[^;&]*10001[^;&]*\bespresso\b", runs)
    assert "nologin" in runs
    assert "/data" in runs and re.search(r"10001|espresso", runs)
    assert re.search(r"chmod -R a\+rX /app\b", runs)
    assert 'ENTRYPOINT ["sh", "/app/entrypoint.sh"]' in lines
    assert not any(x.split()[0].upper() == "USER" for x in lines)


def test_dockerfile_cmd_expose_and_healthcheck_unchanged():
    text = DOCKERFILE.read_text()
    assert ('\nCMD ["uvicorn", "main:app", "--host", "0.0.0.0", '
            '"--port", "8080"]\n') in text
    assert "\nEXPOSE 8080\n" in text
    assert (
        "\nHEALTHCHECK --interval=30s --timeout=5s --start-period=15s "
        "--retries=5 \\\n"
        '    CMD python3 -c "import urllib.request,sys; \\\n'
        "        urllib.request.urlopen('http://localhost:8080/healthz')"
        '.read()" || exit 1\n'
    ) in text
    # Exactly one of each at the start of a line.
    assert len(re.findall(r"(?m)^CMD\b", text)) == 1
    assert len(re.findall(r"(?m)^HEALTHCHECK\b", text)) == 1
