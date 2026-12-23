"""Universal HITL contract: 14/9 fields, both backends, HMAC tamper, locked fields,
timeouts, fail-closed delegation and CLI preservation."""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Self

import pytest

from tests.test_task_review import FakeClient
from tick_proxy import cli, config, hitl
from tick_proxy.actions.registry import REGISTRY
from tick_proxy.exceptions import TickProxyError
from tick_proxy.hitl_backend import (
    ALLOWED_STATUS,
    ApprovalError,
    ApprovalRequest,
    ApprovalResponse,
    ExternalBackend,
    HitlProvider,
    LocalWebBackend,
    LockedFieldError,
    build_request,
    canonical_json,
    provider_from_env,
    rejection_response,
    sign_response,
    validate_edited_payload,
    verify_response,
)

SECRET = "test-signing-secret"
TOKEN = "test-bearer-token"

REQUEST_KEYS = {
    "request_id",
    "service",
    "action",
    "actor",
    "rationale",
    "payload",
    "original_payload",
    "display_context",
    "locked_fields",
    "review_mode",
    "risk_level",
    "expires_at",
    "created_at",
    "callback_url",
}
RESPONSE_KEYS = {
    "request_id",
    "status",
    "payload",
    "comment",
    "edited",
    "reviewer",
    "signature",
    "nonce",
    "timestamp",
}


