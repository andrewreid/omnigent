"""Runner-side MCP proxy manager.

Registry services use ``POST /v1/mcp/{service}`` with session context for
server policy enforcement. Custom MCPs use ``POST /v1/sessions/{session_id}/mcp``.
Both speak JSON-RPC 2.0, and the server applies TOOL_CALL and TOOL_RESULT
policies around execution.

Runner built-in tools run in this process when a local executor is wired.
Each phase is checked through ``POST /v1/sessions/{session_id}/policies/evaluate``
(skipped while the server reports that no policy applies), and an ASK falls
back to the session MCP endpoint, which owns the approval flow.
:class:`ProxyMcpManager` implements the same public
interface as :class:`omnigent.runner.mcp_manager.RunnerMcpManager` so
it can be substituted transparently at every dispatch site in
``runner/app.py``.

When to use each implementation:

- **AP mode** (out-of-process runner paired with Omnigent server):
  ``ProxyMcpManager(session_id, server_client)`` — all tool calls flow
  through the Omnigent server, policy enforced centrally.
- **No-AP / test mode**:
  ``RunnerMcpManager(stdio_cwd=...)`` — direct MCP connections, runner
  enforces policy locally via :class:`RunnerToolPolicyGate`.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from time import monotonic
from typing import cast

import httpx

from omnigent.debug_logging import debug_event
from omnigent.mcp_selection import mcp_service_path
from omnigent.policies.builtins.safety import ALWAYS_EVALUATED_TOOL_CALLS
from omnigent.runner import pending_approvals
from omnigent.runner.mcp_execution_registry import (
    MCP_OPERATION_ID_PARAM,
    RUNNER_MCP_EXECUTION_DETACHED_CODE,
    McpExecutionRegistry,
    RunnerToolRefused,
)
from omnigent.runner.mcp_manager import McpSchemasResult
from omnigent.runner.policy_proxy import (
    no_policies_apply,
    no_policies_hint_epoch,
    note_no_policies,
)
from omnigent.runner.tool_dispatch import MCP_PROXY_CALL_TIMEOUT_S, SERVER_EXECUTED_TOOLS
from omnigent.runtime.tool_call_deadline import cover_tool_call_deadline
from omnigent.spec.types import AgentSpec
from omnigent.tools.builtins.upload_file import upload_execution_name
from omnigent.util.http_retry import wait_out_rate_limits
from omnigent.util.json_types import JsonObject as _JsonObject

_logger = logging.getLogger(__name__)

_EventPublisher = Callable[[str, _JsonObject], None]
#: Runs a runner built-in tool for ``(session_id, tool_name, arguments)``.
LocalToolExecutor = Callable[[str, str, _JsonObject], Awaitable[str]]
_SERVER_RECONNECT_WAIT_S = 120.0
# A request dropped while the tunnel stays up is retried promptly against the
# same retained operation; a reconnect that never comes is not worth waiting for.
_LIVE_TUNNEL_RETRY_DELAYS_S = (0.5, 1.0, 2.0)
# Transport failures raised before the request reached the server.
_REQUEST_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# Gateway answers for a request the server may not have handled; retried on
# the same operation, which the runner execution registry deduplicates.
_RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})
# ``POLICY_ACTION_UNSPECIFIED`` means the server found no agent to evaluate,
# where the MCP endpoint refuses the call, so it never counts as a verdict.
_RESULT_ACTIONS = frozenset({"POLICY_ACTION_ALLOW", "POLICY_ACTION_ASK", "POLICY_ACTION_DENY"})


@dataclass(frozen=True)
class _PolicyVerdict:
    """One ``/policies/evaluate`` answer."""

    action: str
    reason: str | None
    data: object
    #: Whether the server echoed ``_omnigent_return_ask``; an older server
    #: ignores the flag and resolves ASK itself without the reviewed arguments.
    honoured: bool


@dataclass
class _ReattachBudget:
    """Fast retries a call has spent on a live tunnel."""

    live_tunnel_retries: int = 0


def _proxy_call_timeout() -> httpx.Timeout:
    """Return the budget for one runner → server proxy request."""
    # Short connect timeout still fails fast on an unreachable server; the
    # read timeout covers ordinary proxy request hangs.
    return httpx.Timeout(connect=10.0, read=MCP_PROXY_CALL_TIMEOUT_S, write=10.0, pool=10.0)


def _mcp_text_result(text: str) -> str:
    """Return *text* as the MCP endpoint path reports a single text block."""
    return text if text else json.dumps({"content": [{"type": "text", "text": text}]})


def _json_object(value: object) -> _JsonObject | None:
    """Return a string-keyed object mapping when the value has that shape."""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        return None
    return cast("_JsonObject", value)


def _response_json_object(response: httpx.Response) -> _JsonObject:
    """Decode one JSON-RPC response object."""
    value: object = response.json()
    result = _json_object(value)
    if result is None:
        raise ValueError("MCP proxy response must be a JSON object")
    return result


def _input_response(
    verdict: pending_approvals.Verdict,
    input_request: _JsonObject | None,
) -> _JsonObject:
    """
    Build the MRTR ``inputResponses`` entry for one resolved elicitation.

    Carries the person's ``content`` when the prompt collected fields, so a
    server that asked "which environment?" is told which one rather than
    only that someone said yes. The content arrives from a browser, so it is
    validated against the request's ``requestedSchema`` first — an answer
    that does not fit (undeclared keys, wrong types, values outside an enum)
    is not forwarded across the trust boundary; the entry declines rather
    than smuggling unvalidated fields or substituting an answer nobody gave.

    :param verdict: The resolved verdict for this elicitation.
    :param input_request: The ``inputRequests`` entry this verdict answers,
        carrying ``params.requestedSchema``; ``None`` when unavailable.
    :returns: The wire object for this elicitation id.
    """
    from omnigent.tools._elicitation_schema import (
        build_accept_content_from_schema,
        schema_requires_fields,
        validate_content_against_schema,
    )

    if not verdict.approved:
        return {"action": "decline"}
    # The Omnigent server always populates ``params.requestedSchema`` on its
    # InputRequiredResult; a missing schema with supplied content fails closed.
    params = _json_object(input_request.get("params")) if input_request else None
    schema = _json_object(params.get("requestedSchema")) if params else None
    schema_dict = cast("dict[str, object]", schema) if schema is not None else None
    content = validate_content_against_schema(verdict.content, schema_dict)
    if content is None and verdict.content:
        # An answer WAS given but does not conform — fail closed instead of
        # forwarding it or letting the server act on a value nobody chose.
        _logger.warning(
            "MCP proxy elicitation answer does not conform to the "
            "requestedSchema — declining instead of forwarding it"
        )
        return {"action": "decline"}
    if content is None and schema_requires_fields(schema_dict):
        # Nobody chose, but the server requires fields — the surface
        # collected none (a bare approve card, or the REPL's y/n prompt).
        # Fall back to the schema auto-fill the inline path uses, so a
        # consent-shaped schema (e.g. the policy-ASK required boolean)
        # still accepts instead of inverting the person's answer.
        content = build_accept_content_from_schema(schema_dict) if schema_dict else None
        if content is None:
            # Nothing to fall back on either (e.g. a required free-form
            # field): an accept without the fields the server requires is
            # malformed — it rejects it and the MRTR retry loop spins — so
            # decline, matching the inline path's required-aware gate.
            _logger.info(
                "MCP proxy elicitation accepted with no content for a schema "
                "that requires fields — declining instead"
            )
            return {"action": "decline"}
    response: _JsonObject = {"action": "accept"}
    if content is not None:
        response["content"] = cast(object, content)
    return response


def _json_object_list(value: object) -> list[_JsonObject]:
    """Return only object entries from a JSON array."""
    if not isinstance(value, list):
        return []
    return [item for raw in value if (item := _json_object(raw)) is not None]


# How long a proxied call waits out a 429 before failing; an interactive turn is waiting.
_PROXY_RATE_LIMIT_BUDGET_S = 60.0


class ProxyMcpManager:
    """Routes runner-side MCP calls through the Omnigent server MCP proxy endpoint.

    Drop-in substitute for :class:`omnigent.runner.mcp_manager.RunnerMcpManager`
    used in Omnigent mode.  The runner creates one instance per session on first MCP use
    and passes it to :func:`omnigent.runner.tool_dispatch.execute_tool` in place
    of a direct manager.

    :param session_id: The AP-allocated session (conversation) id, e.g.
        ``"conv_abc123"``.  Used to build the proxy endpoint URL:
        ``/v1/sessions/{session_id}/mcp``.
    :param ap_client: An :class:`httpx.AsyncClient` pointed at the Omnigent server.
        Must already carry the runner's service auth (e.g. Databricks bearer
        token) so requests are accepted by the Omnigent server's auth middleware.
    """

    def __init__(
        self,
        session_id: str,
        ap_client: httpx.AsyncClient,
        publish_event: _EventPublisher | None = None,
        execution_registry: McpExecutionRegistry | None = None,
        reattach_client_factory: Callable[[], httpx.AsyncClient] | None = None,
        compaction_admission_guard: Callable[[], bool] | None = None,
        server_connected: Callable[[], bool] | None = None,
        local_executor: LocalToolExecutor | None = None,
    ) -> None:
        """Create a proxy manager bound to one session.

        :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
        :param ap_client: HTTP client pointed at the Omnigent server.
        :param publish_event: Optional callback that puts an SSE event on
            the runner's per-session outbound queue.  Required for the
            approval flow so ``response.elicitation_resolved`` is emitted
            when the user decides (keeps the approval-badge counter in
            sync).  Pass ``None`` only in test contexts where the badge
            is irrelevant.
        :param execution_registry: Runner-owned MCP operations that a new
            server generation can reattach to after a tunnel replacement.
        :param reattach_client_factory: Open an isolated server connection for
            reattachment without disturbing requests on the shared client.
        :param compaction_admission_guard: Check the originating request after policy
            evaluation, before a deferred self-compaction request is admitted.
        :param server_connected: Whether the runner's server tunnel is open.
            Lets a dropped request on a live tunnel retry promptly instead of
            waiting for a reconnect. ``None`` always waits for a reconnect.
        :param local_executor: Runs runner built-in tools in this process.
            ``None`` sends every call through the server's MCP endpoint.
        """
        self._session_id = session_id
        self._omnigent_client = ap_client
        self._publish_event = publish_event
        self._execution_registry = execution_registry
        self._reattach_client_factory = reattach_client_factory
        self._compaction_admission_guard = compaction_admission_guard
        self._server_connected = server_connected
        self._local_executor = local_executor
        self._registry_services: set[str] = set()

    @property
    def _mcp_url(self) -> str:
        """MCP proxy endpoint URL for this session.

        :returns: Path string, e.g. ``"/v1/sessions/conv_abc123/mcp"``.
        """
        return f"/v1/sessions/{self._session_id}/mcp"

    async def schemas_for(self, spec: AgentSpec) -> McpSchemasResult:
        """Expose selected services using per-service discovery and runner namespaces."""
        self._registry_services = {c.name for c in spec.mcp_servers if c.transport == "registry"}
        schemas: list[_JsonObject] = []
        names: set[str] = set()
        failures: dict[str, str] = {}
        routes: list[str | None] = []
        routes.extend(sorted(self._registry_services))
        if any(c.transport != "registry" for c in spec.mcp_servers):
            routes.insert(0, None)
        # The whole pass waits out a rate limit for one budget, so a sustained limit can't
        # hold up turn start once per service. Past it, a refused list fails open at once.
        deadline = monotonic() + _PROXY_RATE_LIMIT_BUDGET_S
        for service in routes:
            result = await self._schemas_at(service, budget_s=deadline - monotonic())
            for schema in result.schemas:
                name = schema.get("name")
                if not isinstance(name, str):
                    continue
                if service is None and name.split("__", 1)[0] in self._registry_services:
                    continue
                schemas.append(schema)
                names.add(name)
            failures.update(result.failures)
        return McpSchemasResult(schemas=schemas, tool_names=names, failures=failures)

    async def _schemas_at(self, service: str | None, *, budget_s: float) -> McpSchemasResult:
        """Discover one service, adding its namespace for the harness.

        ``None`` selects the existing session proxy for runner-local tools.

        :param budget_s: Seconds left to wait out a rate limit; at 0 or less, sent once.
        """
        payload: _JsonObject = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/list",
            "params": {} if service else {"_omnigent_skip_registry": True},
        }

        async def send() -> httpx.Response:
            return await self._omnigent_client.post(
                mcp_service_path(service) if service else self._mcp_url,
                json=payload,
                headers={"X-Omnigent-Session-Id": self._session_id} if service else {},
                timeout=30.0,
            )

        try:
            # A rate limiter refuses before the server reads the request, so wait it out.
            resp = await (
                wait_out_rate_limits(send, budget_s=budget_s) if budget_s > 0 else send()
            )
            resp.raise_for_status()
            data = _response_json_object(resp)
        except Exception as exc:  # noqa: BLE001 — network + HTTP errors all surface as failures
            _logger.warning(
                "ProxyMcpManager tools/list failed for session %r: %s",
                self._session_id,
                exc,
            )
            return McpSchemasResult(
                schemas=[],
                tool_names=set(),
                failures={service or "proxy": f"{type(exc).__name__}: {exc}"},
            )

        if "error" in data:
            err = _json_object(data.get("error"))
            msg = (
                f"MCP proxy error {err.get('code')}: {err.get('message')}"
                if err is not None
                else "MCP proxy returned a non-object RPC error"
            )
            _logger.warning(
                "ProxyMcpManager tools/list returned RPC error for session %r: %s",
                self._session_id,
                msg,
            )
            return McpSchemasResult(
                schemas=[],
                tool_names=set(),
                failures={service or "proxy": msg},
            )

        result = _json_object(data.get("result"))
        if result is None:
            msg = "MCP proxy returned a non-object tools/list result"
            _logger.warning(
                "ProxyMcpManager tools/list returned malformed result for session %r",
                self._session_id,
            )
            return McpSchemasResult(
                schemas=[],
                tool_names=set(),
                failures={service or "proxy": msg},
            )
        tools_list = _json_object_list(result.get("tools"))
        schemas: list[_JsonObject] = []
        tool_names: set[str] = set()
        for tool in tools_list:
            name = tool.get("name")
            if not isinstance(name, str) or not name:
                continue
            if service:
                name = f"{service}__{name}"
            # The Omnigent server returns ``inputSchema`` (JSON Schema from MCP).
            # Convert to the ``parameters`` key expected by LLM providers,
            # normalizing the same way RunnerMcpManager does via
            # _normalize_input_schema (ensure ``properties`` key is present).
            raw_schema = _json_object(tool.get("inputSchema"))
            parameters: _JsonObject
            if raw_schema is None:
                parameters = {"type": "object", "properties": {}}
            elif raw_schema.get("type") == "object" and "properties" not in raw_schema:
                parameters = {**raw_schema, "properties": {}}
            else:
                parameters = raw_schema
            description = tool.get("description")
            schema: _JsonObject = {
                "type": "function",
                "name": name,
                "description": description if isinstance(description, str) else "",
                "parameters": parameters,
            }
            schemas.append(schema)
            tool_names.add(name)

        return McpSchemasResult(schemas=schemas, tool_names=tool_names, failures={})

    async def call_tool(
        self,
        spec: AgentSpec | None,
        tool_name: str,
        arguments: _JsonObject,
    ) -> str:
        """Dispatch a tool call via the Omnigent server MCP proxy (``tools/call``).

        Sends a ``tools/call`` JSON-RPC 2.0 request.  The Omnigent server enforces
        TOOL_CALL and TOOL_RESULT policies before forwarding to the real MCP
        server.

        **ASK policy / approval flow**: when the Omnigent server returns an
        ``InputRequiredResult`` (MCP MRTR spec), this method parks on the
        runner-side approval Future until the user accepts or declines, then
        retries once with the user's decision in ``inputResponses``.

        :param spec: Session selection used to route registry tools. When
            ``None``, reuse the selection from the last schema discovery.
        :param tool_name: Tool name as seen by the LLM, e.g.
            ``"github__search"`` or ``"sys_os_read"``.
        :param arguments: Decoded tool arguments dict.
        :returns: Tool output string.  On denial the Omnigent server returns an
            MCP error response which is converted here to a JSON error string
            so the harness can feed it to the LLM as a tool result.
        :raises RuntimeError: On network failure or unexpected protocol errors.
        """
        if spec is not None:
            self._registry_services = {
                c.name for c in spec.mcp_servers if c.transport == "registry"
            }
            # Same owner as runner routing: the longest matching ``<server>__`` prefix.
            owner = max(
                (c for c in spec.mcp_servers if tool_name.startswith(f"{c.name}__")),
                key=lambda c: len(c.name),
                default=None,
            )
            if owner is not None and owner.timeout is not None:
                cover_tool_call_deadline(owner.timeout)

        operation_id = f"mcpop_{uuid.uuid4().hex}"
        registry = self._execution_registry
        if registry is not None:
            registry.retain_operation(
                self._session_id,
                operation_id,
                can_execute=self._compaction_admission_guard
                if tool_name == "sys_session_compact"
                else None,
            )
        try:
            if self._runs_locally(tool_name):
                return await self._call_local_tool(tool_name, arguments, operation_id)
            return await self._call_tool_with_operation(tool_name, arguments, operation_id)
        finally:
            if registry is not None:
                registry.release_operation(self._session_id, operation_id)

    def _runs_locally(self, tool_name: str) -> bool:
        """Whether *tool_name* is a runner built-in this manager can execute.

        Matches the runner MCP execute route: names with ``__`` belong to an
        MCP server; tools the server itself executes keep the proxy path.
        """
        return (
            self._local_executor is not None
            and "__" not in tool_name
            and tool_name not in SERVER_EXECUTED_TOOLS
        )

    async def _call_local_tool(
        self,
        tool_name: str,
        arguments: _JsonObject,
        operation_id: str,
    ) -> str:
        """Execute a runner built-in here, with server policy for each phase.

        Mirrors the MCP endpoint: a TOOL_CALL DENY or an unevaluable check
        never runs the tool, transformed arguments replace the originals, and
        TOOL_RESULT may suppress or rewrite the output. An unevaluable result
        check withholds the output, as the endpoint's error response does.
        """
        assert self._local_executor is not None
        if tool_name in ALWAYS_EVALUATED_TOOL_CALLS or not self._no_policies_apply():
            call_verdict = await self._evaluate_tool_policy(
                tool_name,
                operation_id,
                {"type": "PHASE_TOOL_CALL", "data": {"name": tool_name, "arguments": arguments}},
            )
            if call_verdict is None:
                return json.dumps(
                    {"error": f"Policy check for {tool_name!r} failed; the tool was not run."}
                )
            if call_verdict.action == "POLICY_ACTION_DENY":
                return json.dumps({"error": call_verdict.reason or "Denied by policy"})
            if not call_verdict.honoured:
                return await self._call_tool_with_operation(tool_name, arguments, operation_id)
            if call_verdict.action == "POLICY_ACTION_ASK":
                # The MCP endpoint parks, applies approved writes and reviewed
                # arguments, executes, and checks the result.
                return await self._call_tool_with_operation(tool_name, arguments, operation_id)
            if call_verdict.action != "POLICY_ACTION_ALLOW":
                return json.dumps(
                    {"error": f"Policy check for {tool_name!r} failed; the tool was not run."}
                )
            if call_verdict.data is not None:
                transformed = _json_object(call_verdict.data)
                if transformed is None:
                    return json.dumps(
                        {"error": f"Policy rewrote {tool_name!r} arguments to a non-object."}
                    )
                arguments = transformed

        registry = self._execution_registry
        try:
            with (
                registry.executing(self._session_id, operation_id)
                if registry is not None
                else nullcontext()
            ):
                output = await self._local_executor(
                    self._session_id, upload_execution_name(tool_name, arguments), arguments
                )
        except RunnerToolRefused as exc:
            return json.dumps({"error": str(exc)})
        except Exception as exc:  # noqa: BLE001 — reported like the MCP execute route's error
            from omnigent.runner.app_support import _client_safe_error_detail

            return json.dumps(
                {"error": _client_safe_error_detail(exc, context="MCP tool dispatch")}
            )

        if self._no_policies_apply():
            return _mcp_text_result(output)
        result_verdict = await self._evaluate_tool_policy(
            tool_name,
            operation_id,
            {
                "type": "PHASE_TOOL_RESULT",
                "data": {"result": output},
                "request_data": {"name": tool_name, "arguments": arguments},
            },
        )
        if (
            result_verdict is None
            or not result_verdict.honoured
            or result_verdict.action not in _RESULT_ACTIONS
        ):
            return json.dumps(
                {"error": f"Policy check for the {tool_name!r} result failed; it was withheld."}
            )
        if result_verdict.action == "POLICY_ACTION_DENY":
            output = f"[Result suppressed by policy: {result_verdict.reason or 'no reason given'}]"
        elif result_verdict.data is not None:
            if not isinstance(result_verdict.data, str):
                _logger.warning(
                    "TOOL_RESULT policy data must be str; got %s — coercing via str()",
                    type(result_verdict.data).__name__,
                    extra={"session_id": self._session_id},
                )
            output = str(result_verdict.data)
        return _mcp_text_result(output)

    async def _evaluate_tool_policy(
        self,
        tool_name: str,
        operation_id: str,
        event: _JsonObject,
    ) -> _PolicyVerdict | None:
        """POST one tool phase to ``/policies/evaluate``.

        A dropped request or gateway 5xx is retried like the MCP endpoint
        path: promptly on a live tunnel, otherwise after a reconnect. A rate
        limit is waited out. Only checks are repeated, never the tool; each
        check has its own retry budget. A fast-path answer arms the
        no-policies hint.

        :returns: The verdict, or ``None`` when it could not be evaluated.
        """
        budget = _ReattachBudget()
        while True:
            request_generation = pending_approvals.current_server_generation()
            hint_epoch = no_policies_hint_epoch(self._session_id)
            try:
                resp = await wait_out_rate_limits(
                    lambda: self._omnigent_client.post(
                        f"/v1/sessions/{self._session_id}/policies/evaluate",
                        json={"event": event, "_omnigent_return_ask": True},
                        timeout=_proxy_call_timeout(),
                    ),
                    budget_s=_PROXY_RATE_LIMIT_BUDGET_S,
                )
            except httpx.TransportError as exc:
                try:
                    await self._wait_to_reattach(
                        tool_name,
                        operation_id,
                        request_generation,
                        exc,
                        budget=budget,
                        request_dropped=True,
                    )
                except RuntimeError:
                    _logger.warning(
                        "%s policy evaluation for %s lost its server",
                        event.get("type"),
                        tool_name,
                        exc_info=True,
                        extra={"session_id": self._session_id},
                    )
                    return None
                continue
            except Exception:
                _logger.warning(
                    "%s policy evaluation for %s failed",
                    event.get("type"),
                    tool_name,
                    exc_info=True,
                    extra={"session_id": self._session_id},
                )
                return None
            if resp.status_code in _RETRYABLE_STATUS_CODES and budget.live_tunnel_retries < len(
                _LIVE_TUNNEL_RETRY_DELAYS_S
            ):
                # A gateway error is retried like the MCP endpoint's; a check
                # is safe to repeat.
                try:
                    await self._wait_to_reattach(
                        tool_name,
                        operation_id,
                        request_generation,
                        budget=budget,
                        request_dropped=True,
                    )
                except RuntimeError:
                    return None
                continue
            break
        body: _JsonObject | None = None
        if resp.status_code == 200:
            try:
                body = _response_json_object(resp)
            except ValueError:
                body = None
        action = body.get("result") if body is not None else None
        if body is None or not isinstance(action, str):
            _logger.warning(
                "%s policy evaluation for %s returned HTTP %d without a verdict",
                event.get("type"),
                tool_name,
                resp.status_code,
                extra={"session_id": self._session_id},
            )
            return None
        honoured = body.get("_omnigent_return_ask") is True
        if honoured and action == "POLICY_ACTION_ALLOW":
            if self._hint_trustworthy():
                note_no_policies(self._session_id, body.get("no_policies_ttl_s"), hint_epoch)
        reason = body.get("reason")
        return _PolicyVerdict(
            action=action,
            reason=reason if isinstance(reason, str) else None,
            data=body.get("data"),
            honoured=honoured,
        )

    def _tunnel_connected(self) -> bool:
        """Whether the runner's server tunnel is open."""
        return self._server_connected is not None and self._server_connected()

    def _hint_trustworthy(self) -> bool:
        """Whether a no-policies report can be relied on right now.

        Policy changes are pushed over the server tunnel, so while it is down
        a report could miss one even though requests to the server succeed.
        Without a tunnel signal (``server_connected`` unset) only the report's
        own invalidation applies.
        """
        return self._server_connected is None or self._tunnel_connected()

    def _no_policies_apply(self) -> bool:
        """Whether both policy checks may be skipped for this session."""
        return self._hint_trustworthy() and no_policies_apply(self._session_id)

    async def _wait_to_reattach(
        self,
        tool_name: str,
        operation_id: str,
        request_generation: int,
        cause: BaseException | None = None,
        *,
        budget: _ReattachBudget,
        request_dropped: bool = False,
        response: httpx.Response | None = None,
        record_failure: Callable[..., None] | None = None,
    ) -> bool:
        """Wait until a retained operation can be retried or reattached.

        :param record_failure: Logs a failed reattach with the call's
            correlation fields; ``None`` logs nothing extra.
        :returns: Whether a server reconnect happened, so the retry needs a
            fresh connection.
        :raises RuntimeError: When the operation is not retained or no
            server reconnects in time.
        """
        started = monotonic()
        trigger = type(cause).__name__ if cause is not None else "detached_response"

        def _record(exc: BaseException | None) -> None:
            if record_failure is not None:
                record_failure(
                    exc,
                    phase="server_reattach",
                    request_generation=request_generation,
                    started=started,
                    response=response,
                    reattach_trigger=trigger,
                )

        registry = self._execution_registry
        if registry is None or not registry.has_operation(self._session_id, operation_id):
            _record(cause)
            raise RuntimeError(
                f"MCP proxy call for tool {tool_name!r} in session "
                f"{self._session_id!r} lost its server without a reserved "
                "runner operation"
            ) from cause
        if (
            request_dropped
            and budget.live_tunnel_retries < len(_LIVE_TUNNEL_RETRY_DELAYS_S)
            and self._tunnel_connected()
        ):
            # Only this request failed: back off briefly, then retry the
            # same operation unless the tunnel dropped in the meantime.
            delay = _LIVE_TUNNEL_RETRY_DELAYS_S[budget.live_tunnel_retries]
            budget.live_tunnel_retries += 1
            _logger.info(
                "MCP proxy request for tool %r dropped on a live tunnel; "
                "retrying in %.1fs (attempt %d)",
                tool_name,
                delay,
                budget.live_tunnel_retries,
                extra={"session_id": self._session_id},
            )
            try:
                await pending_approvals.wait_for_server_reconnect(
                    request_generation,
                    timeout_seconds=delay,
                )
                return True
            except TimeoutError:
                if self._tunnel_connected():
                    return False
        try:
            await pending_approvals.wait_for_server_reconnect(
                request_generation,
                timeout_seconds=_SERVER_RECONNECT_WAIT_S,
            )
        except TimeoutError as reconnect_exc:
            _record(reconnect_exc)
            raise RuntimeError(
                f"MCP proxy call for tool {tool_name!r} in session "
                f"{self._session_id!r} lost its server and no replacement "
                f"connected within {_SERVER_RECONNECT_WAIT_S:.0f}s"
            ) from reconnect_exc
        return True

    async def _call_tool_with_operation(
        self,
        tool_name: str,
        arguments: _JsonObject,
        operation_id: str,
    ) -> str:
        """Run one proxy call under an already-retained operation id."""
        request_id = 1
        service, separator, upstream_name = tool_name.partition("__")
        managed = bool(separator and service in self._registry_services)
        wire_name = upstream_name if managed else tool_name
        url = mcp_service_path(service) if managed else self._mcp_url

        def _record_failure(
            exc: BaseException | None,
            *,
            phase: str,
            request_generation: int,
            started: float,
            response: httpx.Response | None = None,
            reattach_trigger: str | None = None,
        ) -> None:
            # Diagnostics must preserve the original failure and replay policy.
            with suppress(Exception):
                upstream_request_id = None
                if response is not None:
                    raw_id = response.headers.get("x-request-id", "")
                    try:
                        if len(raw_id) in {32, 36}:
                            upstream_request_id = str(uuid.UUID(raw_id))
                    except ValueError:
                        pass
                registry = self._execution_registry
                _logger.warning(
                    "MCP proxy call failed",
                    extra=debug_event(
                        "mcp_proxy_call_failed",
                        session_id=self._session_id,
                        operation_id=operation_id,
                        jsonrpc_request_id=request_id,
                        proxy_route="registry" if managed else "session",
                        failure_phase=phase,
                        exception_type=type(exc).__name__[:80] if exc is not None else "none",
                        http_status=response.status_code if response is not None else None,
                        upstream_request_id=upstream_request_id,
                        server_generation=request_generation,
                        observed_server_generation=pending_approvals.current_server_generation(),
                        operation_retained=registry is not None
                        and registry.has_operation(self._session_id, operation_id),
                        reattach_trigger=reattach_trigger[:80]
                        if reattach_trigger is not None
                        else None,
                        phase_elapsed_ms=round((monotonic() - started) * 1000),
                    ),
                )

        def _initial_payload() -> _JsonObject:
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {
                    "name": wire_name,
                    "arguments": arguments,
                    MCP_OPERATION_ID_PARAM: operation_id,
                },
            }

        budget = _ReattachBudget()
        # After a server reconnect the retry takes a fresh client: a pooled
        # connection can still lead to the previous replica.
        reattaching = False
        # Whether an earlier send may have run the tool, so a later refusal
        # can't say it wasn't run.
        outcome_unknown = False

        def _replayable() -> bool:
            # The server consumes an approval, and runs its own tools, outside
            # the runner operation, so neither can reattach to a result.
            return (
                approval_retries == 0
                and tool_name.removeprefix("mcp__omnigent__") not in SERVER_EXECUTED_TOOLS
            )

        payload = _initial_payload()
        approval_retries = 0

        while True:
            request_generation = pending_approvals.current_server_generation()
            started = monotonic()
            failure_phase = "transport"
            resp: httpx.Response | None = None
            try:
                # A pooled HTTP connection can still lead to the previous replica.
                client_context = (
                    self._reattach_client_factory()
                    if reattaching and not managed and self._reattach_client_factory is not None
                    else nullcontext(self._omnigent_client)
                )
                async with client_context as request_client:
                    # A rate limiter refuses before the server takes the call, so waiting
                    # it out can't run the tool twice.
                    resp = await wait_out_rate_limits(
                        lambda client=request_client, body=payload: client.post(
                            url,
                            json=body,
                            headers={"X-Omnigent-Session-Id": self._session_id} if managed else {},
                            # Sub-agent dispatch returns an async handle immediately
                            # and no longer holds this call for a child turn.
                            timeout=_proxy_call_timeout(),
                        ),
                        budget_s=_PROXY_RATE_LIMIT_BUDGET_S,
                    )
                failure_phase = "http_status"
                resp.raise_for_status()
                failure_phase = "response_decode"
                data = _response_json_object(resp)
            except httpx.TransportError as exc:
                if managed:
                    _record_failure(
                        exc,
                        phase=failure_phase,
                        request_generation=request_generation,
                        started=started,
                    )
                    raise RuntimeError(
                        "MCP gateway transport failed; completion is unknown. "
                        "Call was not retried."
                    ) from exc
                if not _replayable() and not isinstance(exc, _REQUEST_NOT_SENT_ERRORS):
                    _record_failure(
                        exc,
                        phase=failure_phase,
                        request_generation=request_generation,
                        started=started,
                    )
                    raise RuntimeError(
                        f"MCP proxy call for tool {tool_name!r} dropped after it was "
                        "sent; completion is unknown. Call was not retried."
                    ) from exc
                outcome_unknown |= not isinstance(exc, _REQUEST_NOT_SENT_ERRORS)
                reattaching |= await self._wait_to_reattach(
                    tool_name,
                    operation_id,
                    request_generation,
                    exc,
                    budget=budget,
                    request_dropped=True,
                    record_failure=_record_failure,
                )
                # Retry, or reattach a new server generation, on the same
                # runner-owned operation. A fresh JSON-RPC id distinguishes this
                # transport attempt; the operation id prevents external work
                # from replaying.
                request_id += 1
                payload = cast("_JsonObject", {**payload, "id": request_id})
                continue
            except Exception as exc:
                if (
                    isinstance(exc, httpx.HTTPStatusError)
                    and not managed
                    and _replayable()
                    and self._execution_registry is not None
                    and exc.response.status_code in _RETRYABLE_STATUS_CODES
                    and budget.live_tunnel_retries < len(_LIVE_TUNNEL_RETRY_DELAYS_S)
                ):
                    outcome_unknown = True
                    reattaching |= await self._wait_to_reattach(
                        tool_name,
                        operation_id,
                        request_generation,
                        exc,
                        budget=budget,
                        request_dropped=True,
                        response=exc.response,
                        record_failure=_record_failure,
                    )
                    request_id += 1
                    payload = cast("_JsonObject", {**payload, "id": request_id})
                    continue
                _record_failure(
                    exc,
                    phase=failure_phase,
                    request_generation=request_generation,
                    started=started,
                    response=resp,
                )
                # A refusal only proves the tool didn't run when no earlier send
                # could have.
                if resp is not None and resp.status_code == 429 and not outcome_unknown:
                    raise RuntimeError(
                        f"Tool {tool_name!r} wasn't run: the server is rate limiting this "
                        "session. Try again shortly."
                    ) from exc
                raise RuntimeError(
                    f"MCP proxy call failed for tool {tool_name!r} in session "
                    f"{self._session_id!r}: {exc}"
                ) from exc

            if "error" in data:
                err = _json_object(data.get("error"))
                if err is None:
                    raise RuntimeError(
                        f"MCP proxy returned a non-object RPC error for tool {tool_name!r}"
                    )
                code = err.get("code")
                msg = err.get("message", "")
                if code == RUNNER_MCP_EXECUTION_DETACHED_CODE:
                    outcome_unknown = True
                    reattaching |= await self._wait_to_reattach(
                        tool_name,
                        operation_id,
                        request_generation,
                        budget=budget,
                        response=resp,
                        record_failure=_record_failure,
                    )
                    request_id += 1
                    payload = cast("_JsonObject", {**payload, "id": request_id})
                    continue
                # -32000 is the MCP convention for server-defined errors (tool
                # denials, tool errors).  Return as a JSON error string so the
                # harness feeds the refusal back to the LLM rather than raising.
                if code == -32000:
                    return json.dumps({"error": msg})
                raise RuntimeError(
                    f"MCP proxy protocol error {code} for tool {tool_name!r}: {msg}"
                )

            result = _json_object(data.get("result"))
            if result is None:
                raise RuntimeError(
                    f"MCP proxy returned a non-object result for tool {tool_name!r}"
                )

            # ── ASK: Omnigent server returned InputRequiredResult ───────────────
            # Park for user approval and retry with inputResponses per the
            # MCP Multi Round-Trip Requests spec.
            if result.get("resultType") == "input_required":
                if approval_retries >= 1:
                    # Guard against unexpected re-elicitation after one retry.
                    return json.dumps({"error": "Approval loop exceeded"})

                input_requests = _json_object(result.get("inputRequests"))
                if input_requests is None:
                    input_requests = {}
                request_state_value = result.get("requestState")
                request_state = request_state_value if isinstance(request_state_value, str) else ""
                # The Omnigent server uses the elicitation_id as the key in
                # inputRequests (MRTR spec: keys are server-assigned and the
                # client CAN read them — only requestState is opaque).
                elicitation_id = next(iter(input_requests), "")
                if not elicitation_id:
                    return json.dumps(
                        {"error": "Approval required but no elicitation in inputRequests"}
                    )

                publisher: _EventPublisher = (
                    self._publish_event
                    if self._publish_event is not None
                    else (lambda _s, _e: None)
                )
                try:
                    verdict = await pending_approvals.wait_for_user_verdict(
                        elicitation_id=elicitation_id,
                        conversation_id=self._session_id,
                        publish_event=publisher,
                        retry_on_server_reconnect=True,
                    )
                except pending_approvals.ServerReconnected:
                    # requestState and its elicitation id belong to the server
                    # generation that issued them. Re-run the original call so
                    # the connected generation can create an answerable gate.
                    request_id += 1
                    payload = _initial_payload()
                    continue

                request_id += 1
                payload = {
                    "jsonrpc": "2.0",
                    "id": request_id,  # MRTR retry MUST use a different id
                    "method": "tools/call",
                    "params": {
                        "name": wire_name,
                        "arguments": arguments,
                        MCP_OPERATION_ID_PARAM: operation_id,
                        "requestState": request_state,
                        "inputResponses": {
                            elicitation_id: _input_response(
                                verdict, _json_object(input_requests.get(elicitation_id))
                            ),
                        },
                    },
                }
                approval_retries += 1
                continue

            # ── Normal result (ALLOW or post-approval execution) ──────────
            content = result.get("content", [])
            is_error = result.get("isError", False)
            if isinstance(content, list):
                parts: list[str] = []
                for raw_block in content:
                    block = _json_object(raw_block)
                    if block is None or block.get("type") != "text":
                        continue
                    block_text = block.get("text")
                    if isinstance(block_text, str):
                        parts.append(block_text)
                text = "\n".join(p for p in parts if p)
                if is_error:
                    return json.dumps({"error": text})
                return text if text else json.dumps(result)
            return json.dumps(result)

    async def prewarm(self, spec: AgentSpec) -> None:
        """No-op — the Omnigent server warms connections lazily via ServerMcpPool.

        :param spec: Ignored.
        """
        del spec

    async def shutdown(self) -> None:
        """No-op — the Omnigent server owns and manages MCP connections."""
