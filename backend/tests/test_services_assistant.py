"""Unit tests for SDK streaming, bounded tool execution, and cancellation."""

import asyncio
import json
from itertools import count
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import httpcore
import httpx
import pytest

from app.core import network
from app.core.ai import history, tools
from app.core.exceptions import ErrorCode, KaloscopeException
from app.models.ai import AIProviderPreset
from app.models.assistant import AssistantTurn
from app.models.user import UserInfo, UserRole
from app.services import assistant as service
from app.services.subscription_intent import SubscriptionIntent
from tests.test_core_network import Rules

TURN_IDS = count(1)


def make_user(id: int = 1) -> UserInfo:
    """Build an administrator substitute for streaming tests.

    Args:
        id: Account identifier used to isolate concurrent conversations.

    Returns:
        Account substitute exposing the fields used by the streaming service.
    """
    return cast(UserInfo, SimpleNamespace(id=id, role=UserRole.ADMIN))


ADMIN = make_user()


def make_turn(text="查看 AI 节点", *, context=None) -> AssistantTurn:
    """Build a persisted-turn substitute without starting a database.

    Args:
        text: User prompt sent to the provider.
        context: Optional saved page context for permission checks.

    Returns:
        Turn substitute exposing the fields used by the streaming service.
    """
    return cast(
        AssistantTurn,
        SimpleNamespace(
            id=next(TURN_IDS),
            request_id="fixture",
            retry_of=None,
            conversation_id=1,
            model={"provider_id": 1, "model_id": "test-model"},
            prompt=text,
            context=context,
            resource_ids=[],
            usage={},
        ),
    )


@pytest.fixture(autouse=True)
def stored_context(monkeypatch):
    """Isolate SDK transport; persistence and history use separate database tests."""

    async def prepare(
        _client, turn, _user, prompt, _schemas, _preset, continuation=(), trailing=None
    ):
        return (
            [
                {"role": "system", "content": prompt},
                {"role": "user", "content": turn.prompt},
                *continuation,
            ],
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            False,
        )

    monkeypatch.setattr(service, "prepare_context", prepare)
    monkeypatch.setattr(service, "require_browser_admin", AsyncMock())
    monkeypatch.setattr(
        service.AssistantSessionService, "allowed", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(service.AssistantSessionService, "checkpoint", AsyncMock())
    monkeypatch.setattr(
        service.AssistantSessionService,
        "reviewed",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(
        service.AssistantSessionService, "record_resources", AsyncMock()
    )
    monkeypatch.setattr(service.AssistantToolCall, "create", AsyncMock())
    monkeypatch.setattr(
        service.AssistantToolCall,
        "filter",
        lambda **_: SimpleNamespace(
            update=AsyncMock(),
            select_related=lambda *_: SimpleNamespace(
                first=AsyncMock(return_value=None)
            ),
        ),
    )


def chunk(delta=None, finish=None, usage=None):
    return {
        "id": "completion-one",
        "created": 1,
        "model": "test-model",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}],
        "usage": usage,
    }


def call_delta(name="list_node_types", arguments="{}", id="call-one", index=0):
    return {
        "index": index,
        "id": id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


class EventStream(httpx.AsyncByteStream):
    def __init__(self, events, *, wait=False):
        self.payload = b"".join(
            b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n"
            for event in events
        )
        self.wait = wait
        self.closed = False
        self.waiting = asyncio.Event()

    async def __aiter__(self):
        for start in range(0, len(self.payload), 17):
            yield self.payload[start : start + 17]
        if self.wait:
            self.waiting.set()
            await asyncio.Future()
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.closed = True


def response(events, *, wait=False):
    return httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        stream=EventStream(events, wait=wait),
    )


def configure(
    monkeypatch,
    handler,
    *,
    secret: str | None = "private-key",
    preset=None,
    cloud_budget: bool = False,
):
    """Bind the provider and upstream transport to isolated test doubles.

    Args:
        monkeypatch: Fixture replacing provider lookups and the HTTP transport.
        handler: Mock upstream request handler.
        secret: Decrypted credential, or `None` for a keyless provider.
        preset: Optional provider preset controlling SDK request fields.
        cloud_budget: Whether hosted presets get their larger input budget.
            The default pins every preset to the floor, so conversations prove
            the assistant works within the smallest supported allowance.

    Returns:
        Provider substitute returned by model resolution.
    """
    if not cloud_budget:
        # an application left registered by other tests cannot widen the budget
        monkeypatch.setattr(history, "CLOUD_PRESETS", frozenset())
    provider = SimpleNamespace(
        base_url="https://example.test/v1", preset=preset, api_key="ciphertext"
    )
    monkeypatch.setattr(
        service.AIProviderService, "resolve_model", AsyncMock(return_value=provider)
    )
    monkeypatch.setattr(
        service.AIProviderService, "decrypt_key", AsyncMock(return_value=secret)
    )
    monkeypatch.setattr(
        service, "NetworkTransport", lambda **_: httpx.MockTransport(handler)
    )
    return provider


async def collect(turn: AssistantTurn | None = None, user: UserInfo = ADMIN):
    """Collect the full event sequence from one isolated turn.

    Args:
        turn: Turn to execute; `None` builds a default turn.
        user: Account authorizing the turn and its tools.

    Returns:
        Events emitted before completion, failure, or cancellation.
    """
    return [
        event
        async for event in service.AssistantService.stream(turn or make_turn(), user)
    ]


def test_text_and_usage(monkeypatch):
    requests = []
    upstream = response(
        [
            chunk({"role": "assistant", "content": "你"}),
            chunk({"content": "好"}),
            chunk(
                finish="stop",
                usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            ),
        ]
    )

    def handler(request):
        requests.append(request)
        return upstream

    configure(monkeypatch, handler, preset=AIProviderPreset.OPENAI)
    events = asyncio.run(collect())

    assert [event.event for event in events] == [
        "start",
        "compacting",
        "compacting",
        "text_delta",
        "text_delta",
        "done",
    ]
    assert (
        "".join(event.data["text"] for event in events if event.event == "text_delta")
        == "你好"
    )
    assert events[-1].data["usage"]["total_tokens"] == 7
    assert upstream.is_closed
    assert len(requests) == 1

    request = requests[0]
    assert request.url == "https://example.test/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer private-key"
    payload = json.loads(request.content)
    assert payload["stream"] is True
    assert payload["max_completion_tokens"] == 4096
    assert payload["messages"][0]["role"] == "system"
    assert "private-key" not in json.dumps([event.model_dump() for event in events])


