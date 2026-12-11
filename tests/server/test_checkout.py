"""klaude-checkout, run inside the server image on the pod's volumes: which folders come, go and stay.

Each test has a repository of its own. The hooks' caller is a stand-in `claude` process; tests/server/test_tracer.py
runs them from the real one."""

import json
import re
import subprocess
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest

from tests.server.conftest import HOME, PodVolumes, wait_until

pytestmark = pytest.mark.docker

# Runs one hook as Claude Code would, from a process named claude, and with HOLD stays alive after it.
CLAUDE = """#!/bin/bash
"${CHECKOUT:-/usr/local/bin/klaude-checkout}" "$1" >"$2.out" 2>"$2.err"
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

    def __init__(self, image: str, workspace_size: str = "") -> None:
        self.volumes = PodVolumes(image, workspace_size=workspace_size)
        self.name = f"klaude-test-checkout-{uuid.uuid4().hex[:12]}"
        identity = [
            option
            for variable in ("AUTHOR_NAME", "AUTHOR_EMAIL", "COMMITTER_NAME", "COMMITTER_EMAIL")
            for option in ("-e", f"GIT_{variable}=a@example.com")
        ]
        options = ("--name", self.name, *identity, *self.volumes.server_options())
        start = ["docker", "run", "-d", *options, image, "sleep", "infinity"]
        subprocess.run(start, capture_output=True, check=True, timeout=60)
        made = self.exec(
            "mkdir -p /run/klaude/locks /run/klaude/claims /run/klaude/status ~/stub && cat >~/stub/claude", CLAUDE
        )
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

    def as_root(self, script: str) -> None:
        command = ["docker", "exec", "-u", "0", self.name, "sh", "-ec", script]
        subprocess.run(command, capture_output=True, check=True, timeout=60)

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
        chart = {"KLAUDE_NAME": "example", "KLAUDE_REPOSITORIES": repositories, "KLAUDE_MIN_FREE_SPACE": "1Mi"}
        return self.pod.exec(script, stdin, **{"REPO": self.name, "CLONE": self.clone, **chart, **env})

    def sh(self, script: str, **env: str) -> str:
        result = self.run(script, **env)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    def hook(self, command: str, *, live: bool = False, env: dict[str, str] | None = None, **fields: str) -> Result:
        """Runs a hook from a claude process that then ends or, when live, stays."""
        work = f"/run/klaude/hooks/{uuid.uuid4().hex}"
        start = "mkdir -p /run/klaude/hooks\n"
        start += f"cat >{work}.in; setsid ~/stub/claude {command} {work} <{work}.in >/dev/null 2>&1 &"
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

    def refused(self, number: int, env: dict[str, str] | None = None) -> str:
        """Starts a session that cannot have its folder; the answer to a message in what it got."""
        result = self.hook("create", env=env, cwd=self.server, name=f"bridge-session_{number}")
        assert result.status == 0, result.err
        assert result.out == f"/run/klaude/refused/session_{number}\n"
        answer = json.loads(self.hook("prompt", cwd=result.out.strip()).out)
        assert answer["decision"] == "block"
        return str(answer["reason"])

    def kept(self) -> list[str]:
        return self.sh("klaude-checkout kept $REPO").splitlines()

    def status(self) -> object:
        return json.loads(self.sh("cat /run/klaude/status/$REPO.json"))

    def standing(self) -> str:
        """What the standing session is told with a message."""
        result = self.hook("prompt", cwd=self.server)
        assert result.status == 0, result.err
        return str(json.loads(result.out)["hookSpecificOutput"]["additionalContext"])

    def inside(self, folder: str, name: str) -> str:
        result = self.hook("create", cwd=folder, name=name)
        assert result.status == 0, result.err
        return result.out.strip()

    def exists(self, path: str) -> bool:
        return self.run(f"test -e {path}").returncode == 0

    def branch(self, folder: str) -> str:
        return self.sh(f"git -C {folder} branch --show-current").strip()

    def impatient(self, limit: str) -> dict[str, str]:
        """The environment for a klaude-checkout that has 2 seconds for this limit of its own."""
        return self.altered(f"s/^{limit}=[0-9]*$/{limit}=2/")

    def altered(self, change: str) -> dict[str, str]:
        """The environment for a klaude-checkout with this sed command applied to it."""
        copy = f"{HOME}/altered-{uuid.uuid4().hex}"
        self.sh(f"sed '{change}' /usr/local/bin/klaude-checkout >{copy} && chmod +x {copy}")
        assert self.run(f"cmp -s {copy} /usr/local/bin/klaude-checkout").returncode == 1
        return {"CHECKOUT": copy}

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


# Never the same commit twice, also within one second.
COMMIT = "echo work >>README && git commit -qam work-$RANDOM-$RANDOM && git rev-parse HEAD"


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

    assert refs.split() == [
        "refs/heads/klaude/session_2",
        "refs/klaude-head",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/main",
    ]


UNCOMMITTED = {
    "changed": "echo more >>README",
    "staged": "echo more >>README && git add README",
    "untracked": "echo new >new",
    "untracked, and hidden by the session's settings": "git config status.showUntrackedFiles no && echo new >new",
    "submodule": "git -c protocol.file.allow=always submodule -q add ~/origins/$REPO.git sub && git commit -qm sub",
    # The checkout itself is clean, and the folder is ignored.
    "in a file marked skip-worktree": "git update-index --skip-worktree README && echo more >>README",
    "in a file marked assume-unchanged": "git update-index --assume-unchanged README && echo more >>README",
    # The folder is clean here: the change is only in the rebase's own files.
    "set aside by a rebase": "git commit -q --allow-empty -m two && echo more >>README"
    " && GIT_SEQUENCE_EDITOR='sed -i 1ibreak' git rebase -q -i --autostash HEAD~1 && git diff --quiet",
    "in a folder git cannot read": "mkdir closed && echo new >closed/new && chmod 0 closed",
    "locked": "git worktree lock .",
    "a worktree inside it": "git worktree add -q -b inner ignored/inner && echo more >>ignored/inner/README",
}


@pytest.mark.parametrize("change", UNCOMMITTED.values(), ids=UNCOMMITTED.keys())
def test_uncommitted_work_is_kept(repository: Repository, change: str) -> None:
    folder = repository.session(1)
    repository.sh(f"cd {folder} && {change}")
    content = f"cd {folder} && {{ find . -type f 2>/dev/null || true; }} | sort | xargs md5sum"
    before = repository.sh(content)

    result = repository.hook("create", cwd=repository.server, name="bridge-session_2")

    assert result.status == 0, result.err
    assert f"{repository.name}: session 1 kept" in result.err
    assert repository.sh(content) == before
    listed = f"folder ~/workspace/{repository.name}/session_1: "
    assert [item for item in repository.kept() if item.startswith(listed)]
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


def test_a_read_only_session_folder_is_reclaimed(repository: Repository) -> None:
    folder = repository.session(1)
    repository.sh(f"chmod a-w {folder}")

    repository.session(2)

    assert not repository.exists(f"{repository.server}/session_1")


def test_a_folder_whose_files_git_cannot_list_is_kept(repository: Repository) -> None:
    folder = repository.session(1)
    repository.sh(f"cd {folder} && {UNCOMMITTED['in a file marked skip-worktree']}")
    broken = repository.altered("s/ls-files -v/ls-files --no-such-option/")

    result = repository.hook("create", env=broken, cwd=repository.server, name="bridge-session_2")

    assert "session 1 kept: git could not list its files" in result.err
    assert repository.sh(f"cat {folder}/README") == "one\nmore\n"


def test_a_sparse_checkout_does_not_keep_a_clean_session(repository: Repository) -> None:
    """The files it leaves out are marked skip-worktree too."""
    repository.sh(
        "cd ~/elsewhere/$REPO && mkdir a b && touch a/x b/x && git add . && git commit -qm two && git push -q"
    )
    folder = repository.session(1)
    repository.sh(f"cd {folder} && git sparse-checkout set a && [ ! -e b ]")

    repository.session(2)

    assert not repository.exists(folder)


def trash(repository: Repository) -> str:
    return repository.sh("ls -A $CLONE.trash")


def test_a_folder_that_cannot_be_deleted_is_in_no_ones_way(repository: Repository) -> None:
    """As after a container that ran as another user. Nothing may be left at the session's path that could pass for a
    worktree, least of all for another session's."""
    folder = repository.session(1)
    commit = repository.sh(f"cd {folder} && {COMMIT} && mkdir -p ignored/data && touch ignored/data/x")
    repository.pod.as_root(f"chown -R 100999 {folder}/ignored/data && chmod 700 {folder}/ignored/data")

    started = repository.hook("create", live=True, cwd=repository.server, name="bridge-session_2")

    assert f"could not delete all of ~/workspace/.repositories/{repository.name}.git.trash: rm: " in started.err
    assert not repository.exists(f"{repository.server}/session_1")
    assert repository.session(1) == folder
    other = started.out.strip()
    assert (repository.branch(folder), repository.branch(other)) == ("klaude/session_1", "klaude/session_2")
    assert repository.sh(f"git -C {folder} rev-parse HEAD") == commit
    repository.sh(f"cd {folder} && {COMMIT}")
    assert repository.sh(f"git -C {other} status --porcelain") == ""
    # Tried again, and gone once it can be.
    assert trash(repository)
    repository.pod.as_root(f"chown -R 10001 {repository.clone}.trash")
    repository.session(3)
    assert trash(repository) == ""


