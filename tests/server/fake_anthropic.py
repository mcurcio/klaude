"""A stand-in for the part of Anthropic's API that `claude remote-control` uses, for tests with the real CLI.

    python fake_anthropic.py <port> <certificate.pem> <key.pem>

Standard library only: it runs with the API image's Python, in a container without a network. It listens on loopback
as an HTTPS proxy: the CLI is told to use it (HTTPS_PROXY) and to trust the certificate. It answers as
api.anthropic.com itself, and nothing is ever forwarded. The protocol is undocumented and copied from what the pinned
CLI sends, so a Claude Code bump can break this: that is the early warning.

The model is scripted by the user's message: RUN[<command>]RUN makes Claude run it with its Bash tool, and
AGENT{<message>}AGENT gives that message to a subagent in a worktree of its own.

The test drives it with plain HTTP on the same port (tests/server/real_cli.py):
    GET  /test/environments     {"<environment id>": "<directory>"}: the servers that registered
    GET  /test/sessions         {"<session>": {"environment", "title"}}
    POST /test/start            {"directory"}: someone starts a session there -> its id
    POST /test/return           {"session"}: the session is handed to its server again
    POST /test/say              {"session", "text"}: a message for it
    GET  /test/model            every request the model got, as text: the new content since the model last spoke
    GET  /test/events           everything the CLI posted, one string per request: "<path> <body>"
"""

from __future__ import annotations

import base64
import json
import re
import socket
import ssl
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from io import BufferedReader
    from socket import SocketIO

type Json = dict[str, Any]

HOST = "api.anthropic.com"
ACCOUNT = "11111111-1111-1111-1111-111111111111"
ORGANIZATION = "22222222-2222-2222-2222-222222222222"
CREATED = "2026-01-01T00:00:00Z"
# Remote Control is behind a feature flag.
FLAGS = {"tengu_ccr_bridge": True}
REPLY = "The scripted reply."


@dataclass
class Session:
    environment: str
    title: str | None
    messages: list[Json] = field(default_factory=list)


