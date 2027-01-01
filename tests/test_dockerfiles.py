"""Static checks of the three Dockerfiles: the user each program runs as."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parents[1]
SERVICES = {"nfc_daemon": "daemon.py", "slack_bot": "bot.py"}


def _read(directory):
    return (ROOT_DIR / directory / "Dockerfile").read_text()


def _instructions(text):
    """(KEYWORD, arguments) in order, with continuation lines joined."""
    text = re.sub(r"\\\n", " ", text)
    result = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keyword, _, rest = line.partition(" ")
            result.append((keyword.upper(), rest.strip()))
    return result


def _positions(instructions, keyword):
    return [i for i, (k, _) in enumerate(instructions) if k == keyword]


def check_user(text):
    instructions = _instructions(text)
    users = _positions(instructions, "USER")
    cmds = _positions(instructions, "CMD")
    assert len(users) == 1, "expected exactly one USER instruction"
    assert len(cmds) == 1, "expected exactly one CMD instruction"
    user = users[0]
    name = instructions[user][1].split(":")[0]
    assert name not in ("root", "0"), "USER is root"
    assert name == "espresso", f"USER names {name!r}"
    for keyword in ("COPY", "RUN"):
        assert all(i < user for i in _positions(instructions, keyword)), (
            f"{keyword} after USER")
    assert user < cmds[0], "USER after CMD"


@pytest.mark.parametrize("directory", SERVICES)
def test_user_and_group_created(directory):
    instructions = _instructions(_read(directory))
    runs = [a for k, a in instructions if k == "RUN"]
    commands = [c.split() for run in runs for c in re.split(r"&&|;|\|\|", run)]

    [group] = [c for c in commands if c and c[0] == "groupadd"]
    assert group == ["groupadd", "--gid", "10001", "espresso"]

    [user] = [c for c in commands if c and c[0] == "useradd"]
    assert user[-1] == "espresso"
    options = " ".join(user)
    assert re.search(r"--uid 10001\b", options)
    assert re.search(r"--gid 10001\b", options)
    assert "--no-create-home" in user
    assert "--create-home" not in user and "-m" not in user
    assert re.search(r"--shell \S*nologin\b", options)


@pytest.mark.parametrize("directory", SERVICES)
def test_user_instruction(directory):
    check_user(_read(directory))


@pytest.mark.parametrize("directory", SERVICES)
def test_no_chown_and_chmod_after_last_copy(directory):
    instructions = _instructions(_read(directory))
    assert not any("chown" in f"{k} {a}".lower() for k, a in instructions)
    last_copy = _positions(instructions, "COPY")[-1]
    assert ("RUN", "chmod -R a+rX /app") in instructions[last_copy + 1:]


@pytest.mark.parametrize("directory, program", SERVICES.items())
def test_cmd_unchanged(directory, program):
    text = _read(directory)
    assert re.findall(r"(?m)^CMD\b.*$", text) == [
        f'CMD ["python3", "-u", "{program}"]']


def test_nfc_hardware_build_argument_kept():
    instructions = _instructions(_read("nfc_daemon"))
    assert ("ARG", "WITH_HARDWARE=0") in instructions
    conditionals = [
        " ".join(a.split()) for k, a in instructions
        if k == "RUN" and a.startswith('if [ "$WITH_HARDWARE" = "1" ]')
    ]
    assert len(conditionals) == 2
    apt, pip = conditionals
    assert "apt-get install -y --no-install-recommends libusb-1.0-0" in apt \
        or re.search(r"apt-get install\b[^;]*\blibusb-1\.0-0\b", apt)
    assert "pip install --no-cache-dir -r /app/requirements.txt" in pip
    assert ("grep -v '^nfcpy' /app/requirements.txt | "
            "pip install --no-cache-dir -r /dev/stdin") in pip


def test_app_image_switches_user_in_its_entrypoint():
    instructions = _instructions(_read("app"))
    assert _positions(instructions, "USER") == []
    assert ("ENTRYPOINT", '["sh", "/app/entrypoint.sh"]') in instructions


GOOD = """\
FROM x
COPY a /app/
RUN chmod -R a+rX /app
USER espresso
CMD ["x"]
"""


def test_user_check_accepts_good_example():
    check_user(GOOD)


@pytest.mark.parametrize("text", [
    GOOD.replace("USER espresso\n", ""),
    GOOD.replace("USER espresso", "USER root"),
    GOOD.replace("USER espresso", "USER 0"),
    GOOD.replace("USER espresso", "USER root:root"),
    GOOD.replace("USER espresso", "USER 0:0"),
    GOOD.replace("USER espresso", "user root"),
    GOOD.replace("USER espresso\n", "").replace(
        "COPY", "USER espresso\nCOPY"),
    GOOD.replace("USER espresso\n", "").replace(
        "RUN", "USER espresso\nRUN"),
    GOOD.replace("USER espresso\n", "") + "USER espresso\n",
    GOOD.replace("USER espresso", "USER espresso\nUSER root"),
], ids=["missing", "root", "zero", "root-group", "zero-group", "lowercase",
        "before-copy", "before-run", "after-cmd", "switched-back"])
def test_user_check_rejects_bad_example(text):
    with pytest.raises(AssertionError):
        check_user(text)