def test_another_sessions_folder_never_passes_for_the_sessions_own(repository: Repository) -> None:
    """A copy names the git directory of the one it was made from."""
    folder = repository.session(1)
    other = repository.session(2, live=True)
    repository.sh(f"mkdir -p {folder} && cp -r {other}/. {folder}")

    repository.session(1)

    assert (repository.branch(folder), repository.branch(other)) == ("klaude/session_1", "klaude/session_2")


def test_a_process_that_outlives_its_session_does_not_keep_it_from_returning(repository: Repository) -> None:
    folder = repository.session(1)
    commit = repository.sh(f"cd {folder} && {COMMIT} && mkdir ignored")
    write = f"mkdir -p {folder}/ignored; echo x >{folder}/ignored/$RANDOM; echo x >ignored/$RANDOM"
    write = f"while sleep 0.02; do {write}; done"
    repository.sh(f"cd {folder} && (setsid bash -c '{write}' >/dev/null 2>&1 & echo $! >~/writer-$REPO)")

    for number in (2, 1):
        repository.session(number)
    repository.sh("pkill -KILL -s $(cat ~/writer-$REPO)")

    assert repository.sh(f"git -C {folder} rev-parse HEAD") == commit
    assert repository.sh(f"git -C {folder} status --porcelain") == ""