class Service:
    """What the API remembers. Every method takes the lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = 0
        self.environments: dict[str, str] = {}
        self.sessions: dict[str, Session] = {}
        self._work: dict[str, list[Json]] = {}
        self.model_requests: list[str] = []
        self.events: list[str] = []

    def number(self) -> str:
        with self._lock:
            self._count += 1
            return f"{self._count:026d}"

    def register(self, directory: str, known: str | None) -> str:
        """The environment of the server in this directory: the same one after its restart."""
        number = self.number()
        with self._lock:
            same = [e for e, d in self.environments.items() if d == directory]
            environment = known or (same[0] if same else f"env_{number}")
            self.environments[environment] = directory
            self._work.setdefault(environment, [])
            return environment

    def start(self, environment: str, title: str | None = None) -> str:
        session = self.number()
        with self._lock:
            self.sessions[session] = Session(environment, title)
        self.hand_out(session)
        return session

    def hand_out(self, session: str) -> None:
        """Queue the session as work for its server."""
        secret = {
            "version": 1,
            "session_ingress_token": "made-up",
            "api_base_url": f"https://{HOST}",
            "sources": [],
            "auth": [],
            "use_code_sessions": True,
        }
        number = self.number()
        with self._lock:
            environment = self.sessions[session].environment
            self._work[environment].append(
                {
                    "id": f"work_{number}",
                    "type": "work",
                    "environment_id": environment,
                    "state": "pending",
                    "data": {"type": "session", "id": f"session_{session}"},
                    "secret": base64.urlsafe_b64encode(json.dumps(secret).encode()).decode().rstrip("="),
                    "created_at": CREATED,
                }
            )

    def next_work(self, environment: str) -> Json | None:
        with self._lock:
            waiting = self._work.get(environment)
            return waiting.pop(0) if waiting else None

    def say(self, session: str, text: str) -> None:
        identity = str(uuid.uuid4())
        with self._lock:
            self.sessions[session].messages.append(
                {
                    "event_id": identity,
                    "sequence_num": 1,
                    "event_type": "user",
                    "source": "client",
                    "payload": {
                        "type": "user",
                        "uuid": identity,
                        "session_id": f"session_{session}",
                        "parent_tool_use_id": None,
                        "message": {"role": "user", "content": text},
                    },
                    "created_at": CREATED,
                }
            )


def driven(service: Service, path: str, body: Json) -> object:  # noqa: PLR0911 - one answer per call
    match path.removeprefix("/test/"):
        case "environments":
            return service.environments
        case "sessions":
            return {s: {"environment": v.environment, "title": v.title} for s, v in service.sessions.items()}
        case "start":
            (environment,) = [e for e, d in service.environments.items() if d == body["directory"]]
            return service.start(environment, "A secret title")
        case "return":
            service.hand_out(body["session"])
            return None
        case "say":
            service.say(body["session"], body["text"])
            return None
        case "model":
            return service.model_requests
        case "events":
            return service.events
        case _:
            raise ValueError(path)


NOT_FOUND = {"type": "error", "error": {"type": "not_found_error", "message": "not here"}}


def answer(  # noqa: PLR0911, PLR0912 - one branch per endpoint
    service: Service, method: str, path: str, body: Json
) -> tuple[int, object]:
    """The API's answer to everything but the model and the event streams."""
    part = path.split("/")
    if path == "/v1/environments/bridge":
        environment = service.register(body["directory"], body.get("environment_id"))
        return 200, {
            "environment_id": environment,
            "environment_secret": "made-up",
            "environment_secret_expires_in": 86400,
        }
    if path.endswith("/work/poll"):
        time.sleep(0.2)
        return 200, service.next_work(part[3])
    if path.endswith("/bridge/reconnect"):
        session = body["session_id"].split("_", 1)[1]
        if session not in service.sessions:
            return 404, NOT_FOUND
        service.hand_out(session)
        return 200, {}
    if path in ("/v1/sessions", "/v1/code/sessions") and method == "POST":
        environment = body.get("environment_id") or body.get("bridge", {}).get("environment_id")
        session = service.start(environment, body.get("title"))
        return 200, describe(service, f"{'session' if path == '/v1/sessions' else 'cse'}_{session}")
    if named := re.fullmatch(r"/v1/(?:code/)?sessions/((?:session|cse)_(\d+))", path):
        if named[2] not in service.sessions:
            return 404, NOT_FOUND
        if method == "PATCH" and "title" in body:
            service.sessions[named[2]].title = body["title"]
        return 200, describe(service, named[1])
    if "heartbeat" in path:
        return 200, {"lease_extended": True, "state": "active"}
    if "/worker/register" in path or path.endswith("/bridge"):
        return 200, {
            "worker_epoch": 1,
            "worker_jwt": "made-up",
            "expires_in": 3600,
            "api_base_url": f"https://{HOST}",
        }
    if path == "/api/oauth/profile":
        return 200, {
            "account": {"uuid": ACCOUNT, "email": "a@example.com", "display_name": "A", "has_claude_max": True},
            "organization": {
                "uuid": ORGANIZATION,
                "organization_type": "claude_max",
                "rate_limit_tier": "default",
            },
        }
    if "/api/eval/" in path or "features" in path:
        features = {k: {"defaultValue": v, "value": v, "on": v} for k, v in FLAGS.items()}
        return 200, {"features": features}
    if "policy_limits" in path:
        return 200, {"restrictions": {}}
    if path.endswith("/internal-events") and method == "GET":
        return 200, {"data": [], "events": [], "next_cursor": None, "has_more": False}
    if path.startswith("/v1/environments") or path.endswith("/archive") or "/worker" in path:
        return 200, {}
    return 404, NOT_FOUND


def describe(service: Service, identity: str) -> Json:
    session = service.sessions[identity.split("_", 1)[1]]
    view: Json = {
        "id": identity,
        "environment_id": session.environment,
        "title": session.title,
        "status": "active",
        "created_at": CREATED,
        "tags": [],
    }
    return {**view, "session": view}


