"""
Human-in-the-Loop web UI for tick-proxy.

Ported from `tg-proxy`. Launches a local web server on an OS-assigned free port
(see `_find_free_port()`) showing the action payload for review. The user can
edit the payload, add a comment, then approve or reject. The chosen port is
printed with the review URL on every invocation, so it is never guessed.

A fixed port is deliberately NOT used: two concurrent `tick-proxy do`
invocations would collide on it and the second HITL server would fail to bind.
Binding to port 0 lets the kernel hand out a guaranteed-free port instead.

100% Web UI — no TUI fallback. If no browser, the URL is printed for SSH access.
"""

import json
import logging
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar

from . import config
from .exceptions import TickProxyError
from .hitl_backend import (
    ApprovalError,
    ApprovalRequest,
    ApprovalResponse,
    HitlProvider,
    build_request,
    provider_from_env,
    rejection_response,
    validate_edited_payload,
)

logger = logging.getLogger(__name__)

HITL_TIMEOUT: int | None = 600  # seconds (None = wait forever)

TEMPLATES_DIR = Path(__file__).parent / "templates"
TEMPLATE_PATH = TEMPLATES_DIR / "hitl.html"
TASK_TEMPLATE_PATH = TEMPLATES_DIR / "task.html"
STYLESHEET_PATH = TEMPLATES_DIR / "hitl.css"


class HITLResponse:
    """The outcome of one HITL review.

    Attributes:
        status (str): "approved" or "rejected".
        payload (Any): The payload as (possibly) edited by the reviewer.
        comment (str): Free-text reviewer comment.
        edited (bool): True when the reviewer changed the payload.

    Examples:
        >>> HITLResponse("approved", {"title": "x"}).status
        'approved'
        >>> HITLResponse("rejected", None, "too risky").comment
        'too risky'
    """

    def __init__(
        self,
        status: str,
        payload: Any = None,
        comment: str = "",
        edited: bool = False,
    ) -> None:
        self.status = status
        self.payload = payload
        self.comment = comment
        self.edited = edited