def test_a_folder_cut_short_while_it_is_made_is_never_handed_out(repository: Repository) -> None:
    slow = "git -C $CLONE config filter.slow.smudge 'touch ~/smudging-$REPO; sleep 60; cat'"
    repository.sh(f"{slow} && mkdir -p $CLONE/info && echo '.gitignore filter=slow' >$CLONE/info/attributes")
    request = json.dumps({"cwd": repository.server, "name": "bridge-session_1"})
    repository.sh(
        f"echo '{request}' >~/request-$REPO; setsid ~/stub/claude create ~/cut-$REPO <~/request-$REPO >/dev/null 2>&1 &"
    )
    assert wait_until(lambda: repository.exists(f"{HOME}/smudging-{repository.name}") or None, 20)
    repository.sh("pkill -KILL -f '[k]laude-checkout create'; pkill -KILL -x git; pkill -KILL -f '[s]leep 60'")
    repository.sh("rm $CLONE/info/attributes")
    repository.sh("cd ~/elsewhere/$REPO && echo two >two && git add . && git commit -qm two && git push -q")

    for number in (1, 2):
        folder = repository.session(number, live=True)
        assert repository.sh(f"git -C {folder} status --porcelain; cat {folder}/two") == "two\n"

    worktrees = repository.sh("git -C $CLONE worktree list --porcelain")
    assert worktrees.count("worktree ") == 3
    assert "locked" not in worktrees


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


def test_a_session_whose_branch_was_deleted_returns_on_its_own(repository: Repository) -> None:
    folder = repository.session(1)
    repository.sh(f"cd {folder} && git switch -q -c feature && {COMMIT}")
    repository.session(2)
    repository.sh("git -C $CLONE branch -qD feature")

    repository.session(1)

    assert repository.branch(folder) == "klaude/session_1"


