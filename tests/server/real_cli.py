"""The real Claude Code in the server image, laid out as in the pod, against fake_anthropic.py.

The fake API's container has no network at all, and the server container joins it: nothing can reach the internet, and
the sign-in is made up."""

from __future__ import annotations

import json
import re
import subprocess
import uuid
from typing import TYPE_CHECKING, Any, cast

from tests.server.conftest import CLAUDE_DIR, CONFIG_DIR, HOME, PodVolumes, run, wait_until

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

PORT = 18999
NAME = "example-name"
TOKEN = "made-up-token-5f2c"  # noqa: S105 - made up, and looked for in the log
LOGIN = {
    "claudeAiOauth": {
        "accessToken": TOKEN,
        "refreshToken": TOKEN,
        "expiresAt": 4102444800000,  # 2100: never refreshed
        "scopes": ["user:inference", "user:profile", "user:sessions:claude_code", "user:mcp_servers"],
        "subscriptionType": "max",
    }
}
ACCOUNT = {
    "hasCompletedOnboarding": True,
    "oauthAccount": {
        "accountUuid": "11111111-1111-1111-1111-111111111111",
        "organizationUuid": "22222222-2222-2222-2222-222222222222",
        "emailAddress": "a@example.com",
    },
}
MIN_FREE_SPACE = "32Mi"
# So that the scripted model's tool calls need no one's approval.
SETTINGS = {"permissions": {"allow": ["Agent", "Bash"]}}
# Asks the fake, from inside its container. argv: path, then a JSON body for a POST.
CALL = f"""
import sys, urllib.request
body = sys.argv[2].encode() if len(sys.argv) > 2 else None
opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
sys.stdout.write(opener.open("http://127.0.0.1:{PORT}/test/" + sys.argv[1], body, 30).read().decode())
"""
# An origin with one commit, and a clone of it to push more from.
ORIGIN = """
git init -q --bare -b main "$HOME/origins/$1.git"
git clone -q "$HOME/origins/$1.git" "$HOME/elsewhere/$1" 2>/dev/null
cd "$HOME/elsewhere/$1"
echo one >README && echo node_modules >.gitignore && git add . && git commit -qm one && git push -q origin HEAD:main
"""


def docker(*arguments: str, timeout: int = 60) -> str:
    """`docker <arguments>`; its stdout. Fails the test when it fails."""
    result = subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=timeout, check=False)
    assert result.returncode == 0, f"docker {arguments[0]}: {result.stdout}{result.stderr}"
    return result.stdout


def make_certificates(directory: Path) -> None:
    """A throwaway certificate authority (ca.pem) and the fake API's certificate (api.pem, api.key)."""
    (directory / "names").write_text("subjectAltName=DNS:api.anthropic.com\n")
    for command in (
        "req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=klaude-test-ca -keyout ca.key -out ca.pem",
        "req -newkey rsa:2048 -nodes -subj /CN=api.anthropic.com -keyout api.key -out api.csr",
        "x509 -req -days 2 -in api.csr -CA ca.pem -CAkey ca.key -CAcreateserial -extfile names -out api.pem",
    ):
        subprocess.run(["openssl", *command.split()], cwd=directory, capture_output=True, check=True, timeout=60)
    # Read by the containers' user, whoever runs the test.
    directory.chmod(0o755)
    for file in directory.iterdir():
        file.chmod(0o644)