@pytest.fixture(autouse=True)
def clean_hitl_env(monkeypatch: pytest.MonkeyPatch):
    """Keep HITL_* env vars isolated from the host for every test."""
    for key in (
        "HITL_BACKEND",
        "HITL_URL",
        "HITL_TOKEN",
        "HITL_SIGNING_SECRET",
        "HITL_TIMEOUT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("webbrowser.open", lambda url: None)
    yield


def _signed_response(request: ApprovalRequest, **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "request_id": request.request_id,
        "status": "approved",
        "payload": dict(request.original_payload),
        "comment": "looks good",
        "edited": False,
        "reviewer": "reviewer-1",
    }
    fields.update(overrides)
    response = ApprovalResponse(**fields)
    sign_response(response, SECRET)
    return response.to_dict()


class _FakeHitlCore:
    """Local HTTP stand-in for hitl-core serving POST /approvals and GET polls."""

    def __init__(
        self,
        script: list[Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
        *,
        secret: str = SECRET,
        token: str = TOKEN,
    ) -> None:
        self.script = list(script or [])
        self.secret = secret
        self.token = token
        self.posted: list[dict[str, Any]] = []
        self.auth_headers: list[str | None] = []
        self.get_calls = 0
        core = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                core.auth_headers.append(self.headers.get("Authorization"))
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path != "/approvals":
                    self._json(404, {"error": "not found"})
                    return
                core.posted.append(body)
                self._json(201, {"request_id": body["request_id"], "status": "pending"})

            def do_GET(self) -> None:
                core.auth_headers.append(self.headers.get("Authorization"))
                core.get_calls += 1
                if not self.path.startswith("/approvals/"):
                    self._json(404, {"error": "not found"})
                    return
                if core.script:
                    step = core.script.pop(0)
                    self._json(200, step(core.posted[-1] if core.posted else {}))
                else:
                    self._json(200, {"status": "pending"})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{int(self.server.server_address[1])}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _make_request(**overrides: Any) -> ApprovalRequest:
    payload = {
        "task_id": "task-1",
        "project_id": "project-1",
        "params": {"title": "Old", "meta": {"priority": 1}},
    }
    data: dict[str, Any] = {
        "service": "tick-proxy",
        "action": "task-update",
        "actor": "agent-1",
        "rationale": "Execute task-update",
        "payload": payload,
        "locked_fields": ["project_id", "task_id", "params.meta.priority"],
        "review_mode": "diff",
        "risk_level": "high",
    }
    data.update(overrides)
    return ApprovalRequest(**data)


# ── Contract shape, signing and locked fields ─────────────────────────────────


def test_contract_request_and_response_fields():
    request = _make_request()
    data = request.to_dict()
    assert set(data) == REQUEST_KEYS
    assert ApprovalRequest.from_dict(data).to_dict() == data
    assert data["original_payload"] == data["payload"]
    assert data["original_payload"] is not data["payload"]
    request.validate()

    response = ApprovalResponse(
        request_id=request.request_id, status="adjusted", payload={"title": "New"}
    )
    assert set(response.to_dict()) == RESPONSE_KEYS
    assert (
        ApprovalResponse.from_dict(response.to_dict()).to_dict() == response.to_dict()
    )
    assert response.status in ALLOWED_STATUS
    assert canonical_json({"b": 1, "a": 2}) == '{"a":2,"b":1}'
    assert rejection_response("req-12345678", "timed out").status == "rejected"


def test_hmac_sign_and_verify_tamper():
    response = ApprovalResponse(
        request_id="req-12345678", status="adjusted", payload={"title": "Edited"}
    )
    sign_response(response, SECRET)
    assert verify_response(response, SECRET)
    assert not verify_response(response, "wrong-secret")

    for field in ("comment", "status", "payload", "reviewer", "nonce", "timestamp"):
        original = getattr(response, field)
        setattr(response, field, "tampered")
        assert not verify_response(response, SECRET), field
        setattr(response, field, original)
    assert verify_response(response, SECRET)

    response.signature = ""
    assert not verify_response(response, SECRET)


def test_locked_fields_top_level_and_dotted():
    original = {"project_id": "p1", "params": {"meta": {"priority": 1}}, "title": "hi"}
    validate_edited_payload(
        original,
        {**original, "title": "edited"},
        ["project_id", "params.meta.priority"],
    )
    with pytest.raises(LockedFieldError, match="locked field modified: project_id"):
        validate_edited_payload(
            original, {**original, "project_id": "p2"}, ["project_id"]
        )
    with pytest.raises(LockedFieldError, match="params.meta.priority"):
        validate_edited_payload(
            original,
            {"project_id": "p1", "params": {"meta": {"priority": 5}}},
            ["params.meta.priority"],
        )


def test_hitl_config_defaults_and_env(monkeypatch):
    cfg = config.hitl_config()
    assert cfg.backend == "local-web"
    assert cfg.timeout == 600.0
    assert isinstance(provider_from_env(), LocalWebBackend)

    monkeypatch.setenv("HITL_BACKEND", "external")
    monkeypatch.setenv("HITL_URL", "http://approval.example")
    monkeypatch.setenv("HITL_TOKEN", TOKEN)
    monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("HITL_TIMEOUT", "12.5")
    cfg = config.hitl_config()
    assert cfg == config.HitlConfig(
        backend="external",
        url="http://approval.example",
        token=TOKEN,
        signing_secret=SECRET,
        timeout=12.5,
    )
    assert isinstance(provider_from_env(), ExternalBackend)

    monkeypatch.setenv("HITL_TIMEOUT", "not-a-number")
    assert config.hitl_config().timeout == 600.0

    monkeypatch.setenv("HITL_BACKEND", "bogus")
    with pytest.raises(TickProxyError, match="Unknown HITL_BACKEND"):
        config.hitl_config()


# ── ExternalBackend ───────────────────────────────────────────────────────────


def test_external_backend_requires_config():
    with pytest.raises(ApprovalError, match="HITL_URL"):
        ExternalBackend("", "", "")
    with pytest.raises(ApprovalError, match="HITL_TOKEN"):
        ExternalBackend("http://approval.example", "", SECRET)
    with pytest.raises(ApprovalError, match="HITL_SIGNING_SECRET"):
        ExternalBackend("http://approval.example", TOKEN, "")


def test_external_backend_round_trip():
    req = _make_request()
    edited = {**req.payload, "params": {"title": "Edited", "meta": {"priority": 1}}}
    with _FakeHitlCore(
        script=[
            lambda _: {"status": "pending"},
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="adjusted",
                    payload=edited,
                    edited=True,
                    comment="tightened title",
                ),
            },
        ]
    ) as core:
        backend = ExternalBackend(
            core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01
        )
        assert isinstance(backend, HitlProvider)
        result = backend.request_approval(req)

    assert result.status == "adjusted"
    assert result.payload == edited
    assert result.edited is True
    assert result.comment == "tightened title"
    assert verify_response(result, SECRET)
    assert len(core.posted) == 1
    assert set(core.posted[0]) == REQUEST_KEYS
    assert core.posted[0]["service"] == "tick-proxy"
    assert core.posted[0]["action"] == "task-update"
    assert core.posted[0]["locked_fields"] == [
        "project_id",
        "task_id",
        "params.meta.priority",
    ]
    assert core.auth_headers and all(h == f"Bearer {TOKEN}" for h in core.auth_headers)
    assert core.get_calls == 2


def test_external_backend_tampered_signature():
    req = _make_request()
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "approved",
                "response": {
                    **_signed_response(ApprovalRequest.from_dict(posted)),
                    "comment": "tampered after signing",
                },
            }
        ]
    ) as core:
        backend = ExternalBackend(
            core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01
        )
        with pytest.raises(ApprovalError, match="invalid HITL signature"):
            backend.request_approval(req)