def test_a_session_back_on_its_own_branch_returns_there(repository: Repository) -> None:
    """Not on the one recorded the time before."""
    folder = repository.session(1)
    repository.sh(f"cd {folder} && git switch -q -c feature && {COMMIT}")
    for number in (2, 1):
        repository.session(number)
    repository.sh(f"cd {folder} && git switch -q -c klaude/session_1 2>/dev/null || git switch -q klaude/session_1")
    commit = repository.sh(f"cd {folder} && {COMMIT}")
    repository.session(3)

    repository.session(1)

    assert repository.sh(f"git -C {folder} rev-parse HEAD") == commit


def test_sessions_start_from_the_configured_url_wherever_origin_points(repository: Repository) -> None:
    """`gh repo fork --remote` renames the shared clone's origin and makes the fork the new one."""
    repository.sh("cp -r ~/origins/$REPO.git ~/origins/$REPO-fork.git")
    repository.sh("cd ~/elsewhere/$REPO && echo two >two && git add . && git commit -qm two && git push -q")
    folder = repository.session(1, live=True)
    repository.sh(
        f"cd {folder} && git remote rename origin upstream 2>/dev/null"
        " && git remote add origin file://$HOME/origins/$REPO-fork.git && git fetch -q origin"
    )
    fork = repository.sh("git -C $CLONE rev-parse refs/remotes/origin/main")
    repository.sh("cd ~/elsewhere/$REPO && echo three >three && git add . && git commit -qm three && git push -q")

    assert repository.exists(f"{repository.session(2)}/three")

    assert repository.exists(f"{repository.inside(folder, 'agent-1')}/three")
    assert repository.sh("git -C $CLONE rev-parse refs/remotes/origin/main") == fork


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
    "a session without a name": ("{server}", "bridge-", 1, "start a new session"),
    "a hidden name": ("{server}", ".git", 2, "not a name"),
    "no name": ("{server}", "", 2, "not a name"),
}


@pytest.mark.parametrize(("cwd", "name", "status", "reason"), REFUSED.values(), ids=REFUSED.keys())
def test_create_refuses(repository: Repository, cwd: str, name: str, status: int, reason: str) -> None:
    result = repository.hook("create", cwd=cwd.format(server=repository.server), name=name)

    assert (result.status, result.out) == (status, ""), result.err
    assert reason in result.err
    assert repository.sh(f"ls -A {repository.server}") == ""


def test_a_missing_clone_is_made_by_the_next_session(repository: Repository) -> None:
    repository.sh("mv $CLONE ~/away-$REPO")

    assert repository.exists(f"{repository.session(1)}/README")

    assert repository.sh("git -C $CLONE symbolic-ref refs/remotes/origin/HEAD") == "refs/remotes/origin/main\n"


# -- refused sessions --------------------------------------------------------------------------------------------------

AGAIN = " Archive this session and start a new one once that is fixed."


def test_a_session_never_starts_from_old_code(repository: Repository) -> None:
    repository.sh("mv ~/origins/$REPO.git ~/origins/$REPO.away")

    reason = repository.refused(1)

    assert reason.startswith(f"klaude: could not fetch {repository.name}, and does not start from old code: fatal: ")
    assert reason.endswith(AGAIN)
    assert not repository.exists(f"{repository.server}/session_1")
    assert repository.status() == {"ready": False, "kept": 0}
    repository.sh("mv ~/origins/$REPO.away ~/origins/$REPO.git")
    repository.session(2)
    assert repository.status() == {"ready": True, "kept": 0}


def test_a_failed_clone_refuses_the_session_and_the_next_one_tries_again(repository: Repository) -> None:
    repository.sh("mv $CLONE ~/away-$REPO && mv ~/origins/$REPO.git ~/origins/$REPO.away")

    reason = repository.refused(1)

    assert reason.startswith(f"klaude: could not clone {repository.name}: fatal: ")
    assert reason.endswith(AGAIN)
    assert "\n" not in reason
    repository.sh("mv ~/origins/$REPO.away ~/origins/$REPO.git")
    repository.session(2)
    # The same session too, if it comes back.
    repository.session(1)
    assert not repository.exists("/run/klaude/refused/session_1")


