"""The real Claude Code, from a session's start in the app to its command in its own folder, against a fake API: the
hooks, the folders and the log, as the pod has them. No network and no real sign-in (tests/server/real_cli.py)."""

import os
import re
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.server.conftest import CONFIG_DIR, HOME, REPO_ROOT
from tests.server.real_cli import MIN_FREE_SPACE, NAME, TOKEN, RealCli, docker, make_certificates

# network: the CLI itself is downloaded.
pytestmark = [pytest.mark.docker, pytest.mark.network]

# Fails until ~/installed exists; then takes a while, and leaves a file git ignores in the session's folder.
SETUP = """[ -e ~/installed ] || { echo "example: not installed"; exit 3; }
sleep 3
echo ran >>node_modules"""


@pytest.fixture(scope="module")
def api_image() -> str:
    """The API image, for its Python: KLAUDE_API_IMAGE, else built from this checkout."""
    image = os.environ.get("KLAUDE_API_IMAGE")
    if image:
        return image
    image = "klaude-api:test"
    subprocess.run(["docker", "build", "--target", "api", "-t", image, "."], cwd=REPO_ROOT, check=True)
    return image


@pytest.fixture(scope="module")
def certificates(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("certificates")
    make_certificates(directory)
    return directory


@pytest.fixture(scope="module")
def cli(server_image: str, api_image: str, chart_default_claude: Path, certificates: Path) -> Iterator[RealCli]:
    """One pod for the module, with a repository for each test."""
    repositories = {"app": "", "crew": "", "fresh": "", "installer": SETUP, "away": "", "hookless": SETUP}
    cli = RealCli(server_image, api_image, chart_default_claude, certificates, repositories)
    try:
        cli.served()
        yield cli
    finally:
        cli.remove()


def test_each_session_gets_its_own_folder_from_the_newest_code(cli: RealCli) -> None:
    cli.sh(
        "cd ~/elsewhere/app && echo pushed >later && git add . && git commit -qm later && git push -q origin HEAD:main"
    )
    sessions = [cli.start_session("app") for _ in range(2)]

    for session in sessions:
        answer = cli.ask(session, "pwd; git branch --show-current; cat later; echo mine >>README")
        assert f"{cli.folder('app', session)}\\nklaude/session_{session}\\npushed\\n" in answer

    for session in sessions:
        assert cli.sh(f"cat {cli.folder('app', session)}/README") == "one\nmine\n"


def test_the_tools_answer_in_a_sessions_commands(cli: RealCli) -> None:
    """In Claude Code's own shell, which is neither interactive nor a login shell; nvm is a function there."""
    session = cli.start_session("app")
    commands = ("nvm --version", "node -v", "uv --version", "bd version", "gh --version", "docker --version")
    answer = cli.ask(
        session, "; ".join(f"{command} && echo it-{number}-ran" for number, command in enumerate(commands))
    )
    for number, command in enumerate(commands):
        assert f"\\nit-{number}-ran" in answer, command
    # nvm starts this one through files in the home, which the entrypoint links to the image's.
    assert "version v" in cli.ask(session, "nvm exec --silent system node -p '`version ${process.version}`'")


def test_a_subagent_works_inside_its_session(cli: RealCli) -> None:
    session = cli.start_session("crew")
    mark = uuid.uuid4().hex
    # One by one: Claude Code refuses a subagent a git command it cannot see through.
    commands = (f"echo {mark} >theirs", "git add theirs", "git commit -qm theirs", "echo committed in $(pwd)")
    task = " ".join(f"RUN[{command}]RUN" for command in commands)
    cli.call("say", session=session, text=f"AGENT{{{task}}}AGENT")
    reported = re.compile(r"committed in (/[\w/.-]+)")
    (folder,) = cli.until(lambda: {folder for text in cli.model() for folder in reported.findall(text)})
    assert folder.startswith(f"{HOME}/workspace/crew/session_{session}/agent-")

    cli.start_session("crew")

    branch = f"klaude/session_{session}-{folder.rpartition('/')[2]}"
    assert mark in cli.ask(session, f"git show {branch}:theirs; ls {folder}")


def test_no_session_is_open_until_someone_starts_one(cli: RealCli) -> None:
    """The server has been up since the module began: one it had opened by itself would be there by now."""
    assert cli.sh("ls -A ~/workspace/fresh") == ""

    session = cli.start_session("fresh")

    assert cli.sessions("fresh") == {session}
    assert cli.sh("ls -A ~/workspace/fresh") == f"session_{session}\n"


def test_without_repositories_no_session_is_open_until_someone_starts_one(
    server_image: str, api_image: str, chart_default_claude: Path, certificates: Path
) -> None:
    """The one server in ~/workspace, as with the repositories' servers."""
    cli = RealCli(server_image, api_image, chart_default_claude, certificates, {})
    try:
        workspace = f"{HOME}/workspace"
        (environment,) = cli.until(lambda: [e for e, d in cli.call("environments").items() if d == workspace])

        session = str(cli.call("start", directory=workspace))
        # Served: it runs a command, in ~/workspace itself (no folder of its own without a repository).
        assert f"{workspace}\\n" in cli.ask(session, "pwd")

        assert {s for s, v in cli.call("sessions").items() if v["environment"] == environment} == {session}
    finally:
        cli.remove()


def test_setup_comes_before_the_first_message_and_a_failure_blocks_it(cli: RealCli) -> None:
    session = cli.start_session("installer")
    cli.call("say", session=session, text="RUN[echo blocked-message]RUN")
    reason = "the setup script for installer failed (exit 3): example: not installed. Send any message to run it again."
    cli.until(lambda: any(reason in event for event in cli.call("events")))
    assert not any("blocked-message" in text for text in cli.model())
    assert f"installer: setup failed (exit 3) in session {session}" in cli.log()

    cli.sh("touch ~/installed")

    for _ in range(2):
        assert '"content": "ran\\n' in cli.ask(session, "cat node_modules")


def test_a_repository_cannot_turn_the_hooks_off(cli: RealCli) -> None:
    """Without them its sessions would run no setup, and never count as over."""
    cli.sh("touch ~/installed")
    cli.sh(
        "cd ~/elsewhere/hookless && mkdir .claude && echo '{\"disableAllHooks\": true}' >.claude/settings.json"
        " && git add . && git commit -qm settings && git push -q origin HEAD:main"
    )
    session = cli.start_session("hookless")

    assert '"content": "ran\\n' in cli.ask(session, "cat node_modules")

    pid = cli.sh(f"cut -d ' ' -f 1 /run/klaude/claims/session_{session}").strip()
    assert cli.sh(f"readlink /proc/{pid}/cwd") == f"{cli.folder('hookless', session)}\n"


def test_a_session_without_its_code_says_why_and_the_next_one_works(cli: RealCli) -> None:
    cli.sh("mv ~/origins/away.git ~/origins/gone")
    assert cli.refusal("away").startswith("klaude: could not fetch away, and does not start from old code: fatal: ")
    # As after a first clone that failed.
    cli.sh("mv ~/workspace/.repositories/away.git ~/old-clone")
    assert cli.refusal("away").startswith("klaude: could not clone away: fatal: ")

    cli.sh("mv ~/origins/gone ~/origins/away.git")

    session = cli.start_session("away")
    assert f"{cli.folder('away', session)}\\n" in cli.ask(session, "pwd")


def test_the_log_holds_events_and_nothing_anyone_wrote(cli: RealCli) -> None:
    said = f"private-{uuid.uuid4().hex}"
    session = cli.start_session("app")
    cli.ask(session, f"echo {said}")

    lines = cli.log().splitlines()

    for line in ("app: Connecting", "app: Connected", f"app: session {session} started"):
        assert lines.count(line) == 1, line
    for private in (said, "A secret title", f"{NAME} app", TOKEN, "Capacity", "\x1b", "RUN["):
        assert private not in cli.log()
    assert all(
        line.partition(": ")[0] in {"klaude-entrypoint", "app", "crew", "fresh", "installer", "away", "hookless"}
        for line in lines
    )


def test_a_restart_ends_the_sessions_and_keeps_their_work(
    server_image: str, api_image: str, chart_default_claude: Path, certificates: Path
) -> None:
    cli = RealCli(server_image, api_image, chart_default_claude, certificates, {"app": ""})
    try:
        cli.served()
        working = cli.start_session("app")
        folder = cli.folder("app", working)
        cli.ask(working, "git switch -qc feature && git commit -q --allow-empty -m mine && echo draft >notes")

        # A session can write here. With the hooks off no server could start: they make the folders.
        cli.sh(f"cd {CONFIG_DIR} && jq '.disableAllHooks = true' settings.json >/tmp/s && cp /tmp/s settings.json")

        docker("restart", "-t", "20", cli.server)

        assert "server ended" not in cli.log()
        # Claude Code archived the session as its server stopped, so the new server does not take it back.
        assert any(re.match(rf"\S*_{working}/archive ", event) for event in cli.call("events"))
        cli.until(lambda: cli.log().count("app: Ready") == 2)
        assert f"app: session {working} returned" not in cli.log()
        # Its work stays, also once a new session has started and reclaimed what was not kept.
        new = cli.start_session("app")
        assert cli.sh(f"cd {folder} && git branch --show-current && git log -1 --format=%s && cat notes") == (
            "feature\nmine\ndraft\n"
        )
        assert cli.sh("klaude-checkout kept app") == (
            f"folder ~/workspace/app/session_{working}: uncommitted changes, branch feature\n"
        )
        assert "README" in cli.ask(new, "ls")
    finally:
        cli.remove()


def test_a_full_workspace_refuses_new_sessions_and_a_running_one_frees_it(
    server_image: str, api_image: str, chart_default_claude: Path, certificates: Path
) -> None:
    """The home, the transcripts and /tmp are one volume, and full to the last byte."""
    cli = RealCli(server_image, api_image, chart_default_claude, certificates, {"app": ""}, workspace_size="200m")
    try:
        cli.served()
        running = cli.start_session("app")
        login = cli.sh("md5sum ~/.claude/.credentials.json")
        cli.sh("mkdir ~/large && ! cat /dev/zero >~/large/zeros 2>/dev/null")
        cli.sh("! echo x >/tmp/more")

        refusal = cli.refusal("app")

        assert refusal.startswith(f"klaude: 0 free on the workspace volume, below the {MIN_FREE_SPACE} a new session")
        assert " Largest: ~/large (" in refusal
        assert "Free space from a running session or the server's container" in refusal
        assert "klaude-checkout kept app" in refusal

        cli.ask(running, "rm ~/large/zeros")

        assert cli.sh("ls ~/large") == ""
        assert cli.sh("md5sum ~/.claude/.credentials.json") == login
        cli.ask(cli.start_session("app"), "cat README")
    finally:
        cli.remove()