def test_external_backend_missing_signature_and_wrong_request_id():
    req = _make_request()
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "approved",
                "response": {
                    **_signed_response(ApprovalRequest.from_dict(posted)),
                    "signature": "",
                },
            },
            lambda posted: {
                "status": "approved",
                "response": {
                    **_signed_response(
                        ApprovalRequest.from_dict(posted),
                        request_id="other-request-id",
                    ),
                },
            },
        ]
    ) as core:
        backend = ExternalBackend(
            core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01
        )
        with pytest.raises(ApprovalError, match="invalid HITL signature"):
            backend.request_approval(req)
        # A signature bound to another request_id cannot be replayed for this one.
        with pytest.raises(ApprovalError, match="request_id mismatch"):
            backend.request_approval(_make_request())


def test_external_backend_locked_field_enforced():
    req = _make_request()
    for path, edited in (
        ("project_id", {**req.payload, "project_id": "project-2"}),
        (
            "params.meta.priority",
            {
                **req.payload,
                "params": {"title": "Old", "meta": {"priority": 9}},
            },
        ),
    ):
        with _FakeHitlCore(
            script=[
                lambda posted, edited=edited: {
                    "status": "adjusted",
                    "response": _signed_response(
                        ApprovalRequest.from_dict(posted),
                        status="adjusted",
                        payload=edited,
                        edited=True,
                    ),
                }
            ]
        ) as core:
            backend = ExternalBackend(
                core.url, TOKEN, SECRET, timeout=2, poll_interval=0.01
            )
            with pytest.raises(
                LockedFieldError, match=f"locked field modified: {path}"
            ):
                backend.request_approval(req)


def test_external_backend_timeout():
    req = _make_request()
    with _FakeHitlCore() as core:  # always pending
        backend = ExternalBackend(
            core.url, TOKEN, SECRET, timeout=0.12, poll_interval=0.02
        )
        with pytest.raises(ApprovalError, match="approval timed out"):
            backend.request_approval(req)
    assert core.get_calls >= 2


# ── LocalWebBackend (unchanged loopback HTTPServer) ───────────────────────────


def _local_review_url(monkeypatch: pytest.MonkeyPatch, box: dict) -> None:
    def fake_print(*args, **kwargs):
        for arg in args:
            if isinstance(arg, str) and "http://127.0.0.1" in arg:
                box["url"] = arg.strip().split(" ")[-1]

    monkeypatch.setattr(hitl, "print", fake_print, raising=False)


def _submit_local(url: str, body: dict[str, Any]) -> None:
    port = url.split(":")[2].split("/")[0]
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/submit",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=2).read()


def test_local_web_backend_round_trip(monkeypatch):
    box: dict = {}
    _local_review_url(monkeypatch, box)
    req = build_request(
        "task-update",
        {"task_id": "task-1", "project_id": "project-1"},
        locked_fields=("project_id",),
        timeout=3,
    )
    backend = LocalWebBackend(timeout=3, signing_secret=SECRET)
    worker = threading.Thread(
        target=lambda: box.setdefault("done", backend.request_approval(req))
    )
    worker.start()
    deadline = time.monotonic() + 5
    while "url" not in box and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "url" in box
    assert urllib.request.urlopen(box["url"], timeout=2).status == 200

    edited = {"task_id": "task-1", "project_id": "project-1", "title": "Edited"}
    _submit_local(
        box["url"],
        {
            "id": req.request_id,
            "status": "approved",
            "payload": edited,
            "comment": "ok",
            "edited": True,
        },
    )
    worker.join(timeout=5)
    result = box["done"]
    assert isinstance(result, ApprovalResponse)
    assert result.status == "approved"
    assert result.payload == edited
    assert result.edited is True
    assert result.reviewer == "local-web"
    assert verify_response(result, SECRET)


def test_local_web_backend_locked_field_enforced(monkeypatch):
    box: dict = {}
    _local_review_url(monkeypatch, box)
    req = build_request(
        "task-delete",
        {"task_id": "task-1", "project_id": "project-1"},
        locked_fields=("project_id",),
        timeout=3,
    )
    backend = LocalWebBackend(timeout=3)
    worker = threading.Thread(
        target=lambda: box.update({"error": _capture_error(backend, req)})
    )
    worker.start()
    deadline = time.monotonic() + 5
    while "url" not in box and time.monotonic() < deadline:
        time.sleep(0.01)
    assert "url" in box
    _submit_local(
        box["url"],
        {
            "id": req.request_id,
            "status": "adjusted",
            "payload": {"task_id": "task-1", "project_id": "project-2"},
            "edited": True,
        },
    )
    worker.join(timeout=5)
    assert isinstance(box["error"], LockedFieldError)