class RealCli:
    """The pod with a signed-in home, and one server per repository (repository name -> setup script)."""

    def __init__(  # noqa: PLR0913 - what a pod is made of
        self,
        server_image: str,
        api_image: str,
        claude_dir: Path,
        certificates: Path,
        repositories: Mapping[str, str],
        *,
        workspace_size: str = "",
    ) -> None:
        unique = uuid.uuid4().hex[:12]
        self.api = f"klaude-test-api-{unique}"
        self.server = f"klaude-test-server-{unique}"
        self.volumes = PodVolumes(server_image, workspace_size=workspace_size)
        self.repositories = [
            {"name": name, "url": f"file://{HOME}/origins/{name}.git", "setup": setup}
            for name, setup in repositories.items()
        ]
        identity = {
            f"GIT_{who}_{what}": "a@example.com" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")
        }
        files = {".credentials.json": LOGIN, ".claude.json": ACCOUNT, "settings.json": SETTINGS}
        home = "".join(f"printf %s '{json.dumps(content)}' >{CONFIG_DIR}/{name}\n" for name, content in files.items())
        origins = "".join(f"( set -- {name}\n{ORIGIN})\n" for name in repositories)
        prepared = run(
            server_image,
            *("sh", "-ec", home + origins),
            env=identity,
            volumes={},
            extra=self.volumes.server_options(),
        )
        assert prepared.returncode == 0, prepared.stderr

        script = f"{__file__.rpartition('/')[0]}/fake_anthropic.py"
        docker(
            *("run", "-d", "--name", self.api, "--network", "none"),
            *("-v", f"{script}:/fake.py:ro", "-v", f"{certificates}:/certificates:ro", "--entrypoint", "python"),
            *(api_image, "-I", "/fake.py", str(PORT), "/certificates/api.pem", "/certificates/api.key"),
        )
        assert wait_until(lambda: True if "listening" in docker("logs", self.api) else None, 20)
        environment = {
            **identity,
            "HTTPS_PROXY": f"http://127.0.0.1:{PORT}",
            "NODE_EXTRA_CA_CERTS": "/certificates/ca.pem",
            "KLAUDE_NAME": NAME,
            "KLAUDE_REPOSITORIES": json.dumps(self.repositories),
            "KLAUDE_SESSIONS_PER_REPOSITORY": "4",
            "KLAUDE_MIN_FREE_SPACE": MIN_FREE_SPACE,
        }
        docker(
            *("run", "-d", "--name", self.server, "--network", f"container:{self.api}"),
            *self.volumes.server_options(),
            *("-v", f"{claude_dir}:{CLAUDE_DIR}:ro", "-v", f"{certificates}/ca.pem:/certificates/ca.pem:ro"),
            *(option for name, value in environment.items() for option in ("-e", f"{name}={value}")),
            server_image,
        )

    def remove(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.server, self.api], capture_output=True, check=False)
        self.volumes.remove()

    def sh(self, script: str) -> str:
        """Runs script in the server container; its stdout."""
        return docker("exec", self.server, "bash", "-ec", script)

    def log(self) -> str:
        result = subprocess.run(["docker", "logs", self.server], capture_output=True, text=True, check=True)
        return result.stdout + result.stderr

    def call(self, path: str, **body: str) -> Any:
        posted = [json.dumps(body)] if body else []
        return json.loads(docker("exec", self.api, "python", "-I", "-c", CALL, path, *posted))

    def until[T](self, probe: Callable[[], T | None], timeout: float = 40) -> T:
        """What probe returns once that is neither None nor false; fails the test with the log after the timeout."""
        value = wait_until(lambda: probe() or None, timeout)
        assert value is not None, f"log:\n{self.log()}\nmodel:\n" + "\n".join(self.model()[-5:])
        return value

    def served(self) -> None:
        """Waits until every repository's server has registered."""
        folders = {f"{HOME}/workspace/{repository['name']}" for repository in self.repositories}
        self.until(lambda: folders <= set(self.call("environments").values()))

    def model(self) -> list[str]:
        return cast("list[str]", self.call("model"))

    def start_session(self, repository: str, outcome: str = "started") -> str:
        """Someone starts a session in the app; its folder, relative to the home, is this repository's `folder(...)`."""
        session = str(self.call("start", directory=f"{HOME}/workspace/{repository}"))
        logged = f"{repository}: session {session} {outcome}"
        self.until(lambda: logged in self.log())
        return session

    def refusal(self, repository: str) -> str:
        """Someone starts a session that cannot have its folder, and writes to it: the answer, as the app gets it. The
        message never reaches the model."""
        session = self.start_session(repository, "refused")
        mark = uuid.uuid4().hex
        self.call("say", session=session, text=f"RUN[echo {mark}]RUN")
        # As JSON text, from the hook's answer to the end of its string.
        answer = re.compile(r'klaude: could not (?:[^"\\]|\\.)*|klaude: [\d.]+\w* free on (?:[^"\\]|\\.)*')
        found = self.until(
            lambda: next(
                (m[0] for e in self.call("events") if f"session_{session}" in e and (m := answer.search(e))), None
            )
        )
        assert not any(mark in text for text in self.model())
        return found

    def sessions(self, repository: str) -> set[str]:
        """Every session of this repository's server, as the API has them."""
        (environment,) = [e for e, d in self.call("environments").items() if d == f"{HOME}/workspace/{repository}"]
        return {s for s, v in self.call("sessions").items() if v["environment"] == environment}

    def folder(self, repository: str, session: str) -> str:
        return f"{HOME}/workspace/{repository}/session_{session}/{repository}"

    def ask(self, session: str, command: str) -> str:
        """Has Claude run command with its Bash tool; the first request that carries its result, as JSON text. The
        result is known by the end mark the command prints."""
        mark = uuid.uuid4().hex
        self.call("say", session=session, text=f"RUN[{command}\necho {mark[:16]}-''{mark[16:]}]RUN")
        done = f"{mark[:16]}-{mark[16:]}"
        return self.until(lambda: next((text for text in self.model() if done in text), None))