def model(service: Service, request: Json) -> bytes:
    """The scripted model's turn, as the Messages API streams it."""
    messages: list[Json] = request.get("messages", [])
    spoke = max((i for i, m in enumerate(messages) if m["role"] == "assistant"), default=-1)
    blocks: list[Json] = []
    for message in messages[spoke + 1 :]:
        content = message["content"]
        blocks += content if isinstance(content, list) else [{"type": "text", "text": content}]
    service.model_requests.append(json.dumps(blocks))

    said = "\n".join(block["text"] for block in blocks if block.get("type") == "text")
    tools = {tool.get("name") for tool in request.get("tools", [])}
    calls: list[tuple[str, Json]] = []
    if tools and not any(block.get("type") == "tool_result" for block in blocks):
        for task in re.findall(r"AGENT\{(.*?)\}AGENT", said, re.DOTALL):
            agent = {
                "description": "a job",
                "prompt": task,
                "subagent_type": "general-purpose",
                "isolation": "worktree",
            }
            calls.append(("Agent", agent))
        if not calls:
            for command in re.findall(r"RUN\[(.*?)\]RUN", said, re.DOTALL):
                calls.append(("Bash", {"command": command, "description": "a command"}))

    stream: list[Json] = [
        {
            "type": "message_start",
            "message": {
                "id": f"msg_{service.number()}",
                "type": "message",
                "role": "assistant",
                "model": request.get("model"),
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        }
    ]
    text = {"type": "text", "text": ""}
    contents: list[tuple[Json, Json]] = [(text, {"type": "text_delta", "text": REPLY})]
    for name, arguments in calls:
        use = {"type": "tool_use", "id": f"toolu_{service.number()}", "name": name, "input": {}}
        contents.append((use, {"type": "input_json_delta", "partial_json": json.dumps(arguments)}))
    for index, (block, delta) in enumerate(contents):
        stream += [
            {"type": "content_block_start", "index": index, "content_block": block},
            {"type": "content_block_delta", "index": index, "delta": delta},
            {"type": "content_block_stop", "index": index},
        ]
    reason = "tool_use" if calls else "end_turn"
    stream += [
        {
            "type": "message_delta",
            "delta": {"stop_reason": reason, "stop_sequence": None},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ]
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in stream).encode()


def read_request(reader: BufferedReader | SocketIO) -> tuple[str, str, Json] | None:
    """The next request's method, path and JSON body; None at the end of the connection."""
    start = reader.readline().decode("latin1").split()
    if not start:
        return None
    headers: Json = {}
    while line := reader.readline().decode("latin1").strip():
        name, value = line.split(":", 1)
        headers[name.lower()] = value.strip()
    if "chunked" in headers.get("transfer-encoding", ""):
        raw = b""
        while size := int(reader.readline().split(b";")[0], 16):
            raw += reader.read(size)
            reader.readline()
        reader.readline()
    else:
        raw = reader.read(int(headers.get("content-length", 0)))
    try:
        body = json.loads(raw) if raw else {}
    except ValueError:
        body = {}
    return start[0], start[1].partition("?")[0], body if isinstance(body, dict) else {"list": body}


def send(connection: socket.socket, status: int, body: bytes, kind: str = "application/json") -> None:
    head = f"HTTP/1.1 {status} X\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\n\r\n"
    connection.sendall(head.encode() + body)


def stream_messages(service: Service, connection: socket.socket, path: str) -> None:
    """The session's messages as server-sent events, until the CLI hangs up. Each is sent on every new connection."""
    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n:ok\n\n")
    named = re.search(r"_(\d{20,})", path)
    sent = 0
    while True:
        messages = service.sessions[named[1]].messages if named else []
        for event in messages[sent:]:
            sent += 1
            connection.sendall(f"event: client_event\nid: {sent}\ndata: {json.dumps(event)}\n\n".encode())
        connection.sendall(b":still here\n\n")
        time.sleep(0.2)


def serve_api(service: Service, connection: ssl.SSLSocket) -> None:
    reader = connection.makefile("rb")
    while request := read_request(reader):
        method, path, body = request
        if path == "/v1/messages":
            send(connection, 200, model(service, body), "text/event-stream")
        elif path.endswith("/stream"):
            stream_messages(service, connection, path)
        else:
            if method != "GET" and not path.endswith("/work/poll"):
                service.events.append(f"{path} {json.dumps(body)}")
            status, result = answer(service, method, path, body)
            send(connection, status, json.dumps(result).encode())


def handle(service: Service, context: ssl.SSLContext, connection: socket.socket) -> None:
    try:
        with connection:
            request = read_request(connection.makefile("rb", buffering=0))
            if request is None:
                return
            method, target, body = request
            if method != "CONNECT":
                send(connection, 200, json.dumps(driven(service, target, body)).encode())
            elif target == f"{HOST}:443":
                connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                with context.wrap_socket(connection, server_side=True) as secured:
                    serve_api(service, secured)
            else:
                send(connection, 403, b"")
    except (OSError, ssl.SSLError):
        pass  # the CLI hung up


def main() -> None:
    port, certificate, key = sys.argv[1:]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    service = Service()
    with socket.create_server(("127.0.0.1", int(port)), backlog=128) as listener:
        print("listening", flush=True)
        while True:
            connection, _ = listener.accept()
            threading.Thread(target=handle, args=(service, context, connection), daemon=True).start()


if __name__ == "__main__":
    main()