def test_a_remote_that_never_answers_refuses_the_session(repository: Repository) -> None:
    listen = "import socket, time; s = socket.create_server(('127.0.0.1', 0)); print(s.getsockname()[1], flush=True)"
    repository.sh(f'(setsid python3 -c "{listen}; time.sleep(60)" >~/port-$REPO 2>/dev/null &) ; sleep 1')
    repository.url = f"http://127.0.0.1:{repository.sh('cat ~/port-$REPO').strip()}/app.git"

    reason = repository.refused(1, env=repository.impatient("network_limit"))

    assert reason.endswith(f"does not start from old code: no answer within the time limit.{AGAIN}")


def test_the_reason_names_the_lock_file_a_killed_git_left(repository: Repository) -> None:
    repository.sh("cd ~/elsewhere/$REPO && git commit -q --allow-empty -m two && git push -q")
    repository.sh("touch $CLONE/refs/klaude-head.lock")

    assert "refs/klaude-head.lock': File exists" in repository.refused(1)


@pytest.mark.parametrize("ref", ["refs/remotes/origin/main", "refs/remotes/origin/HEAD", "refs/tags/v1"])
def test_a_lock_file_on_a_ref_klaude_does_not_need_refuses_no_session(repository: Repository, ref: str) -> None:
    repository.sh("cd ~/elsewhere/$REPO && echo two >two && git add . && git commit -qm two && git tag v1")
    repository.sh("git -C ~/elsewhere/$REPO push -q origin HEAD:main v1")
    repository.sh(f"touch $CLONE/{ref}.lock")

    result = repository.hook("create", cwd=repository.server, name="bridge-session_1")

    assert result.out == f"{repository.server}/session_1/{repository.name}\n", result.err
    assert repository.exists(f"{result.out.strip()}/two")
    assert f"{repository.name}: could not update origin/main: " in result.err
    assert repository.status() == {"ready": True, "kept": 0}
    # They follow once the lock file is gone.
    repository.sh(f"rm $CLONE/{ref}.lock")
    repository.session(2)
    commits = repository.sh("git -C $CLONE rev-parse refs/klaude-head origin/main origin/HEAD v1").split()
    assert len(set(commits)) == 1


def test_a_hang_on_a_ref_klaude_does_not_need_refuses_no_session(repository: Repository) -> None:
    """It uses up the hook's time, here 10 seconds. A folder that takes 2 to make must not be left with less."""
    repository.sh("cd ~/elsewhere/$REPO && echo two >two && git add . && git commit -qm two && git push -q")
    slow = "git -C $CLONE config filter.slow.smudge 'sleep 2; cat'"
    repository.sh(f"{slow} && mkdir -p $CLONE/info && echo 'README filter=slow' >$CLONE/info/attributes")
    # git waits for this lock file for good.
    repository.sh("git -C $CLONE config core.filesRefLockTimeout -1 && touch $CLONE/refs/remotes/origin/main.lock")
    hurried = repository.altered("s/create) deadline=570 /create) deadline=10 /")

    result = repository.hook("create", env=hurried, cwd=repository.server, name="bridge-session_1")

    assert result.out == f"{repository.server}/session_1/{repository.name}\n", result.err
    assert repository.exists(f"{result.out.strip()}/two")
    assert f"{repository.name}: could not update origin/main: no answer within the time limit" in result.err
    assert repository.status() == {"ready": True, "kept": 0}


def test_a_folder_git_cannot_make_refuses_the_session(repository: Repository) -> None:
    repository.sh("echo in the way >~/workspace/$REPO/session_1")

    reason = repository.refused(1)

    assert reason.startswith("klaude: could not make the session's folder: mkdir: ")
    assert repository.status() == {"ready": False, "kept": 0}


NO_SPACE = {"KLAUDE_MIN_FREE_SPACE": "900000Ti"}


def test_a_full_workspace_refuses_the_session_and_says_what_is_large(repository: Repository) -> None:
    # Larger than what other tests leave.
    repository.sh("mkdir ~/large-$REPO && fallocate -l 300M ~/large-$REPO/x")

    reason = repository.refused(1, env=NO_SPACE)
    repository.sh("rm -r ~/large-$REPO")

    size = r"[\d.]+[KMGT]i"
    assert re.fullmatch(
        rf"klaude: {size} free on the workspace volume, below the 900000Ti a new session needs\."
        rf" Largest: ~/large-{repository.name} \(30[01]Mi\), ~/\S+ \({size}\), ~/\S+ \({size}\)\."
        rf'{AGAIN} The "example {repository.name}" session can free space\.',
        reason,
    ), reason
    assert repository.status() == {"ready": False, "kept": 0}