@pytest.mark.parametrize("with_context", [False, True])
def test_logs_without_navigation(monkeypatch, with_context):
    requests = []
    previous_at = "2026-10-20T00:00:00Z"
    newest_at = "2026-10-20T00:01:00Z"

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return response(
                [
                    chunk(
                        {
                            "role": "assistant",
                            "tool_calls": [
                                call_delta("get_workflow_logs", '{"workflow_id":5}')
                            ],
                        },
                        "tool_calls",
                    )
                ]
            )
        return response([chunk({"role": "assistant", "content": "日志已读取"}, "stop")])

    configure(monkeypatch, handler)
    read_logs = AsyncMock(
        return_value={
            "workflow_id": 5,
            "runs": [
                {"started_at": at, "status": "incomplete"}
                for at in [newest_at, previous_at]
            ],
        }
    )
    monkeypatch.setattr(tools, "workflow_logs", read_logs)
    turn = make_turn(
        "读取工作流 5 的最近运行日志",
        context=(
            {
                "page_type": "workflows",
                "route": "/settings/workflows/graphs",
                "selected_ids": [5],
            }
            if with_context
            else None
        ),
    )

    events = asyncio.run(collect(turn))

    second = requests[1]["messages"]
    read_logs.assert_awaited_once_with(5, 5, ADMIN)
    assert (
        json.loads(second[-1]["content"])["data"]["runs"][0]["started_at"] == newest_at
    )
    assert [event.data["name"] for event in events if event.event == "tool_start"] == [
        "get_workflow_logs"
    ]
    assert events[-1].event == "done"


@pytest.mark.parametrize(
    ("page", "selection", "guided"),
    [
        ("completed_downloads", [5], True),
        ("active_downloads", [5, 8], True),
        ("completed_downloads", [], False),
        ("workflows", [5], False),
    ],
)
def test_ingestion_guidance(monkeypatch, page, selection, guided):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return response([chunk({"role": "assistant", "content": "Done"}, "stop")])

    configure(monkeypatch, handler)
    turn = make_turn(
        "只查询记录", context={"page_type": page, "selected_ids": selection}
    )
    events = asyncio.run(collect(turn))

    assert events[-1].event == "done"
    body = requests[0]
    assert body["messages"][-1] == {"role": "user", "content": turn.prompt}
    hint = body["messages"][0]["content"].removeprefix(service.SYSTEM_PROMPT)
    if guided:
        assert "diagnose_download_ingestion" in hint
        assert "get_download_task" in hint
        assert ("order" in hint) == (len(selection) > 1)
        assert history.context_size(body["messages"], body["tools"]) <= 24796
    else:
        assert not hint


def test_access_before_provider(monkeypatch):
    provider = AsyncMock()
    allowed = AsyncMock(return_value=False)
    monkeypatch.setattr(service.AIProviderService, "resolve_model", provider)
    monkeypatch.setattr(service.AssistantSessionService, "allowed", allowed)
    turn = make_turn()
    turn.resource_ids = [5]

    events = asyncio.run(collect(turn))

    assert [event.event for event in events] == ["start", "error"]
    assert events[-1].data == {"code": "permission_denied"}
    allowed.assert_awaited_once_with([5], ADMIN)
    provider.assert_not_awaited()


def test_fragmented_tool_call(monkeypatch):
    requests = []
    streams = [
        response(
            [
                chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [call_delta(arguments='{"node_')],
                    }
                ),
                chunk(
                    {
                        "tool_calls": [
                            {"index": 0, "function": {"arguments": 'type":"ai"}'}}
                        ]
                    }
                ),
                chunk(finish="tool_calls"),
            ]
        ),
        response(
            [
                chunk({"role": "assistant", "content": "节点已读取"}),
                chunk(finish="stop"),
            ]
        ),
    ]

    def handler(request):
        requests.append(json.loads(request.content))
        return streams[len(requests) - 1]

    configure(monkeypatch, handler)
    events = asyncio.run(collect())

    assert [event.event for event in events] == [
        "start",
        "compacting",
        "compacting",
        "tool_start",
        "tool_result",
        "text_delta",
        "done",
    ]
    assert (
        next(event.data["ok"] for event in events if event.event == "tool_result")
        is True
    )
    assert events[-1].data["tool_calls"] == 1
    second = requests[1]["messages"]
    assert second[-2]["tool_calls"][0]["function"]["arguments"] == '{"node_type":"ai"}'
    assert second[-1]["role"] == "tool"
    assert second[-1]["tool_call_id"] == "call-one"
    assert json.loads(second[-1]["content"])["ok"] is True
    assert all(stream.is_closed for stream in streams)


@pytest.mark.parametrize(
    ("name", "arguments", "code"),
    [("save_workflow_draft", "{}", "forbidden"), ("get_workflow", "{}", "bad_request")],
)
def test_tool_failure_recovery(monkeypatch, name, arguments, code):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return response(
                [
                    chunk(
                        {
                            "role": "assistant",
                            "tool_calls": [call_delta(name, arguments)],
                        }
                    ),
                    chunk(finish="tool_calls"),
                ]
            )
        return response(
            [
                chunk({"role": "assistant", "content": "无法完成该操作"}),
                chunk(finish="stop"),
            ]
        )

    configure(monkeypatch, handler)
    events = asyncio.run(collect())

    result = next(event.data for event in events if event.event == "tool_result")
    assert result["error"]["code"] == code
    assert events[-1].event == "done"
    assert json.loads(requests[1]["messages"][-1]["content"])["ok"] is False


@pytest.mark.parametrize(
    ("status", "code", "waits"),
    [
        (401, "ai_auth_failed", []),
        (403, "ai_auth_failed", []),
        (429, "ai_rate_limited", [1, 2, 4]),
        (400, "ai_request_rejected", []),
        (500, "ai_request_failed", [1, 2, 4]),
        (302, "ai_request_failed", []),
    ],
)
def test_http_errors(monkeypatch, caplog, status, code, waits):
    requests = []
    sleep = AsyncMock()
    monkeypatch.setattr(service.asyncio, "sleep", sleep)

    def handler(request):
        requests.append(request)
        return httpx.Response(
            status,
            json={"error": {"message": "private upstream details"}},
            headers={"location": "https://other.test"},
        )

    configure(monkeypatch, handler)
    events = asyncio.run(collect())

    assert len(requests) == len(waits) + 1
    assert [call.args[0] for call in sleep.await_args_list] == waits
    assert events[-1].event == "error"
    assert events[-1].data == {"code": code}
    assert "private upstream" not in json.dumps(
        [event.model_dump() for event in events]
    )
    assert f"code={code} error=" in caplog.text and f"status={status}" in caplog.text
    assert "private upstream" not in caplog.text and "private-key" not in caplog.text