def _capture_error(backend: LocalWebBackend, request: ApprovalRequest) -> ApprovalError:
    try:
        backend.request_approval(request)
    except ApprovalError as exc:
        return exc
    raise AssertionError("expected an ApprovalError")


# ── request_approval integration (env selection + fail closed) ────────────────


def test_request_approval_defaults_to_local_web(monkeypatch):
    assert isinstance(provider_from_env(), LocalWebBackend)
    monkeypatch.setattr(hitl, "HITL_TIMEOUT", 0.05)
    response = hitl.request_approval("raw", {"command": "STATUS"})
    assert isinstance(response, ApprovalResponse)
    assert response.status == "rejected"
    assert "timeout" in response.comment.lower()


def test_request_approval_external_via_env(monkeypatch):
    req_payload = {"task_id": "task-1", "project_id": "project-1", "priority": 3}
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "approved",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="approved",
                    payload={**req_payload, "priority": 5},
                    edited=True,
                ),
            }
        ]
    ) as core:
        monkeypatch.setenv("HITL_BACKEND", "external")
        monkeypatch.setenv("HITL_URL", core.url)
        monkeypatch.setenv("HITL_TOKEN", TOKEN)
        monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("HITL_TIMEOUT", "2")
        response = hitl.request_approval(
            "task-update",
            req_payload,
            locked_fields=("project_id", "task_id"),
            actor="agent-1",
        )

    assert response.status == "approved"
    assert response.payload["priority"] == 5
    assert response.edited is True
    assert core.posted[0]["actor"] == "agent-1"
    assert core.posted[0]["locked_fields"] == ["project_id", "task_id"]


def test_request_approval_external_task_context_enrichment(monkeypatch):
    context = {
        "original": {"title": "Old", "content": "", "desc": ""},
        "proposed": {"title": "New", "content": "", "desc": ""},
        "payload": {"task_id": "task-1", "project_id": "project-1"},
    }
    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "approved",
                "response": _signed_response(ApprovalRequest.from_dict(posted)),
            }
        ]
    ) as core:
        monkeypatch.setenv("HITL_BACKEND", "external")
        monkeypatch.setenv("HITL_URL", core.url)
        monkeypatch.setenv("HITL_TOKEN", TOKEN)
        monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("HITL_TIMEOUT", "2")
        response = hitl.request_approval(
            "task-update",
            {"task_id": "task-1", "project_id": "project-1"},
            task_context=context,
        )

    assert response.status == "approved"
    assert core.posted[0]["review_mode"] == "diff"
    assert core.posted[0]["display_context"]["task_context"] == context
    assert core.posted[0]["display_context"]["func_name"] == "task-update"


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            lambda posted: {
                "status": "approved",
                "response": {
                    **_signed_response(ApprovalRequest.from_dict(posted)),
                    "comment": "tampered",
                },
            },
            "signature",
        ),
        (
            lambda posted: {
                "status": "adjusted",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="adjusted",
                    payload={**posted["payload"], "project_id": "project-2"},
                    edited=True,
                ),
            },
            "locked field",
        ),
    ],
)
def test_request_approval_external_fails_closed_on_tamper_or_lock(
    monkeypatch, script: Callable, expected: str
):
    payload = {"task_id": "task-1", "project_id": "project-1"}
    with _FakeHitlCore(script=[script]) as core:
        monkeypatch.setenv("HITL_BACKEND", "external")
        monkeypatch.setenv("HITL_URL", core.url)
        monkeypatch.setenv("HITL_TOKEN", TOKEN)
        monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("HITL_TIMEOUT", "2")
        response = hitl.request_approval(
            "task-delete", payload, locked_fields=("project_id",)
        )
    assert response.status == "rejected"
    assert expected in response.comment.lower()


def test_request_approval_external_timeout_fails_closed(monkeypatch):
    with _FakeHitlCore() as core:  # always pending
        monkeypatch.setenv("HITL_BACKEND", "external")
        monkeypatch.setenv("HITL_URL", core.url)
        monkeypatch.setenv("HITL_TOKEN", TOKEN)
        monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("HITL_TIMEOUT", "0.12")
        response = hitl.request_approval("raw", {"command": "STATUS"})
    assert response.status == "rejected"
    assert "timed out" in response.comment.lower()