def test_ended_sessions_are_reclaimed_before_space_is_judged(repository: Repository) -> None:
    """So their folders' space counts. A session that has its folder needs none."""
    live, ended = repository.session(1, live=True), repository.session(2)

    repository.refused(3, env=NO_SPACE)

    assert not repository.exists(ended)
    assert repository.session(1, env=NO_SPACE) == live


@pytest.fixture
def small_pod(server_image: str) -> Iterator[Pod]:
    pod = Pod(server_image, workspace_size="60m")
    yield pod
    pod.remove()


LEFT_ON = {
    "its own branch": "true",
    "another branch": "git switch -q -c feature",
    "no branch": "git switch -q --detach",
}


@pytest.mark.parametrize("left_on", LEFT_ON.values(), ids=LEFT_ON.keys())
def test_a_volume_full_to_the_last_byte_is_freed_of_ended_sessions(small_pod: Pod, left_on: str) -> None:
    repository = Repository(small_pod)
    folder = repository.session(1)
    commit = repository.sh(f"cd {folder} && {left_on} && {COMMIT} && mkdir ignored")
    repository.sh(f"! cat /dev/zero >{folder}/ignored/large 2>/dev/null")
    repository.sh("! echo x >~/more 2>/dev/null")

    repository.session(2, env={"KLAUDE_MIN_FREE_SPACE": "8Mi"})

    assert not repository.exists(folder)
    repository.session(1)
    assert repository.sh(f"git -C {folder} rev-parse HEAD") == commit


def test_the_large_folders_go_by_the_names_they_are_used_under(repository: Repository) -> None:
    """Deleting ~/.klaude as a whole would take /tmp and every session's history from under the running container."""
    repository.sh("fallocate -l 600M /tmp/x-$REPO && fallocate -l 500M ~/.claude/projects/x-$REPO")

    reason = repository.refused(1, env=NO_SPACE)
    repository.sh("rm /tmp/x-$REPO ~/.claude/projects/x-$REPO")

    assert re.search(r" Largest: /tmp \(60\dMi\), ~/\.claude/projects \(50\dMi\), ", reason), reason
    assert ".klaude" not in reason
    assert "Never delete ~/.klaude" in repository.standing()


def test_the_end_of_a_refused_session_removes_what_it_got(repository: Repository) -> None:
    repository.refused(1, env=NO_SPACE)
    stub = "/run/klaude/refused/session_1"

    assert repository.hook("remove", cwd=stub, worktree_path=stub).status == 0

    assert not repository.exists(stub)
    assert json.loads(repository.hook("prompt", cwd=stub).out)["decision"] == "block"


# -- kept work ---------------------------------------------------------------------------------------------------------


def test_kept_lists_what_is_on_no_remote_and_in_no_running_session(repository: Repository) -> None:
    changed = repository.session(1)
    repository.sh(f"cd {changed} && {COMMIT} && echo new >new")
    unpushed = repository.session(2)
    repository.sh(f"cd {unpushed} && git switch -q -c feature/x && {COMMIT} && {COMMIT}")
    detached = repository.session(3)
    commit = repository.sh(f"cd {detached} && git switch -q --detach && {COMMIT}").strip()
    pushed = repository.session(4)
    repository.sh(f"cd {pushed} && git switch -q -c pushed && {COMMIT} && git push -q origin pushed")
    running = repository.session(5, live=True)
    repository.sh(f"cd {running} && {COMMIT} && echo new >new")
    # Ages, oldest first.
    folder = f"{repository.server}/session_1"
    repository.sh(f"touch -d @1000 {folder}")

    for _ in ("before and", "after the ended ones are reclaimed"):
        items = repository.kept()
        assert (
            items[0] == f"folder ~/workspace/{repository.name}/session_1: uncommitted changes, branch klaude/session_1"
        )
        assert sorted(items[1:]) == [
            "branch feature/x: 2 commits not pushed",
            f"commit {commit[:12]}: 1 commits not pushed, on no branch (session 3)",
        ]
        repository.session(6, live=True)
        assert not repository.exists(detached)

    assert repository.status() == {"ready": True, "kept": 3}