@pytest.mark.parametrize(
    ("replies", "waits", "error"),
    [
        ([(429, None), (503, None)], [1, 2], None),
        ([(429, "7")], [7], None),
        ([(429, "Wed, 21 Oct 2015 07:28:00 GMT"), (529, "nan")], [1, 2], None),
        ([(529, "20"), (529, "20")], [20], "ai_request_failed"),
        ([(429, "3600")], [], "ai_rate_limited"),
        ([(429, "inf")], [], "ai_rate_limited"),
    ],
)
def test_provider_retry(monkeypatch, replies, waits, error):
    requests = []
    sleep = AsyncMock()
    monkeypatch.setattr(service.asyncio, "sleep", sleep)
    refusals = [
        httpx.Response(
            status,
            headers={"Retry-After": delay} if delay else {},
            stream=EventStream([]),
        )
        for status, delay in replies
    ]

    def handler(request):
        requests.append((request.headers["Authorization"], request.content))
        if len(requests) <= len(refusals):
            return refusals[len(requests) - 1]
        return response([chunk({"role": "assistant", "content": "ok"}, "stop")])

    configure(monkeypatch, handler)
    events = asyncio.run(collect())

    assert [call.args[0] for call in sleep.await_args_list] == waits
    assert len(requests) == len(waits) + 1 and len(set(requests)) == 1
    assert all(refusal.is_closed for refusal in refusals)
    if error:
        assert events[-1].data == {"code": error}
    else:
        assert events[-1].event == "done"
        assert [e.data["text"] for e in events if e.event == "text_delta"] == ["ok"]


def test_unexpected_failure(monkeypatch, caplog):
    configure(monkeypatch, lambda _: pytest.fail("unexpected model request"))
    monkeypatch.setattr(
        service, "prepare_context", AsyncMock(side_effect=RuntimeError("broken index"))
    )
    events = asyncio.run(collect())

    assert events[-1].data == {"code": "ai_response_invalid"}
    record = next(r for r in caplog.records if "assistant.failed" in r.getMessage())
    assert record.levelname == "ERROR" and "status=None" in record.getMessage()
    assert record.exc_info and str(record.exc_info[1]) == "broken index"


@pytest.mark.parametrize(
    ("chunks", "code"),
    [
        ([chunk({"role": "assistant", "content": "partial"})], "ai_response_invalid"),
        (
            [chunk({"role": "assistant", "content": "partial"}, "length")],
            "ai_output_truncated",
        ),
        ([chunk({"role": "assistant"}, "content_filter")], "ai_output_refused"),
        ([chunk({"role": "assistant", "refusal": "no"}, "stop")], "ai_output_refused"),
        ([chunk({"role": "assistant"}, "stop")], "ai_response_invalid"),
        ([{}], "ai_response_invalid"),
    ],
)
def test_invalid_stream(monkeypatch, chunks, code):
    upstream = response(chunks)
    configure(monkeypatch, lambda _: upstream)
    events = asyncio.run(collect())

    assert events[-1].event == "error"
    assert events[-1].data["code"] == code
    assert upstream.is_closed


@pytest.mark.parametrize("preset", [AIProviderPreset.OPENAI, None])
def test_empty_refusal(monkeypatch, preset):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        delta = {"role": "assistant", "refusal": ""}
        if len(requests) == 1:
            calls = delta | {"content": "", "tool_calls": [call_delta()]}
            return response([chunk(calls), chunk(finish="tool_calls")])
        return response(
            [
                chunk(delta | {"content": ""}),
                chunk({"content": "ok", "refusal": ""}),
                chunk(finish="stop"),
            ]
        )

    configure(monkeypatch, handler, preset=preset)
    execute = AsyncMock(return_value={"ok": True, "data": {"items": []}})
    monkeypatch.setattr(service, "execute_tool", execute)
    events = asyncio.run(collect())

    assert [e.data["text"] for e in events if e.event == "text_delta"] == ["ok"]
    assert events[-1].event == "done"
    execute.assert_awaited_once()
    assert not any("refusal" in message for message in requests[-1]["messages"])


def test_keyless_client(monkeypatch):
    requests = []
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-key")
    monkeypatch.setenv("OPENAI_ADMIN_KEY", "unrelated-admin-key")
    monkeypatch.setenv("OPENAI_ORG_ID", "unrelated-org")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "unrelated-project")

    def handler(request):
        requests.append(request)
        return response([chunk({"role": "assistant", "content": "ok"}, "stop")])

    configure(monkeypatch, handler, secret=None, preset=AIProviderPreset.OLLAMA)
    events = asyncio.run(collect())

    assert events[-1].event == "done"
    assert not any("unrelated" in value for value in requests[0].headers.values())
    assert "authorization" not in requests[0].headers
    assert json.loads(requests[0].content)["max_tokens"] == 4096


@pytest.mark.parametrize("preset", [AIProviderPreset.DEEPSEEK, None])
def test_thinking_mode(monkeypatch, preset):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return response([chunk({"role": "assistant", "content": "ok"}, "stop")])

    configure(monkeypatch, handler, preset=preset)
    events = asyncio.run(collect())

    assert events[-1].event == "done"
    assert requests[0]["max_tokens"] == 4096
    if preset == AIProviderPreset.DEEPSEEK:
        assert requests[0]["thinking"] == {"type": "enabled"}
    else:
        assert "thinking" not in requests[0]
    assert "reasoning_effort" not in requests[0]


@pytest.mark.parametrize("preset", [*AIProviderPreset, None])
def test_reasoning_replay(monkeypatch, preset):
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return response(
                [
                    chunk({"role": "assistant", "reasoning_content": "private "}),
                    chunk({"reasoning_content": "protocol trace"}),
                    chunk({"content": "Read the schema."}),
                    chunk(
                        {
                            "tool_calls": [
                                call_delta(
                                    arguments='{"node_type":"http","include_examples":false}'
                                )
                            ]
                        },
                        "tool_calls",
                    ),
                ]
            )
        assert body["messages"][-2]["reasoning_content"] == "private protocol trace"
        assert body["messages"][-1]["tool_call_id"] == "call-one"
        return response([chunk({"role": "assistant", "content": "Done."}, "stop")])

    configure(monkeypatch, handler, preset=preset)
    events = asyncio.run(collect())

    assert events[-1].event == "done"
    assert len(requests) == 2
    assert "private protocol trace" not in json.dumps(
        [event.model_dump() for event in events]
    )