def test_request_approval_invalid_backend_fails_closed(monkeypatch):
    monkeypatch.setenv("HITL_BACKEND", "unknown")
    response = hitl.request_approval("raw", {"command": "STATUS"})
    assert response.status == "rejected"
    assert "Unknown HITL_BACKEND" in response.comment


def test_request_approval_accepts_explicit_provider():
    req_payload = {"project_id": "project-1"}

    class _StubProvider:
        def request_approval(self, request: ApprovalRequest) -> ApprovalResponse:
            assert request.locked_fields == ["project_id"]
            return ApprovalResponse(
                request_id=request.request_id,
                status="approved",
                payload=request.payload,
            )

    response = hitl.request_approval(
        "project-delete",
        req_payload,
        locked_fields=("project_id",),
        provider=_StubProvider(),
    )
    assert response.status == "approved"


# ── CLI identity-field lock & task-context read-back verification ─────────────


def test_cli_passes_preflight_identity_fields_as_locked_fields(monkeypatch, tmp_path):
    """The CLI locks @require_preflight identity_fields across the HITL boundary."""
    captured: dict[str, Any] = {}

    class _FakePreflightClient:
        def v1_get(self, _path: str) -> dict:
            return {"id": "task-1", "projectId": "project-1"}

        def close(self) -> None:
            return None

    client = _FakePreflightClient()
    monkeypatch.setattr(cli, "ensure_env", lambda require_v2=False: None)
    monkeypatch.setattr(cli, "TickClient", lambda: client)
    monkeypatch.setattr(cli, "AUTOSAVE_DIR", tmp_path)

    def fake_request_approval(action: str, payload: dict, **kwargs: Any):
        captured.update(kwargs)
        captured["action"] = action
        return ApprovalResponse(
            request_id="req-12345678",
            status="approved",
            payload={**payload, "task_id": "task-2"},
            comment="approved",
        )

    monkeypatch.setattr(cli, "request_approval", fake_request_approval)
    with pytest.raises(SystemExit) as exc:
        cli._execute(
            REGISTRY["task-delete"],
            '{"task_id":"task-1","project_id":"project-1"}',
            None,
            "json",
        )
    assert exc.value.code == 1
    assert tuple(captured["locked_fields"]) == ("project_id", "task_id")
    assert captured["rationale"] == "Execute task-delete"


def test_cli_task_review_external_enrichment_and_readback(
    monkeypatch, tmp_path, capsys
):
    """Task display enrichment, diff mode and post-write read-back survive delegation."""
    client = FakeClient({"title": "Old", "content": "Old body", "desc": ""})
    monkeypatch.setattr(cli, "ensure_env", lambda require_v2=False: None)
    monkeypatch.setattr(cli, "TickClient", lambda: client)
    monkeypatch.setattr(cli, "AUTOSAVE_DIR", tmp_path)

    with _FakeHitlCore(
        script=[
            lambda posted: {
                "status": "approved",
                "response": _signed_response(
                    ApprovalRequest.from_dict(posted),
                    status="approved",
                    payload={
                        "title": "Final",
                        "content": "Human body",
                        "desc": "",
                    },
                ),
            }
        ]
    ) as core:
        monkeypatch.setenv("HITL_BACKEND", "external")
        monkeypatch.setenv("HITL_URL", core.url)
        monkeypatch.setenv("HITL_TOKEN", TOKEN)
        monkeypatch.setenv("HITL_SIGNING_SECRET", SECRET)
        monkeypatch.setenv("HITL_TIMEOUT", "2")
        cli._execute(
            REGISTRY["task-update"],
            json.dumps(
                {
                    "task_id": "task-1",
                    "project_id": "project-1",
                    "title_ops": [
                        {
                            "op": "replace",
                            "old_str": "Old",
                            "old_lines": [1],
                            "new_str": "New",
                        }
                    ],
                    "content_ops": [
                        {
                            "op": "replace",
                            "old_str": "Old body",
                            "old_lines": [1],
                            "new_str": "Agent body",
                        }
                    ],
                }
            ),
            None,
            "json",
        )

    posted = core.posted[0]
    assert posted["review_mode"] == "diff"
    assert "task_context" in posted["display_context"]
    assert posted["display_context"]["task_context"]["proposed"]["title"] == "New"
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["meta"]["status"] == "approved"
    assert envelope["data"]["verification"]["ok"] is True
    assert envelope["data"]["title"] == "Final"
    assert "+Final" in envelope["data"]["diff"]["title_diff"]