def test_kept_names_a_folder_without_a_branch_and_one_with_a_submodule(repository: Repository) -> None:
    detached = repository.session(1)
    commit = repository.sh(f"cd {detached} && git switch -q --detach && echo new >new && git rev-parse HEAD")
    submodule = repository.session(2, live=True)
    repository.sh(f"cd {submodule} && {UNCOMMITTED['submodule']} && git push -q origin HEAD:sub")
    repository.sh("rm /run/klaude/claims/session_2")

    folder = f"folder ~/workspace/{repository.name}"
    assert sorted(repository.kept()) == [
        f"{folder}/session_1: uncommitted changes, commit {commit[:12]}",
        f"{folder}/session_2: submodules, branch klaude/session_2",
    ]


def test_kept_lists_the_stashes_of_ended_sessions(repository: Repository) -> None:
    for number in (1, 2):
        folder = repository.session(number, live=number == 2)
        repository.sh(f"cd {folder} && echo more >>README && git stash -q -m by-{number}")
    repository.session(3)

    assert repository.kept() == ["stash@{1} On klaude/session_1: by-1"]
    assert "by-1" in repository.standing()
    assert repository.status() == {"ready": True, "kept": 1}


def test_nothing_is_called_safe_when_git_cannot_read_the_clone(repository: Repository) -> None:
    folder = repository.session(1)
    repository.sh(f"echo new >{folder}/new && : >$CLONE/HEAD")

    result = repository.run("klaude-checkout kept $REPO")

    assert (result.returncode, result.stdout) == (1, "")
    assert f"could not tell what is kept in {repository.name}: fatal: not a git repository" in result.stderr
    told = repository.standing()
    assert "No kept work" not in told
    assert "take every session's folder and the shared clone for work that is nowhere else" in told
    assert repository.status() == {"ready": True, "kept": None}
    repository.refused(2)
    assert repository.exists(f"{folder}/new")


def test_kept_fails_when_git_cannot_list_the_worktrees(repository: Repository) -> None:
    broken = repository.altered("s/worktree list --porcelain/worktree list --no-such-option/")

    result = repository.run('"$CHECKOUT" kept $REPO', **broken)

    assert (result.returncode, result.stdout) == (1, "")
    assert f"could not tell what is kept in {repository.name}: git could not list the worktrees" in result.stderr


def test_the_folders_of_a_clone_that_was_deleted_stay_and_are_listed(repository: Repository) -> None:
    folder = repository.session(1)
    repository.sh(f"echo new >{folder}/new && mv $CLONE ~/away-$REPO")
    item = f"folder ~/workspace/{repository.name}/session_1/{repository.name}"
    assert repository.kept() == [f"{item}: not one of git's worktrees"]
    repository.sh("klaude-checkout prepare $REPO")
    assert repository.kept() == [f"{item}: not one of git's worktrees"]

    # It returns to a folder that works, the old one beside it.
    repository.session(1)

    assert repository.sh(f"git -C {folder} status --porcelain") == ""
    (left,) = repository.kept()
    assert re.fullmatch(rf"{re.escape(item)}\.old-\d+: not one of git's worktrees", left)
    assert repository.exists(f"{folder}.old-*/new")


def test_a_branch_git_cannot_read_is_not_left_out(repository: Repository) -> None:
    repository.sh(f"cd {repository.session(1)} && {COMMIT}")
    repository.sh("echo broken >$CLONE/refs/heads/broken")

    result = repository.run("klaude-checkout kept $REPO")

    assert result.returncode == 1
    assert "refs/heads/broken" in result.stderr