@pytest.mark.parametrize("preset", [AIProviderPreset.GOOGLE, None])
def test_thought_signature(monkeypatch, preset):
    requests = []
    metadata = {"google": {"thought_signature": "opaque-signature"}}

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            call = call_delta()
            call["extra_content"] = metadata
            return response(
                [
                    chunk(
                        {
                            "role": "assistant",
                            "extra_content": metadata,
                            "tool_calls": [call],
                        },
                        "tool_calls",
                    )
                ]
            )
        replay = body["messages"][-2]
        assert replay["extra_content"] == metadata
        assert replay["tool_calls"][0]["extra_content"] == metadata
        return response([chunk({"role": "assistant", "content": "Done."}, "stop")])

    configure(monkeypatch, handler, preset=preset)
    events = asyncio.run(collect())

    assert events[-1].event == "done"
    assert len(requests) == 2
    assert "opaque-signature" not in json.dumps(
        [event.model_dump() for event in events]
    )


def test_structured_reasoning(monkeypatch):
    requests = []
    fragments = [
        {
            "type": "reasoning.text",
            "text": text,
            "id": "reasoning-one",
            "format": "anthropic-claude-v1",
            "index": 0,
        }
        for text in ("private ", "protocol trace")
    ] + [
        {
            "type": "reasoning.encrypted",
            "data": "opaque-data",
            "id": "reasoning-two",
            "format": "anthropic-claude-v1",
            "index": 1,
        }
    ]

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return response(
                [
                    chunk({"role": "assistant", "reasoning": "private "}),
                    chunk({"reasoning": "protocol trace"}),
                    *[
                        chunk({"reasoning_details": [fragment]})
                        for fragment in fragments
                    ],
                    chunk({"tool_calls": [call_delta()]}, "tool_calls"),
                ]
            )
        replay = body["messages"][-2]
        assert replay["reasoning"] == "private protocol trace"
        assert replay["reasoning_details"] == fragments
        return response([chunk({"role": "assistant", "content": "Done."}, "stop")])

    configure(monkeypatch, handler, preset=AIProviderPreset.OPENROUTER)
    events = asyncio.run(collect())

    assert events[-1].event == "done"
    assert len(requests) == 2
    serialized = json.dumps([event.model_dump() for event in events])
    assert "private protocol trace" not in serialized
    assert "opaque-data" not in serialized


@pytest.mark.parametrize("allowance", [0, 65536, 8192])
@pytest.mark.parametrize("preset", [*AIProviderPreset, None])
def test_generation_budget(monkeypatch, allowance, preset):
    requests = []
    monkeypatch.setattr(
        service,
        "budgets",
        lambda _, authoring=False, **__: (32000, allowance if authoring else 4096),
    )

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return response(
                [
                    chunk(
                        {
                            "role": "assistant",
                            "tool_calls": [
                                call_delta(
                                    "get_workflow_reference",
                                    '{"topic":"html_indexer","include_nodes":true}',
                                )
                            ],
                        },
                        "tool_calls",
                    )
                ]
            )
        return response([chunk({"role": "assistant", "content": "Done."}, "stop")])

    configure(monkeypatch, handler, preset=preset)
    events = asyncio.run(collect())

    assert events[-1].event == "done"
    assert len(requests) == 2
    key = "max_completion_tokens" if preset == AIProviderPreset.OPENAI else "max_tokens"
    assert requests[0][key] == 4096
    if allowance:
        assert requests[1][key] == allowance
    else:
        assert "max_tokens" not in requests[1]
        assert "max_completion_tokens" not in requests[1]

    for request in requests:
        if preset == AIProviderPreset.DEEPSEEK:
            assert request["thinking"] == {"type": "enabled"}
        else:
            assert "thinking" not in request
            assert "reasoning_effort" not in request
    assert all(
        service.context_size(request["messages"], request["tools"]) <= 27904
        for request in requests
    )


@pytest.mark.parametrize(
    ("preset", "cloud_budget", "sent"),
    [
        (AIProviderPreset.DEEPSEEK, True, True),
        (AIProviderPreset.DEEPSEEK, False, False),
        (AIProviderPreset.OLLAMA, True, False),
        (None, True, False),
    ],
)
def test_cloud_budget(monkeypatch, preset, cloud_budget, sent):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return response([chunk({"role": "assistant", "content": "Done."}, "stop")])

    configure(monkeypatch, handler, preset=preset, cloud_budget=cloud_budget)
    # 30,000 bytes exceed the floor allowance alone and fit the hosted one
    events = asyncio.run(collect(make_turn("长" * 10000)))

    if sent:
        assert events[-1].event == "done"
        size = service.context_size(requests[0]["messages"], requests[0]["tools"])
        assert 27904 < size <= 59904
    else:
        assert events[-1].event == "error"
        assert events[-1].data == {"code": ErrorCode.ASSISTANT_CONTEXT_LIMIT}
        assert requests == []


@pytest.mark.parametrize(
    "partial", [{"content": "Partial"}, {"tool_calls": [call_delta()]}]
)
def test_thinking_partial_output(monkeypatch, partial):
    requests = []

    def handler(request):
        requests.append(request)
        return response(
            [
                chunk(
                    {"role": "assistant", "reasoning_content": "private", **partial},
                    "length",
                )
            ]
        )

    configure(monkeypatch, handler, preset=AIProviderPreset.DEEPSEEK)
    events = asyncio.run(collect())

    assert len(requests) == 1
    assert events[-1].data["code"] == "ai_output_truncated"
    assert not any(event.event == "tool_start" for event in events)


@pytest.mark.parametrize("size", [1, 7, 300])
@pytest.mark.parametrize("tag", ["tool_calls", "function_calls", "invoke"])
def test_protocol_text(monkeypatch, size, tag):
    content = f'\n<{tag}><invoke name="read_conversation_history"/></{tag}>'
    configure(
        monkeypatch,
        lambda _: response(
            [
                chunk({"content": content[i : i + size]})
                for i in range(0, len(content), size)
            ]
            + [chunk(finish="stop")]
        ),
    )
    execute = AsyncMock()
    monkeypatch.setattr(service, "execute_tool", execute)

    events = asyncio.run(collect())

    assert events[-1].data == {"code": "ai_response_invalid"}
    assert not any(event.event in {"text_delta", "tool_start"} for event in events)
    execute.assert_not_awaited()


@pytest.mark.parametrize("size", [1, 3, 300])
def test_native_protocol_text(monkeypatch, size):
    token = "\uff5c\uff5cDSML\uff5c\uff5c"
    content = f'\n\n<{token} calls>\n<{token} invoke name="x">'
    configure(
        monkeypatch,
        lambda _: response(
            [
                chunk({"content": content[i : i + size]})
                for i in range(0, len(content), size)
            ]
            + [chunk(finish="stop")]
        ),
    )

    events = asyncio.run(collect())

    assert events[-1].data == {"code": "ai_response_invalid"}
    assert not any(event.event == "text_delta" for event in events)