class HITLServer(BaseHTTPRequestHandler):
    """Single-request HTTP handler serving the review page and its submission."""

    active_requests: ClassVar[dict[str, dict[str, Any]]] = {}

    def log_message(self, format: str, *args: Any) -> None:
        """Silence the default stderr access log (stdout must stay pure JSON).

        Args:
            format (str): Unused format string.
            *args (Any): Unused arguments.

        Returns:
            None

        Examples:
            >>> HITLServer.log_message(None, "%s", "x") is None   # doctest: +SKIP
            True
            >>> # no output is ever produced
        """
        return

    def do_GET(self) -> None:
        """Serve the review page for `/review?id=<uuid>`.

        Returns:
            None

        Examples:
            >>> # GET /review?id=<known>  → 200 with the HTML form
            >>> # GET /review?id=<unknown> → 404
        """
        if self.path == "/assets/hitl.css":
            self.send_response(200)
            self.send_header("Content-type", "text/css; charset=utf-8")
            self.end_headers()
            self.wfile.write(STYLESHEET_PATH.read_bytes())
            return
        if self.path.startswith("/review"):
            query = self.path.split("?")[-1]
            req_id = query.split("id=")[-1] if "id=" in query else ""
            if req_id not in self.active_requests:
                self.send_error(404, "Review request not found.")
                return
            req = self.active_requests[req_id]
            self.send_response(200)
            self.send_header("Content-type", "text/html")
            self.end_headers()
            self.wfile.write(self._render(req_id, req).encode("utf-8"))
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        """Collect the reviewer's decision on `/submit` and unblock the caller.

        Returns:
            None

        Examples:
            >>> # POST /submit {"id": …, "status": "approved"} → {"ok": true}
            >>> # POST /submit with unknown id → 404
        """
        if self.path != "/submit":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", 0))
        post = json.loads(self.rfile.read(length).decode("utf-8"))
        req_id = post.get("id", "")
        if req_id not in self.active_requests:
            self.send_error(404)
            return
        req = self.active_requests[req_id]
        payload_raw = post.get("payload")
        if isinstance(payload_raw, str):
            try:
                payload = json.loads(payload_raw)
            except (json.JSONDecodeError, ValueError):
                payload = payload_raw
        else:
            payload = payload_raw if payload_raw is not None else req.get("payload")
        if req.get("task_context") is not None and not isinstance(payload, dict):
            self.send_error(400, "A task review must submit a JSON object.")
            return
        req["result"] = HITLResponse(
            post.get("status", "rejected"),
            payload,
            post.get("comment", ""),
            bool(post.get("edited", False)),
        )
        req["event"].set()
        self.send_response(200)
        self.send_header("Content-type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True}).encode("utf-8"))

    def _render(self, req_id: str, req: dict) -> str:
        """Fill the HTML template with the payload under review.

        Args:
            req_id (str): The review request uuid.
            req (dict): The in-flight request context.

        Returns:
            str: The rendered HTML page.

        Examples:
            >>> # returns the form pre-filled with the pretty-printed payload
            >>> # returns an explicit error page when the template file is missing
        """
        try:
            payload_display = json.dumps(req["payload"], indent=2, default=str)
            payload_safe = (
                json.dumps(req["payload"], default=str)
                .replace("\\", "\\\\")
                .replace("'", "\\'")
            )
        except (TypeError, ValueError):
            safe = str(req.get("payload", {}))
            payload_display = safe
            payload_safe = safe[:100]
        try:
            template_path = (
                TASK_TEMPLATE_PATH
                if req.get("task_context") is not None
                else TEMPLATE_PATH
            )
            html = template_path.read_text()
        except FileNotFoundError:
            return f"<html><body><h2>Template not found: {template_path}</h2></body></html>"
        html = html.replace("{{FUNC_NAME}}", req.get("func_name", "unknown"))
        html = html.replace("{{PAYLOAD_JSON}}", payload_display)
        html = html.replace("{{PAYLOAD_JSON_SAFE}}", payload_safe)
        html = html.replace("{{REQUEST_ID}}", req_id)
        task_context = req.get("task_context")
        if task_context is not None:
            context_safe = json.dumps(
                {**task_context, "id": req_id}, default=str
            ).replace("</", "<\\/")
            html = html.replace("{{TASK_CONTEXT_JSON}}", context_safe)
        return html


def _serve_local_review(
    request: ApprovalRequest, timeout: float | None
) -> HITLResponse:
    """Serve the unchanged loopback review page for one canonical request."""
    req_id = request.request_id
    action = request.action
    event = threading.Event()
    req_context: dict[str, Any] = {
        "func_name": action,
        "payload": request.payload,
        "task_context": request.display_context.get("task_context"),
        "event": event,
        "result": None,
    }
    HITLServer.active_requests[req_id] = req_context

    server = HTTPServer(("127.0.0.1", 0), HITLServer)
    port = int(server.server_address[1])
    url = f"http://127.0.0.1:{port}/review?id={req_id}"

    print("\n🚀 [HITL] ACTION REVIEW REQUIRED", file=sys.stderr)
    print(f"🔗 {url}", file=sys.stderr)
    print(f"📝 Action: {action}", file=sys.stderr)
    print(
        "If the browser doesn't open, connect from a machine with a GUI:",
        file=sys.stderr,
    )
    print(f"   ssh -L {port}:localhost:{port} your-host", file=sys.stderr)

    def serve() -> None:
        while not event.is_set():
            server.handle_request()

    threading.Thread(target=serve, daemon=True).start()

    import webbrowser

    try:
        webbrowser.open(url)
    except OSError:  # pragma: no cover - headless host
        logger.warning("Failed to open browser for HITL URL: %s", url)

    if not event.wait(timeout=timeout):
        logger.warning("HITL timeout expired for %s (id=%s)", action, req_id)
        HITLServer.active_requests.pop(req_id, None)
        server.server_close()
        return HITLResponse(
            "rejected", None, "HITL timeout expired (no response received)", False
        )

    result: HITLResponse = req_context["result"]
    HITLServer.active_requests.pop(req_id, None)
    server.server_close()
    return result


def _configured_timeout() -> float | None:
    """Resolve HITL_TIMEOUT (env wins; module constant stays an override hook)."""
    raw = os.environ.get(config.ENV_HITL_TIMEOUT)
    if raw is not None and raw.strip():
        try:
            return float(raw)
        except ValueError:
            return HITL_TIMEOUT
    return HITL_TIMEOUT


def request_approval(
    action: str,
    payload: Any,
    *,
    locked_fields: tuple[str, ...] | list[str] = (),
    actor: str = "",
    rationale: str = "",
    review_mode: str = "card",
    risk_level: str = "medium",
    display_context: dict[str, Any] | None = None,
    task_context: dict[str, Any] | None = None,
    provider: HitlProvider | None = None,
) -> ApprovalResponse:
    """Run one canonical HITL review and block until the provider decides.

    The backend is selected by ``HITL_BACKEND`` (``local-web`` by default,
    ``external`` for the universal approval service). Any provider failure,
    signature mismatch, locked-field violation or timeout fails closed with a
    rejected ``ApprovalResponse``.

    Args:
        action (str): Action name shown in the form, e.g. `task-delete`.
        payload (Any): The payload submitted for review (JSON-serialisable dict).
        locked_fields: Field paths that the reviewer may not modify.
        actor: Identity requesting the approval.
        rationale: Human-readable reason for the approval.
        review_mode: One of `card`, `diff`, `text`.
        risk_level: One of `low`, `medium`, `high`, `critical`.
        display_context: Extra display enrichment data for the review UI.
        task_context: When present, selects the unified task-document review
            and supplies its original/proposed fields (Monaco diff mode).
        provider: Optional explicit provider (overrides env selection).

    Returns:
        ApprovalResponse: The decision, including the (possibly edited)
        payload; `status="rejected"` on timeout or validation failure.
    """
    config.load_env()
    timeout = _configured_timeout()
    request_payload = payload if isinstance(payload, dict) else {"value": payload}
    context = dict(display_context or {})
    if task_context is not None:
        context["task_context"] = task_context
        if review_mode == "card":
            review_mode = "diff"
    request: ApprovalRequest | None = None
    try:
        request = build_request(
            action,
            request_payload,
            locked_fields=locked_fields,
            actor=actor,
            rationale=rationale,
            review_mode=review_mode,
            risk_level=risk_level,
            display_context=context,
            timeout=timeout,
        )
        active = (
            provider if provider is not None else provider_from_env(timeout=timeout)
        )
        response = active.request_approval(request)
        response.request_id = request.request_id
        if response.status != "rejected":
            validate_edited_payload(
                request.original_payload, response.payload, request.locked_fields
            )
        return response
    except ApprovalError as exc:
        req_id = request.request_id if request is not None else ""
        logger.warning("HITL approval failed for %s (id=%s): %s", action, req_id, exc)
        return rejection_response(req_id, f"HITL {exc}")
    except TickProxyError as exc:
        req_id = request.request_id if request is not None else ""
        logger.warning("HITL configuration error for %s: %s", action, exc)
        return rejection_response(req_id, f"HITL configuration error: {exc}")