def test_the_standing_session_is_told_of_the_kept_work_afresh(repository: Repository) -> None:
    assert f"No kept work in {repository.name}." in repository.standing()
    folder = repository.session(1)
    repository.sh(f"cd {folder} && {COMMIT} && for i in $(seq 51); do git branch b$i; done")

    told = repository.standing()

    heading = f"\nKept work in {repository.name}:\n"
    assert heading in told
    *items, more = told.partition(heading)[2].splitlines()
    assert len(items) == 50
    assert all(re.fullmatch(r"branch \S+: 1 commits not pushed", item) for item in items)
    assert more == "and 2 more"
    assert repository.status() == {"ready": True, "kept": 52}
    repository.sh(f"git -C {folder} push -q origin HEAD:theirs")
    assert "No kept work" in repository.standing()
    assert repository.status() == {"ready": True, "kept": 0}


def test_the_standing_session_answers_while_a_session_is_being_made(repository: Repository) -> None:
    """Its maker holds the lock, for minutes when a clone is slow."""
    hold = "setsid flock /run/klaude/locks/$REPO sleep 30 >/dev/null 2>&1 & sleep 0.5"
    repository.sh(hold)

    assert "No kept work" in repository.standing()

    assert repository.run("flock -n /run/klaude/locks/$REPO true").returncode == 1, "the lock was free by then"


@pytest.mark.parametrize("left_on", ["git switch -q --detach", "git switch -q -c feature"], ids=["commit", "branch"])
def test_a_folder_stays_when_where_it_was_cannot_be_recorded(repository: Repository, left_on: str) -> None:
    folder = repository.session(1)
    commit = repository.sh(f"cd {folder} && {left_on} && {COMMIT}")
    repository.sh("chmod a-w $CLONE/refs")

    result = repository.hook("create", cwd=repository.server, name="bridge-session_2")
    repository.sh("chmod u+w $CLONE/refs")

    assert "session 1 could not be cleared up: fatal: " in result.err or "cleared up: error: " in result.err
    assert repository.sh(f"git -C {folder} rev-parse HEAD") == commit


def test_a_failed_fetch_stays_on_record_until_the_next_success(repository: Repository) -> None:
    repository.sh("mv ~/origins/$REPO.git ~/origins/$REPO.away")
    repository.refused(1)

    repository.standing()

    assert repository.status() == {"ready": False, "kept": 0}


def test_kept_refuses_an_unknown_repository(repository: Repository) -> None:
    assert repository.run("klaude-checkout kept other").returncode == 2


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


def test_a_filter_that_hangs_holds_no_session_up_for_long(repository: Repository) -> None:
    """A repository's own filters, git-lfs for one, must run."""
    folders = [repository.session(number, live=True) for number in (1, 2, 3)]
    hang = "git -C $CLONE config filter.slow.clean 'sleep 60; cat'"
    repository.sh(f"{hang} && mkdir -p $CLONE/info && echo '* filter=slow' >$CLONE/info/attributes")
    repository.sh("".join(f"touch -d @1000 {folder}/README\n" for folder in folders))
    repository.sh("for number in 1 2 3; do echo 1 1 >/run/klaude/claims/session_$number; done")

    result = repository.hook("create", env=repository.impatient("check_limit"), cwd=repository.server, name="bridge-x")

    assert result.out == f"{repository.server}/x/{repository.name}\n"
    assert "session 1 kept: git could not check it: no answer within the time limit" in result.err
    assert all(repository.exists(folder) for folder in folders)


def test_git_does_not_hold_the_repositorys_lock(repository: Repository) -> None:
    """What a git leaves running in the background would keep it."""
    folder = repository.session(1)
    repository.sh("git -C $CLONE config filter.look.clean 'ls -l /proc/self/fd >>~/open-$REPO; cat'")
    repository.sh("mkdir -p $CLONE/info && echo '* filter=look' >$CLONE/info/attributes")
    repository.sh(f"touch -d @1000 {folder}/README")

    repository.session(2)

    assert "locks/" not in repository.sh("cat ~/open-$REPO")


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


def test_a_setup_that_never_ends_is_ended(pod: Pod) -> None:
    repository = Repository(pod, "echo waiting; sleep 60")
    folder = repository.session(1)

    answer = json.loads(repository.hook("prompt", env=repository.impatient("setup_limit"), cwd=folder).out)

    assert "failed (exit 124): waiting." in answer["reason"]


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
    repository.sh("mv $CLONE $CLONE.partial && echo '[broken' >$CLONE.partial/config")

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
    assert repository.status() == {"ready": False, "kept": 0}