@pytest.mark.parametrize(
    "content",
    [
        "<div>HTML</div>",
        "```xml\n<tool_calls>example</tool_calls>\n```",
        "<tool_callsExample/>",
        "2 < 3",
    ],
)
def test_literal_markup(monkeypatch, content):
    configure(
        monkeypatch,
        lambda _: response(
            [chunk({"content": char}) for char in content] + [chunk(finish="stop")]
        ),
    )

    events = asyncio.run(collect())

    assert events[-1].event == "done"
    assert (
        "".join(event.data["text"] for event in events if event.event == "text_delta")
        == content
    )


def test_canvas_context_exhausted(monkeypatch):
    configure(
        monkeypatch,
        lambda _: response([chunk({"tool_calls": [call_delta()]}, "tool_calls")]),
    )
    prepare = AsyncMock(
        side_effect=[
            (
                [{"role": "user", "content": "Build the canvas"}],
                {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                False,
            ),
            KaloscopeException(ErrorCode.ASSISTANT_CONTEXT_LIMIT),
        ]
    )
    monkeypatch.setattr(service, "prepare_context", prepare)
    execute = AsyncMock(return_value={"ok": True, "data": {"sample": "x" * 40000}})
    monkeypatch.setattr(service, "execute_tool", execute)
    turn = make_turn(
        context={"page_type": "workflow_designer", "editable": True, "snapshot_id": 1}
    )

    events = asyncio.run(collect(turn))

    assert events[-1].data == {"code": "assistant_context_limit"}
    assert prepare.await_count == 2
    execute.assert_awaited_once()


@pytest.mark.parametrize(
    "code", [ErrorCode.ASSISTANT_CONTEXT_LIMIT, ErrorCode.ASSISTANT_COMPACTION_FAILED]
)
def test_canvas_final_reply(monkeypatch, code):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            call = call_delta("preview_workflow_draft")
            return response([chunk({"tool_calls": [call]}, "tool_calls")])
        return response([chunk({"role": "assistant", "content": "Kept."}, "stop")])

    configure(monkeypatch, handler)
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    prompt = [{"role": "user", "content": "Build the canvas"}]
    prepare = AsyncMock(
        side_effect=[
            (list(prompt), usage, False),
            KaloscopeException(code),
            (list(prompt), usage, True),
        ]
    )
    monkeypatch.setattr(service, "prepare_context", prepare)
    execute = AsyncMock(
        return_value={
            "ok": True,
            "data": {"proposal_snapshot_id": 9, "sample": "x" * 40000},
        }
    )
    monkeypatch.setattr(service, "execute_tool", execute)
    turn = make_turn(
        context={"page_type": "workflow_designer", "editable": True, "snapshot_id": 1}
    )

    events = asyncio.run(collect(turn))

    assert events[-1].event == "done", events[-1].data
    assert "tools" not in requests[-1] and "tool_choice" not in requests[-1]
    assert "tool-call syntax" in requests[-1]["messages"][-1]["content"]


@pytest.mark.parametrize(
    ("topic", "hidden"), [("html_indexer", True), ("json_indexer", False)]
)
def test_recipe_catalog(monkeypatch, topic, hidden):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return response(
                [
                    chunk(
                        {
                            "role": "assistant",
                            "tool_calls": [
                                call_delta(
                                    "get_workflow_reference",
                                    json.dumps({"topic": topic}),
                                )
                            ],
                        },
                        "tool_calls",
                    )
                ]
            )
        return response([chunk({"role": "assistant", "content": "ok"}, "stop")])

    configure(monkeypatch, handler)
    context = {
        "page_type": "workflow_designer",
        "resource_id": 7,
        "draft_version": 0,
        "editable": True,
        "snapshot_id": 3,
    }

    events = asyncio.run(collect(make_turn(context=context)))

    assert events[-1].event == "done"
    names = {tool["function"]["name"] for tool in requests[1]["tools"]}
    assert "preview_workflow_draft" in names and "list_workflows" not in names
    assert ("list_node_types" not in names) is hidden
    assert ("get_workflow" not in names) is hidden


@pytest.mark.parametrize("designer", [False, True])
def test_download_followup_tools(monkeypatch, designer):
    def handler(request):
        body = json.loads(request.content)
        names = {tool["function"]["name"] for tool in body["tools"]}
        assert ("validate_download_task" in names) is not designer
        assert ("create_download_task" in names) is not designer
        assert ("preview_workflow_draft" in names) is designer
        return response([chunk({"role": "assistant", "content": "ok"}, "stop")])

    configure(monkeypatch, handler)
    monkeypatch.setattr(
        service.AssistantSessionService,
        "reviewed",
        AsyncMock(return_value={"validate_download_task"}),
    )
    context = {"page_type": "workflow_designer"} if designer else None

    events = asyncio.run(collect(make_turn(context=context)))

    assert events[-1].event == "done"


def test_provider_failure(monkeypatch):
    configure(monkeypatch, lambda _: pytest.fail("unexpected upstream request"))
    monkeypatch.setattr(
        service.AIProviderService,
        "resolve_model",
        AsyncMock(side_effect=KaloscopeException(ErrorCode.AI_PROVIDER_DISABLED)),
    )
    events = asyncio.run(collect())

    assert events[-1].data == {"code": "ai_provider_disabled"}


def test_created_draft_ends_turn(monkeypatch):
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert len(requests) == 1
        return response(
            [
                chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [call_delta("create_workflow_draft")],
                    },
                    "tool_calls",
                )
            ]
        )

    configure(monkeypatch, handler)
    execute = AsyncMock(return_value={"ok": True, "data": {"workflow_id": 42}})
    monkeypatch.setattr(service, "execute_tool", execute)

    events = asyncio.run(collect(make_turn("Create an indexer for example.test.")))

    assert events[-1].event == "done"
    assert events[-1].data["tool_calls"] == 1
    assert len(requests) == 1
    execute.assert_awaited_once()
    assert next(e.data for e in events if e.event == "tool_result")["data"] == {
        "workflow_id": 42
    }


@pytest.mark.parametrize("limit", ["MAX_MODEL_TURNS", "MAX_TOOL_CALLS"])
def test_call_limits(monkeypatch, limit):
    requests = []
    monkeypatch.setattr(service, limit, 1)

    def handler(request):
        requests.append(request)
        return response(
            [
                chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [call_delta(id=f"call-{len(requests)}")],
                    }
                ),
                chunk(finish="tool_calls"),
            ]
        )

    configure(monkeypatch, handler)
    events = asyncio.run(collect())

    assert events[-1].data == {"code": "ai_assistant_limit"}
    assert sum(event.event == "tool_result" for event in events) == (
        0 if limit == "MAX_MODEL_TURNS" else 1
    )
    assert len(requests) == (1 if limit == "MAX_MODEL_TURNS" else 2)
    final = json.loads(requests[-1].content)
    assert "tools" not in final and "tool_choice" not in final


