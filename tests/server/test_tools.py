"""The sessions' tools in the server image, as the pod runs it: the sessions' user, a read-only root, the chart's
volumes. tests/server/smoke.sh checks that each tool is there; test_tracer.py runs some from the real Claude Code."""

from collections.abc import Iterator

import pytest

from tests.server.conftest import HOME
from tests.server.test_checkout import Pod, Repository

pytestmark = pytest.mark.docker

# A Node release that is not the image's.
OTHER_NODE = "24"
# A command-line tool in a folder of its own, as npm installs it.
PACKAGE = """mkdir -p ~/example && cd ~/example
echo '{"name": "example", "version": "1.0.0", "bin": "example.js"}' >package.json
printf '#!/usr/bin/env node\\nconsole.log("it ran")\\n' >example.js
"""


class Session:
    """Runs commands as Claude Code's Bash tool does: each in a shell of its own in the session's current folder, after
    CLAUDE_ENV_FILE."""

    def __init__(self, pod: Pod) -> None:
        self.pod = pod

    def bash(self, command: str, folder: str = "~") -> str:
        result = self.pod.exec(f'set +e\ncd {folder}\n. "$CLAUDE_ENV_FILE"\n{command}', "")
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout.strip()


@pytest.fixture
def session(server_image: str) -> Iterator[Session]:
    pod = Pod(server_image)
    yield Session(pod)
    pod.remove()


@pytest.mark.network
def test_an_installed_node_applies_where_nvmrc_names_it(session: Session) -> None:
    image_node = session.bash("node -v")
    session.bash(f"mkdir -p ~/app/src ~/other && echo {OTHER_NODE} >~/app/.nvmrc")
    assert session.bash("node -v", "~/app") == image_node

    session.bash("nvm install", "~/app")

    assert session.bash("node -v", "~/app/src").startswith(f"v{OTHER_NODE}.")
    assert session.bash("command -v npm", "~/app").startswith(f"{HOME}/.nvm/versions/node/v{OTHER_NODE}.")
    # The first version installed is not the default of every other folder.
    assert session.bash("node -v", "~/other") == image_node


@pytest.mark.network
def test_uv_installs_python_in_the_home(session: Session) -> None:
    session.bash("uv python install 3.12")

    assert session.bash("uv run --no-project --python 3.12 python -c 'import sys; print(sys.prefix)'").startswith(HOME)


def test_npm_installs_commands_in_the_home(session: Session) -> None:
    session.bash(f"{PACKAGE}npm install -g .")

    assert session.bash("command -v example; example") == f"{HOME}/.local/bin/example\nit ran"


def test_nothing_a_tool_writes_is_on_the_sign_ins_volume(session: Session) -> None:
    session.bash(f"{PACKAGE}npm install -g . && uv venv -q ~/venv && gh config set prompt disabled && bd version")

    assert session.bash("find ~/.claude -type f") == ""


@pytest.mark.network
def test_a_setup_script_can_install_the_node_of_the_repository(session: Session) -> None:
    repository = Repository(session.pod, "nvm install && node -v >~/seen-$REPO\nnode -v >>~/seen-$REPO")
    repository.sh(
        f"cd ~/elsewhere/$REPO && echo {OTHER_NODE} >.nvmrc"
        " && git add . && git commit -qm nvmrc && git push -q origin HEAD:main"
    )

    result = repository.hook("prompt", cwd=repository.session(1))

    assert (result.status, result.out) == (0, ""), result.err
    first, second = repository.sh("cat ~/seen-$REPO").split()
    assert first == second
    assert first.startswith(f"v{OTHER_NODE}.")


def test_a_repository_with_large_files_is_checked_out_whole(session: Session) -> None:
    repository = Repository(session.pod)
    repository.sh(
        "cd ~/elsewhere/$REPO && echo '*.bin filter=lfs diff=lfs merge=lfs -text' >.gitattributes"
        " && echo whole >large.bin && git add . && git commit -qm large && git push -q origin HEAD:main 2>/dev/null"
    )
    assert repository.sh("git -C ~/elsewhere/$REPO show HEAD:large.bin").startswith("version https://git-lfs.")

    folder = repository.session(1)

    assert repository.sh(f"cat {folder}/large.bin; git -C {folder} status --porcelain") == "whole\n"
