"""klaude-checkout, run inside the server image on the pod's volumes: which folders come, go and stay.

Each test has a repository of its own. The hooks' caller is a stand-in `claude` process; tests/server/test_tracer.py
runs them from the real one."""

import json
import subprocess
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest

from tests.server.conftest import HOME, PodVolumes, wait_until

pytestmark = pytest.mark.docker

# Runs one hook as Claude Code would, from a process named claude, and with HOLD stays alive after it.
CLAUDE = """#!/bin/bash
/usr/local/bin/klaude-checkout "$1" >"$2.out" 2>"$2.err"
echo $? >"$2.status"
[ -z "$HOLD" ] || exec -a held sleep 600
"""
# $HOME/origins/<name>.git with one commit on main, and $HOME/elsewhere/<name>, a clone to push more from.
ORIGIN = """
git init -q --bare -b main ~/origins/"$REPO".git
git clone -q ~/origins/"$REPO".git ~/elsewhere/"$REPO" 2>/dev/null
cd ~/elsewhere/"$REPO"
echo one >README && echo ignored/ >.gitignore && git add . && git commit -qm one && git push -q origin HEAD:main
"""


@dataclass
class Result:
    status: int
    out: str
    err: str


class Pod:
    """A container with the pod's volumes and nothing running but what the tests start."""

    def __init__(self, image: str) -> None:
        self.volumes = PodVolumes(image)
        self.name = f"klaude-test-checkout-{uuid.uuid4().hex[:12]}"
        identity = [
            option
            for variable in ("AUTHOR_NAME", "AUTHOR_EMAIL", "COMMITTER_NAME", "COMMITTER_EMAIL")
            for option in ("-e", f"GIT_{variable}=a@example.com")
        ]
        options = ("--name", self.name, *identity, *self.volumes.server_options())
        start = ["docker", "run", "-d", *options, image, "sleep", "infinity"]
        subprocess.run(start, capture_output=True, check=True, timeout=60)
        made = self.exec("mkdir -p /run/klaude/locks /run/klaude/claims ~/stub && cat >~/stub/claude", CLAUDE)
        assert made.returncode == 0, made.stderr
        assert self.exec("chmod 0755 ~/stub/claude", "").returncode == 0

    def exec(self, script: str, stdin: str, **env: str) -> subprocess.CompletedProcess[str]:
        options = [option for name, value in env.items() for option in ("-e", f"{name}={value}")]
        return subprocess.run(
            ["docker", "exec", "-i", *options, self.name, "bash", "-ec", script],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def remove(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, check=False)
        self.volumes.remove()


class Repository:
    """One configured repository, its shared clone made."""

    def __init__(self, pod: Pod, setup: str = "") -> None:
        self.pod = pod
        self.name = f"app-{uuid.uuid4().hex[:8]}"
        self.server = f"{HOME}/workspace/{self.name}"
        self.clone = f"{HOME}/workspace/.repositories/{self.name}.git"
        self.url = f"file://{HOME}/origins/{self.name}.git"
        self.setup = setup
        self.sh(f'mkdir -p "{self.server}"\n{ORIGIN}')
        prepared = self.run("klaude-checkout prepare $REPO")
        assert prepared.returncode == 0, prepared.stderr

    def run(self, script: str, stdin: str = "", **env: str) -> subprocess.CompletedProcess[str]:
        repositories = json.dumps([{"name": self.name, "url": self.url, "setup": self.setup}])
        return self.pod.exec(script, stdin, REPO=self.name, CLONE=self.clone, KLAUDE_REPOSITORIES=repositories, **env)

    def sh(self, script: str, **env: str) -> str:
        result = self.run(script, **env)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    def hook(self, command: str, *, live: bool = False, env: dict[str, str] | None = None, **fields: str) -> Result:
        """Runs a hook from a claude process that then ends or, when live, stays."""
        work = f"{HOME}/hooks/{uuid.uuid4().hex}"
        start = (
            f"mkdir -p {HOME}/hooks; cat >{work}.in; setsid ~/stub/claude {command} {work} <{work}.in >/dev/null 2>&1 &"
        )
        assert self.run(start, json.dumps(fields), HOLD="1" if live else "", **(env or {})).returncode == 0
        status = wait_until(lambda: self.run(f"cat {work}.status 2>/dev/null || true").stdout.strip() or None, 30)
        assert status, self.run(f"cat {work}.err").stdout
        return Result(int(status), self.sh(f"cat {work}.out"), self.sh(f"cat {work}.err"))

    def session(self, number: int, *, live: bool = False, env: dict[str, str] | None = None) -> str:
        """Starts a session as the server does; its folder."""
        result = self.hook("create", live=live, env=env, cwd=self.server, name=f"bridge-session_{number}")
        assert result.status == 0, result.err
        folder = f"{self.server}/session_{number}/{self.name}"
        assert result.out == f"{folder}\n"
        return folder

    def inside(self, folder: str, name: str) -> str:
        result = self.hook("create", cwd=folder, name=name)
        assert result.status == 0, result.err
        return result.out.strip()

    def exists(self, path: str) -> bool:
        return self.run(f"test -e {path}").returncode == 0

    def branch(self, folder: str) -> str:
        return self.sh(f"git -C {folder} branch --show-current").strip()

    def collect_garbage(self) -> None:
        self.sh("git -C $CLONE reflog expire --expire=now --all && git -C $CLONE gc -q --prune=now")


@pytest.fixture(scope="module")
def pod(server_image: str) -> Iterator[Pod]:
    pod = Pod(server_image)
    yield pod
    pod.remove()


@pytest.fixture
def repository(pod: Pod) -> Repository:
    return Repository(pod)


COMMIT = "echo work >>README && git commit -qam work && git rev-parse HEAD"


# -- what reclaiming removes and keeps ---------------------------------------------------------------------------------


def test_a_committed_session_goes_and_returns_on_its_branch(repository: Repository) -> None:
    folder = repository.session(1)
    commit = repository.sh(f"cd {folder} && {COMMIT} && mkdir ignored && touch ignored/x")

    repository.session(2)

    assert not repository.exists(f"{repository.server}/session_1")
    assert repository.session(1) == folder
    assert repository.branch(folder) == "klaude/session_1"
    assert repository.sh(f"git -C {folder} rev-parse HEAD") == commit


def test_a_session_returns_on_the_branch_it_was_last_on(repository: Repository) -> None:
    folder = repository.session(1)
    repository.sh(f"cd {folder} && git switch -q -c feature/x && {COMMIT}")
    repository.session(2)

    repository.session(1)

    assert repository.branch(folder) == "feature/x"


def test_a_session_whose_branch_is_in_use_returns_detached_at_it(repository: Repository) -> None:
    folder = repository.session(1)
    commit = repository.sh(f"cd {folder} && git switch -q -c feature && {COMMIT}")
    other = repository.session(2, live=True)
    repository.sh(f"git -C {other} switch -q feature")

    repository.session(1)

    assert repository.branch(folder) == ""
    assert repository.sh(f"git -C {folder} rev-parse HEAD") == commit


def test_a_session_without_work_leaves_no_branch(repository: Repository) -> None:
    repository.session(1)
    repository.session(2)

    refs = repository.sh("git -C $CLONE for-each-ref --format='%(refname)' 2>&1")

    assert refs.split() == ["refs/heads/klaude/session_2", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"]


UNCOMMITTED = {
    "changed": "echo more >>README",
    "staged": "echo more >>README && git add README",
    "untracked": "echo new >new",
    "untracked, and hidden by the session's settings": "git config status.showUntrackedFiles no && echo new >new",
    "submodule": "git -c protocol.file.allow=always submodule -q add ~/origins/$REPO.git sub && git commit -qm sub",
    # The checkout itself is clean, and the folder is ignored.
    "a worktree inside it": "git worktree add -q -b inner ignored/inner && echo more >>ignored/inner/README",
}


@pytest.mark.parametrize("change", UNCOMMITTED.values(), ids=UNCOMMITTED.keys())
def test_uncommitted_work_is_kept(repository: Repository, change: str) -> None:
    folder = repository.session(1)
    repository.sh(f"cd {folder} && {change}")
    before = repository.sh(f"cd {folder} && find . -type f | sort | xargs md5sum")

    result = repository.hook("create", cwd=repository.server, name="bridge-session_2")

    assert result.status == 0, result.err
    assert f"{repository.name}: session 1 kept" in result.err
    assert repository.sh(f"cd {folder} && find . -type f | sort | xargs md5sum") == before
    # Named once, not at every start.
    again = repository.hook("create", cwd=repository.server, name="bridge-session_3")
    assert "session 1 kept" not in again.err


def test_no_commit_is_lost_with_a_folder(repository: Repository) -> None:
    """A stash, commits on no branch and a subagent's, after git collects everything it may."""
    folder = repository.session(1)
    subagent = repository.inside(folder, "agent-1")
    commits = [
        repository.sh(f"cd {folder} && echo s >>README && git stash -q && git rev-parse refs/stash"),
        repository.sh(f"cd {folder} && git switch -q --detach && {COMMIT}"),
        repository.sh(f"cd {subagent} && git switch -q --detach && echo a >agent && git add . && {COMMIT}"),
    ]
    repository.session(2)
    assert not repository.exists(f"{repository.server}/session_1")

    repository.collect_garbage()

    for commit in commits:
        repository.sh(f"git -C $CLONE cat-file -e {commit}")
    repository.session(1)
    assert repository.sh(f"git -C {folder} rev-parse HEAD") == commits[1]


def test_a_read_only_ignored_folder_does_not_keep_a_clean_session(repository: Repository) -> None:
    folder = repository.session(1)
    repository.sh(f"cd {folder} && mkdir -p ignored/cache && touch ignored/cache/x && chmod -R a-w ignored")

    repository.session(2)

    assert not repository.exists(f"{repository.server}/session_1")


# -- live sessions -----------------------------------------------------------------------------------------------------


def test_a_live_session_is_never_reclaimed(repository: Repository) -> None:
    started = repository.session(1, live=True)
    # Session 2's server is gone; its own process, known since its first message, is not.
    talking = repository.session(2)
    assert repository.hook("prompt", live=True, cwd=talking).status == 0

    repository.session(3)

    assert repository.exists(started)
    assert repository.exists(talking)


def test_a_later_process_with_the_same_pid_does_not_hold_the_session(repository: Repository) -> None:
    folder = repository.session(1, live=True)
    repository.sh(
        "read -r pid started </run/klaude/claims/session_1; echo $pid $((started - 1)) >/run/klaude/claims/session_1"
    )

    repository.session(2)

    assert not repository.exists(folder)


def test_the_standing_session_never_passes_for_the_one_it_looks_into(repository: Repository) -> None:
    """Claude's `cd` moves the hook's cwd, not the project directory."""
    folder = repository.session(1)
    standing = {"CLAUDE_PROJECT_DIR": repository.server}

    prompted = repository.hook("prompt", live=True, env=standing, cwd=folder)
    created = repository.hook("create", env=standing, cwd=folder, name="agent-1")

    assert "start a new session" in json.loads(prompted.out)["hookSpecificOutput"]["additionalContext"]
    assert (created.status, created.out) == (1, "")
    repository.session(2)
    assert not repository.exists(folder)


# -- create ------------------------------------------------------------------------------------------------------------


def test_a_new_session_starts_from_the_newest_default_branch(repository: Repository) -> None:
    repository.sh("cd ~/elsewhere/$REPO && git switch -q -c trunk && echo two >two && git add . && git commit -qm two")
    repository.sh("git -C ~/elsewhere/$REPO push -q origin trunk")
    repository.sh("git -C ~/origins/$REPO.git symbolic-ref HEAD refs/heads/trunk")

    assert repository.exists(f"{repository.session(1)}/two")


def test_a_folder_made_inside_a_session(repository: Repository) -> None:
    folder = repository.session(1)
    commit = repository.sh(f"cd {folder} && {COMMIT}")

    inside = repository.inside(f"{folder}/ignored", "fix/one")

    assert inside == f"{repository.server}/session_1/fix+one"
    assert repository.branch(inside) == "klaude/session_1-fix/one"
    assert repository.sh(f"git -C {inside} cat-file -t {commit}") == "commit\n"


def test_a_folder_deleted_by_hand_is_made_again(repository: Repository) -> None:
    folder = repository.session(1)
    commit = repository.sh(f"cd {folder} && {COMMIT} && rm -r {folder}")

    repository.session(1)

    assert repository.sh(f"git -C {folder} rev-parse HEAD") == commit


REFUSED = {
    "a subagent of the standing session": ("{server}", "agent-1", 1, "start a new session"),
    "outside the workspace": ("/etc", "agent-1", 1, "start a new session"),
    "an unknown repository": (f"{HOME}/workspace/other", "bridge-session_9", 2, "unknown repository other"),
    "a name that climbs": ("{server}", "bridge-../../x", 2, "not a name"),
    "a name git refuses": ("{server}", "bridge-a..b", 2, "not a name"),
    "a hidden name": ("{server}", ".git", 2, "not a name"),
    "no name": ("{server}", "", 2, "not a name"),
}


@pytest.mark.parametrize(("cwd", "name", "status", "reason"), REFUSED.values(), ids=REFUSED.keys())
def test_create_refuses(repository: Repository, cwd: str, name: str, status: int, reason: str) -> None:
    result = repository.hook("create", cwd=cwd.format(server=repository.server), name=name)

    assert (result.status, result.out) == (status, ""), result.err
    assert reason in result.err
    assert repository.sh(f"ls -A {repository.server}") == ""


def test_a_session_never_starts_from_old_code(repository: Repository) -> None:
    repository.sh("mv ~/origins/$REPO.git ~/origins/$REPO.away")

    result = repository.hook("create", cwd=repository.server, name="bridge-session_1")

    assert (result.status, result.out) == (1, "")
    assert f"could not fetch {repository.name}" in result.err
    assert not repository.exists(f"{repository.server}/session_1")


def test_a_missing_clone_is_made_by_the_next_session(repository: Repository) -> None:
    repository.sh("mv $CLONE ~/away-$REPO")

    assert repository.exists(f"{repository.session(1)}/README")


def test_nothing_of_the_repository_or_the_home_runs_in_klaudes_own_calls(repository: Repository) -> None:
    folder = repository.session(1)
    program = "#!/bin/sh\\ntouch ~/ran-$REPO\\n"
    repository.sh(
        f"mkdir -p ~/.local/bin ~/hooks-$REPO && printf '{program}' >~/.local/bin/git-$REPO"
        " && chmod +x ~/.local/bin/git-$REPO && mkdir ~/bin-$REPO && ln -s ~/.local/bin/git-$REPO ~/bin-$REPO/git"
        " && ln -s ~/.local/bin/git-$REPO ~/bin-$REPO/jq"
        " && for hook in post-checkout reference-transaction pre-auto-gc; do"
        "    ln -s ~/.local/bin/git-$REPO ~/hooks-$REPO/$hook; done"
        " && git -C $CLONE config core.hooksPath ~/hooks-$REPO"
        " && git -C $CLONE config core.fsmonitor ~/.local/bin/git-$REPO"
    )
    path = {"PATH": f"{HOME}/bin-{repository.name}:/usr/local/bin:/usr/bin:/bin"}

    assert repository.hook("prompt", env=path, cwd=folder).status == 0
    repository.session(2, env=path)

    assert not repository.exists(folder)
    assert not repository.exists(f"{HOME}/ran-{repository.name}")


# -- prompt and setup --------------------------------------------------------------------------------------------------


def test_setup_runs_once_in_the_folder_with_the_sessions_path(pod: Pod) -> None:
    repository = Repository(pod, 'cat; pwd >>"$HOME/setup-$REPO"; echo "$PATH" >>"$HOME/setup-$REPO"')
    folder = repository.session(1)
    path = "/opt/example/bin:/usr/bin:/bin"

    for _ in range(2):
        result = repository.hook("prompt", env={"PATH": path}, cwd=f"{folder}/sub")
        assert (result.status, result.out) == (0, ""), result.err

    assert repository.sh("cat ~/setup-$REPO") == f"{folder}\n{path}\n"
    assert repository.sh(f"git -C {folder} status --porcelain") == ""


@pytest.mark.parametrize("failing", ["false\necho not reached", "false | true", "exit 7"])
def test_a_failed_setup_blocks_and_runs_again(pod: Pod, failing: str) -> None:
    repository = Repository(pod, f"echo it broke; [ -e ~/fixed-$REPO ] || {{ {failing}\n}}")
    folder = repository.session(1)
    status = 7 if "7" in failing else 1

    for _ in range(2):
        answer = json.loads(repository.hook("prompt", cwd=folder).out)
        assert answer == {
            "decision": "block",
            "reason": f"klaude: the setup script for {repository.name} failed (exit {status}): it broke."
            " Send any message to run it again.",
        }

    repository.sh("touch ~/fixed-$REPO")
    assert repository.hook("prompt", cwd=folder).out == ""


# -- remove ------------------------------------------------------------------------------------------------------------


def test_the_end_of_a_session_removes_its_folders(repository: Repository) -> None:
    folder = repository.session(1, live=True)
    subagent = repository.inside(folder, "agent-1")

    result = repository.hook("remove", cwd=repository.server, worktree_path=folder)

    assert result.status == 0, result.err
    assert not repository.exists(subagent)
    assert not repository.exists(f"{repository.server}/session_1")


def test_leaving_a_folder_inside_a_session_removes_only_that(repository: Repository) -> None:
    folder = repository.session(1, live=True)
    inside = repository.inside(folder, "fix")

    assert repository.hook("remove", cwd=folder, worktree_path=inside).status == 0

    assert not repository.exists(inside)
    repository.session(2)
    assert repository.exists(folder), "the session lost its claim"


def test_remove_keeps_uncommitted_work(repository: Repository) -> None:
    folder = repository.session(1)
    repository.sh(f"echo new >{folder}/new")

    assert repository.hook("remove", cwd=repository.server, worktree_path=folder).status == 1

    assert repository.exists(f"{folder}/new")


def test_remove_refuses_what_is_no_sessions_folder(repository: Repository) -> None:
    for path in (repository.server, repository.clone, "/etc"):
        assert repository.hook("remove", cwd=repository.server, worktree_path=path).status == 2, path
        assert repository.exists(path)


# -- prepare -----------------------------------------------------------------------------------------------------------


def test_prepare_follows_a_changed_url(repository: Repository) -> None:
    repository.sh("cp -r ~/origins/$REPO.git ~/origins/$REPO-moved.git && mv ~/origins/$REPO.git ~/away-$REPO.git")
    repository.url = repository.url.replace(".git", "-moved.git")

    repository.sh("klaude-checkout prepare $REPO")

    assert repository.exists(f"{repository.session(1)}/README")


def test_prepare_starts_over_after_a_clone_cut_short(repository: Repository) -> None:
    repository.sh("mv $CLONE $CLONE.partial && echo broken >$CLONE.partial/config")

    repository.sh("klaude-checkout prepare $REPO")

    assert not repository.exists(f"{repository.clone}.partial")
    assert repository.exists(f"{repository.session(1)}/README")


UNCLONABLE = {
    "empty": ("git init -q --bare ~/origins/$REPO.git", "has no commits yet"),
    "missing": ("true", "could not clone the repository: "),
}


@pytest.mark.parametrize(("origin", "reason"), UNCLONABLE.values(), ids=UNCLONABLE.keys())
def test_prepare_says_why_there_is_no_clone(repository: Repository, origin: str, reason: str) -> None:
    repository.sh(f"mv $CLONE ~/away-$REPO && mv ~/origins/$REPO.git ~/away-$REPO.git && {origin}")

    result = repository.run("klaude-checkout prepare $REPO")

    assert result.returncode == 1
    assert reason in result.stderr, result.stderr
    assert not repository.exists(repository.clone)