@pytest.mark.parametrize(
    ("limit", "value", "call_count"),
    [("MAX_MODEL_TURNS", 2, 1), ("MAX_TOOL_CALLS", 1, 1), ("MAX_TOOL_CALLS", 8, 8)],
)
def test_final_answer_at_limit(monkeypatch, limit, value, call_count):
    requests = []
    monkeypatch.setattr(service, limit, value)

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return response(
                [
                    chunk(
                        {
                            "role": "assistant",
                            "tool_calls": [
                                call_delta(id=f"call-{i}", index=i)
                                for i in range(call_count)
                            ],
                        }
                    ),
                    chunk(finish="tool_calls"),
                ]
            )
        assert "tools" not in body and "tool_choice" not in body
        assert body["messages"][-2]["role"] == "tool"
        assert body["messages"][-1]["role"] == "system"
        assert "remaining unknowns" in body["messages"][-1]["content"]

        return response(
            [
                chunk(
                    {"role": "assistant", "content": "Here are the known facts."},
                    "stop",
                )
            ]
        )

    configure(monkeypatch, handler)
    events = asyncio.run(collect())

    assert events[-1].event == "done"
    assert events[-1].data["tool_calls"] == call_count
    assert len(requests) == 2
    assert sum(event.event == "tool_result" for event in events) == call_count


@pytest.mark.parametrize("limit", ["MAX_CONTEXT_BYTES", "MAX_RESPONSE_BYTES"])
def test_byte_limits(monkeypatch, limit):
    monkeypatch.setattr(service, limit, 1)
    upstream = response([chunk({"role": "assistant", "content": "large"}, "stop")])
    configure(monkeypatch, lambda _: upstream)
    events = asyncio.run(collect())

    assert events[-1].data == {
        "code": "assistant_context_limit"
        if limit == "MAX_CONTEXT_BYTES"
        else "ai_assistant_limit"
    }
    if limit == "MAX_RESPONSE_BYTES":
        assert upstream.is_closed


def test_batch_limit(monkeypatch):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content)["messages"])
        ids = {1: range(10), 2: range(8, 10)}.get(len(requests))
        if ids is None:
            return response([chunk({"role": "assistant", "content": "ok"}, "stop")])
        calls = [call_delta(id=str(id), index=i) for i, id in enumerate(ids)]
        return response(
            [
                chunk({"role": "assistant", "tool_calls": calls}),
                chunk(finish="tool_calls"),
            ]
        )

    configure(monkeypatch, handler)
    execute = AsyncMock(return_value={"ok": True, "data": {}})
    monkeypatch.setattr(service, "execute_tool", execute)
    events = asyncio.run(collect())

    assert events[-1].event == "done", events[-1].data
    assert events[-1].data["tool_calls"] == execute.await_count == 10
    exchange = [m for m in requests[1] if m["role"] in {"assistant", "tool"}]
    kept = [str(i) for i in range(8)]
    assert [call["id"] for call in exchange[0]["tool_calls"]] == kept
    assert [message["tool_call_id"] for message in exchange[1:]] == kept
    # the model learns which work is still open, but only until it reacts
    assert requests[1][-1]["role"] == "system"
    assert "2 did not" in requests[1][-1]["content"]
    assert "did not" not in json.dumps(requests[2])


def test_stop_with_calls(monkeypatch):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content)["messages"])
        if len(requests) == 1:
            return response(
                [
                    chunk({"role": "assistant", "tool_calls": [call_delta()]}),
                    chunk(finish="stop"),
                ]
            )
        return response([chunk({"role": "assistant", "content": "ok"}, "stop")])

    configure(monkeypatch, handler)
    execute = AsyncMock(return_value={"ok": True, "data": {}})
    monkeypatch.setattr(service, "execute_tool", execute)
    events = asyncio.run(collect())

    assert events[-1].event == "done", events[-1].data
    execute.assert_awaited_once()
    assert requests[1][-1]["role"] == "tool"


def test_remaining_tool_budget(monkeypatch):
    requests = []
    monkeypatch.setattr(service, "MAX_TOOL_CALLS", 3)

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) <= 2:
            return response(
                [
                    chunk(
                        {
                            "role": "assistant",
                            "tool_calls": [
                                call_delta(id=f"batch-{len(requests)}-{i}", index=i)
                                for i in range(2)
                            ],
                        }
                    ),
                    chunk(finish="tool_calls"),
                ]
            )
        assert "tools" not in body and "tool_choice" not in body
        assert [
            item["tool_call_id"] for item in body["messages"] if item["role"] == "tool"
        ] == [
            "batch-1-0",
            "batch-1-1",
        ]
        assert "batch-2" not in json.dumps(body["messages"])

        return response(
            [chunk({"role": "assistant", "content": "Known facts only"}, "stop")]
        )

    configure(monkeypatch, handler)
    execute = AsyncMock(return_value={"ok": True, "data": {"count": 17}})
    monkeypatch.setattr(service, "execute_tool", execute)
    events = asyncio.run(collect())

    assert events[-1].event == "done"
    assert events[-1].data["tool_calls"] == 2
    assert execute.await_count == 2
    assert len(requests) == 3


def test_duplicate_call_ids(monkeypatch):
    upstream = response(
        [
            chunk(
                {
                    "role": "assistant",
                    "tool_calls": [call_delta(index=i) for i in range(2)],
                }
            ),
            chunk(finish="tool_calls"),
        ]
    )
    configure(monkeypatch, lambda _: upstream)
    execute = AsyncMock()
    monkeypatch.setattr(service, "execute_tool", execute)
    events = asyncio.run(collect())

    assert events[-1].data == {"code": "ai_response_invalid"}
    execute.assert_not_awaited()


def test_reused_upstream_id(monkeypatch):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) <= 2:
            return response(
                [
                    chunk({"role": "assistant", "tool_calls": [call_delta()]}),
                    chunk(finish="tool_calls"),
                ]
            )
        return response([chunk({"role": "assistant", "content": "done"}, "stop")])

    configure(monkeypatch, handler)
    events = asyncio.run(collect())

    assert events[-1].event == "done"
    assert events[-1].data["tool_calls"] == 2
    starts = [event.data["id"] for event in events if event.event == "tool_start"]
    results = [event.data["id"] for event in events if event.event == "tool_result"]
    assert starts == results
    assert len(set(starts)) == 2
    assert requests[1]["messages"][-1]["tool_call_id"] == "call-one"
    assert requests[2]["messages"][-1]["tool_call_id"] == "call-one"


@pytest.mark.parametrize(
    "arguments",
    [
        ('{"item_id":1,"section":"bad"}', '{ "section": "bad", "item_id": 1 }'),
        ("{broken", "{broken"),
    ],
)
def test_repeated_invalid_call(monkeypatch, arguments):
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) <= 2:
            call = call_delta("get_media_item", arguments[len(requests) - 1])
            return response(
                [chunk({"role": "assistant", "tool_calls": [call]}, "tool_calls")]
            )
        return response([chunk({"role": "assistant", "content": "未能读取"}, "stop")])

    configure(monkeypatch, handler)
    events = asyncio.run(collect())

    assert "tools" not in requests[-1] and "tool_choice" not in requests[-1]
    assert "tools" in requests[1]
    assert [e.data["error"]["code"] for e in events if e.event == "tool_result"] == [
        "bad_request",
        "bad_request",
    ]
    assert events[-1].event == "done"
    assert events[-1].data["tool_calls"] == 2


@pytest.mark.parametrize(
    ("batches", "finish_only"),
    [
        ([["bad"], ["changed"]], False),
        ([["bad"], ["new_page"]], False),
        ([["bad"], ["large"]], False),
        ([["large"], ["large"]], True),
        ([["bad"], ["bad", "status"], ["bad"]], False),
        ([["bad", "large"], ["large", "bad"]], True),
        ([["timeout"], ["timeout"]], False),
        ([["status"], ["status"]], False),
        ([["receipt"], ["receipt"]], False),
        ([["operation"], ["operation"]], False),
    ],
)
def test_tool_progress(monkeypatch, batches, finish_only):
    requests = []
    attempts = {
        "bad": ("get_download_task", {"task_id": 1}, "bad_request"),
        "changed": ("get_download_task", {"task_id": 2}, "bad_request"),
        "new_page": ("get_download_task", {"task_id": 1, "offset": 5}, "bad_request"),
        "large": ("get_download_task", {"task_id": 1}, "assistant_result_limit"),
        "timeout": ("get_download_task", {"task_id": 1}, "ai_timeout"),
        "status": ("get_download_task", {"task_id": 1}, None),
        "receipt": ("create_download_task", {"request_id": "prior"}, "bad_request"),
        "operation": ("get_plan_replacement", {"operation_id": "prior"}, "bad_request"),
    }
    results = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) > len(batches):
            return response([chunk({"role": "assistant", "content": "Done"}, "stop")])
        calls = []
        for i, key in enumerate(batches[len(requests) - 1]):
            name, args, error = attempts[key]
            calls.append(call_delta(name, json.dumps(args), id=f"call-{i}", index=i))
            results.append(
                {"ok": False, "error": {"code": error, "guidance": "Check inputs"}}
                if error
                else {"ok": True, "data": {"id": 1, "state": "downloading"}}
            )
        return response(
            [chunk({"role": "assistant", "tool_calls": calls}, "tool_calls")]
        )

    configure(monkeypatch, handler)
    execute = AsyncMock(side_effect=lambda *args, **kwargs: results.pop(0))
    monkeypatch.setattr(service, "execute_tool", execute)

    events = asyncio.run(collect())

    assert events[-1].event == "done"
    assert execute.await_count == sum(map(len, batches))
    assert "tool_choice" not in requests[-1]
    assert bool(requests[-1].get("tools")) is not finish_only


def test_deadline(monkeypatch):
    monkeypatch.setattr(service, "TURN_TIMEOUT", 1)
    upstream = response([chunk({"role": "assistant", "content": "partial"})], wait=True)
    configure(monkeypatch, lambda _: upstream)
    events = asyncio.run(collect())

    assert events[-1].data == {"code": "ai_timeout"}
    assert upstream.is_closed


@pytest.mark.parametrize("progress", [False, True])
def test_stream_heartbeats(monkeypatch, progress):
    class Heartbeats(EventStream):
        async def __aiter__(self):
            for _ in range(15):
                await asyncio.sleep(0.02)
                yield b": keep-alive\n\n"
                if progress:
                    yield EventStream([chunk({"content": "a"})]).payload
            async for part in super().__aiter__():
                yield part

    monkeypatch.setattr(service, "MODEL_TIMEOUT", 0.15)
    upstream = httpx.Response(
        200,
        headers={"Content-Type": "text/event-stream"},
        stream=Heartbeats([chunk({"role": "assistant", "content": "late"}, "stop")]),
    )
    configure(monkeypatch, lambda _: upstream)

    events = asyncio.run(collect())

    assert upstream.is_closed
    if progress:
        assert events[-1].event == "done"
    else:
        assert events[-1].data == {"code": "ai_timeout"}
        assert all(event.event != "text_delta" for event in events)


def test_cancel_model(monkeypatch):
    async def run():
        upstream = response(
            [chunk({"role": "assistant", "content": "partial"})], wait=True
        )
        configure(monkeypatch, lambda _: upstream)
        stream = upstream.stream
        assert isinstance(stream, EventStream)
        task = asyncio.create_task(collect())
        await asyncio.wait_for(stream.waiting.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert upstream.is_closed

    asyncio.run(run())


def test_close_paused_stream(monkeypatch):
    async def run():
        upstream = response(
            [chunk({"role": "assistant", "content": "partial"})], wait=True
        )
        configure(monkeypatch, lambda _: upstream)
        events = service.AssistantService.stream(make_turn(), ADMIN)

        assert (await anext(events)).event == "start"
        assert (await anext(events)).event == "compacting"
        assert (await anext(events)).event == "compacting"
        assert (await anext(events)).event == "text_delta"
        await events.aclose()

        assert upstream.is_closed

    asyncio.run(run())


def test_cancel_tool(monkeypatch):
    async def run():
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def execute(*_, **_context):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        upstream = response(
            [
                chunk({"role": "assistant", "tool_calls": [call_delta()]}),
                chunk(finish="tool_calls"),
            ]
        )
        configure(monkeypatch, lambda _: upstream)
        monkeypatch.setattr(service, "execute_tool", execute)
        task = asyncio.create_task(collect())
        await asyncio.wait_for(started.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set()
        assert upstream.is_closed

    asyncio.run(run())


def test_concurrent_accounts(monkeypatch):
    requests = []

    def handler(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if payload["messages"][-1]["role"] == "user":
            return response(
                [
                    chunk({"role": "assistant", "tool_calls": [call_delta()]}),
                    chunk(finish="tool_calls"),
                ]
            )
        result = json.loads(payload["messages"][-1]["content"])
        return response(
            [
                chunk(
                    {"role": "assistant", "content": str(result["data"]["account"])},
                    "stop",
                )
            ]
        )

    async def execute(name, arguments, user, **_context):
        await asyncio.sleep(0)
        return {"ok": True, "data": {"account": user.id}}

    configure(monkeypatch, handler)
    monkeypatch.setattr(service, "execute_tool", execute)

    async def run():
        return await asyncio.gather(
            collect(make_turn("conversation A"), make_user(1)),
            collect(make_turn("conversation B"), make_user(2)),
        )

    first, second = asyncio.run(run())
    assert first[0].data["turn_id"] != second[0].data["turn_id"]
    for events, account in ((first, 1), (second, 2)):
        assert events[-1].event == "done"
        assert (
            next(
                event.data["data"]["account"]
                for event in events
                if event.event == "tool_result"
            )
            == account
        )
        assert next(
            event.data["text"] for event in events if event.event == "text_delta"
        ) == str(account)
    for payload in requests:
        content = json.dumps(payload["messages"])
        assert ("conversation A" in content) != ("conversation B" in content)


@pytest.mark.parametrize(
    ("failure", "dials", "posts", "error"),
    [
        ("connect", 2, 1, None),
        ("timeout", 2, 1, None),
        ("offline", 2, 0, "ai_request_failed"),
        ("interrupted", 1, 1, "ai_request_failed"),
    ],
)
def test_provider_connection(monkeypatch, failure, dials, posts, error):
    configure(monkeypatch, lambda _: pytest.fail("unexpected mock request"))
    monkeypatch.setattr(network, "URLRule", Rules([]))
    body = EventStream(
        [chunk({"role": "assistant", "content": "ok"}), chunk(finish="stop")]
    ).payload
    header = (
        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
        b"Connection: close\r\n\r\n"
    )
    stream = httpcore.AsyncMockStream([header + body + b"data: [DONE]\n\n"])
    write = AsyncMock()
    monkeypatch.setattr(stream, "write", write)
    attempts = [httpcore.ConnectError(), stream]
    if failure == "timeout":
        attempts[0] = httpcore.ConnectTimeout()
    elif failure == "offline":
        attempts = [httpcore.ConnectError(), httpcore.ConnectError()]
    elif failure == "interrupted":
        attempts = [stream]
        monkeypatch.setattr(
            stream, "read", AsyncMock(side_effect=[header + body, httpcore.ReadError()])
        )
    dial = AsyncMock(side_effect=attempts)
    backend = httpcore.AsyncMockBackend([])
    monkeypatch.setattr(backend, "connect_tcp", dial)

    def transport(**options):
        client = network.NetworkTransport(**options)
        client._pool._network_backend = backend
        return client

    monkeypatch.setattr(service, "NetworkTransport", transport)
    events = asyncio.run(collect())

    assert dial.await_count == dials
    assert (
        sum(call.args[0].startswith(b"POST ") for call in write.await_args_list)
        == posts
    )
    if error:
        assert events[-1].event == "error" and events[-1].data["code"] == error
    else:
        assert events[-1].event == "done"
    if posts:
        assert [e.data["text"] for e in events if e.event == "text_delta"] == ["ok"]


def test_network_timeout(monkeypatch):
    def handler(request):
        raise httpx.ReadTimeout("private upstream details", request=request)

    configure(monkeypatch, handler)
    events = asyncio.run(collect())

    assert events[-1].data == {"code": "ai_timeout"}


def test_question_suspends_batch(monkeypatch):
    calls = [
        call_delta("create_download_task", id="write"),
        call_delta("ask_user", id="ask", index=1),
    ]
    configure(
        monkeypatch,
        lambda _: response(
            [chunk({"role": "assistant", "tool_calls": calls}, "tool_calls")]
        ),
    )
    execute = AsyncMock(
        return_value={"ok": True, "data": {"resources": [], "questions": []}}
    )
    monkeypatch.setattr(service, "execute_tool", execute)

    events = asyncio.run(collect(make_turn("Which plan?")))

    assert [e.data["name"] for e in events if e.event == "tool_start"] == ["ask_user"]
    assert events[-1].event == "done"
    execute.assert_awaited_once()


@pytest.mark.parametrize("subscription", [False, True])
def test_answer_never_approves(monkeypatch, subscription):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return response(
                [
                    chunk(
                        {
                            "role": "assistant",
                            "tool_calls": [call_delta("apply_download_plan_change")],
                        },
                        "tool_calls",
                    )
                ]
            )
        return response(
            [chunk({"role": "assistant", "content": "Preview required."}, "stop")]
        )

    configure(monkeypatch, handler)
    execute = AsyncMock()
    monkeypatch.setattr(service, "execute_tool", execute)
    turn = make_turn("同意")
    turn.request_id = "answer-" + "a" * 32
    order = SubscriptionIntent("帮我订阅《Lantern》", [turn.id], [], True)
    monkeypatch.setattr(
        service,
        "subscription_intent",
        AsyncMock(return_value=order if subscription else None),
    )

    events = asyncio.run(collect(turn))

    assert events[-1].event == "done"
    assert not next(e.data for e in events if e.event == "tool_result")["ok"]
    execute.assert_not_awaited()


@pytest.mark.parametrize("role", [UserRole.USER, UserRole.ADMIN])
def test_search_followup(monkeypatch, role):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return response([chunk({"role": "assistant", "content": "Done."}, "stop")])

    configure(monkeypatch, handler)
    monkeypatch.setattr(
        service.AssistantSessionService,
        "reviewed",
        AsyncMock(return_value={"search_indexer"}),
    )
    user = cast(UserInfo, SimpleNamespace(id=1, role=role))
    turn = make_turn(
        "重新查询我的收藏",
        context={"page_type": "web_search", "route": "/websearch/1", "workflow_id": 1},
    )
    result = asyncio.run(collect(turn, user))[-1]
    if role == UserRole.USER:
        assert result.event == "error" and result.data["code"] == "forbidden"
        assert not requests
        return
    assert result.event == "done"
    assert {item["function"]["name"] for item in requests[0]["tools"]} >= {
        "list_indexer_favorites",
        "set_indexer_favorite",
        "search_indexer",
    }


def test_device_handoff(monkeypatch):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        assert len(requests) == 1
        return response(
            [
                chunk(
                    {
                        "role": "assistant",
                        "tool_calls": [
                            call_delta(
                                "navigate", '{"page":"play_video","resource_id":7}'
                            )
                        ],
                    },
                    "tool_calls",
                )
            ]
        )

    configure(monkeypatch, handler)
    monkeypatch.setattr(
        service,
        "execute_tool",
        AsyncMock(
            return_value={
                "ok": True,
                "data": {
                    "target": {"page": "play_video", "resource_id": 7},
                    "library_id": 1,
                    "path": "/medialibs/1/7",
                },
            }
        ),
    )
    events = asyncio.run(collect(make_turn("播放选中的影片")))
    assert events[-1].event == "done"
    assert not any(event.event == "text_delta" for event in events)
    assert (
        next(
            event.data["data"] for event in events if event.event == "tool_result"
        ).get("device_outcome")
        is None
    )
