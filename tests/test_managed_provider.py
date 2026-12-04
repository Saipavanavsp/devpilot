import pytest
from pydantic import BaseModel, Field

from devpilot.agent import REPEATED, Agent
from devpilot.config import Settings
from devpilot.orchestration.state import Classification, Diagnosis, ModelReview, Plan, Research
from devpilot.providers import make_managed_provider
from devpilot.providers.base import ModelTurn, ProviderError, ToolOutput
from devpilot.providers.errors import (
    AuthenticationError,
    InvalidRequestError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    QuotaExhaustedError,
    RateLimitedError,
    normalize_error,
)
from devpilot.providers.managed import Budget, BudgetExceededError, ManagedProvider, Target
from devpilot.providers.ollama import ELIDED, KEPT_TOOL_RESULTS, OllamaProvider
from devpilot.providers.structured import StructuredOutputError, ask, strict_schema
from devpilot.runlog import RunLog
from devpilot.tools import ToolExecutor
from devpilot.usage import Usage
from tests.fakes import claude_provider, response, tool_use


class StatusError(Exception):
    def __init__(self, status: int, message: str = "") -> None:
        super().__init__(message)
        self.status_code = status


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (StatusError(429), RateLimitedError),
        (StatusError(400, "Your credit balance is too low"), QuotaExhaustedError),
        (StatusError(429, "quota GenerateRequestsPerDay exceeded"), QuotaExhaustedError),
        (StatusError(401), AuthenticationError),
        (StatusError(400), InvalidRequestError),
        (StatusError(529), ProviderUnavailableError),
        (TimeoutError("read timed out"), ProviderTimeoutError),
        (ConnectionError("refused"), ProviderUnavailableError),
        (ProviderError("odd"), ProviderError),
    ],
)
def test_errors_are_normalised(error, expected):
    assert type(normalize_error(error)) is expected


class Scripted:
    def __init__(self, *results) -> None:
        self.results = list(results)
        self.calls = 0

    def complete_json(self, system, prompt, schema):
        self.calls += 1
        self.prompt = prompt
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result, Usage(input_tokens=1_000_000)

    def start(self, system, tools, message):
        return self

    def send(self):
        text, usage = self.complete_json("", "", {})
        return ModelTurn(text, [], "end_turn", usage)

    def add_user_message(self, text): ...


def managed(*providers, max_retries=2, budget=None):
    records = []
    targets = [Target("anthropic", "claude-sonnet-5-5", p) for p in providers]
    provider = ManagedProvider(
        targets, budget or Budget(100, 10**9), "coder", max_retries, records.append, lambda _: None
    )
    return provider, records


def test_transient_errors_are_retried_and_recorded():
    provider, records = managed(Scripted(StatusError(503), "{}"))

    assert provider.complete_json("", "", {})[0] == "{}"
    assert [(r.retries, r.error is None) for r in records] == [(0, False), (1, True)]
    assert records[1].cost_usd == pytest.approx(2.0)
    assert provider.budget.cost_usd == pytest.approx(2.0)


def test_permanent_errors_are_not_retried():
    inner = Scripted(StatusError(400, "bad schema"))
    provider, _ = managed(inner)

    with pytest.raises(InvalidRequestError):
        provider.complete_json("", "", {})
    assert inner.calls == 1


def test_fallback_is_used_only_for_provider_faults():
    first, second = Scripted(StatusError(401)), Scripted("{}")
    provider, _ = managed(first, second)
    assert provider.complete_json("", "", {})[0] == "{}"

    provider, _ = managed(Scripted(StatusError(400)), untouched := Scripted("{}"))
    with pytest.raises(InvalidRequestError):
        provider.complete_json("", "", {})
    assert untouched.calls == 0


def test_a_started_conversation_never_switches_models():
    first, second = Scripted("hello", StatusError(401)), Scripted("other model")
    provider, _ = managed(first, second)
    conversation = provider.start("", [], "task")

    assert conversation.send().text == "hello"
    with pytest.raises(AuthenticationError):
        conversation.send()
    assert second.calls == 0


def test_there_is_no_fallback_unless_configured():
    settings = Settings(anthropic_api_key="k", github_token=None)
    assert len(make_managed_provider(settings, Budget(1, 1), provider=Scripted()).targets) == 1

    both = Settings(
        anthropic_api_key="k", github_token=None, fallback_provider="ollama", fallback_model="m"
    )
    targets = make_managed_provider(both, Budget(1, 1), provider=Scripted()).targets
    assert [target.name for target in targets] == ["anthropic", "ollama"]


def test_budget_stops_the_next_call():
    inner = Scripted("{}", "{}")
    provider, _ = managed(inner, budget=Budget(max_cost_usd=1.0, max_tokens=10**9))
    provider.complete_json("", "", {})

    with pytest.raises(BudgetExceededError):
        provider.for_agent("tester").complete_json("", "", {})
    assert inner.calls == 1


class Item(BaseModel):
    name: str = Field(max_length=5)


class Answer(BaseModel):
    items: list[Item] = Field(default=[], max_length=2)


def test_schema_is_inlined_and_strict():
    assert strict_schema(Answer) == {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["items"],
        "additionalProperties": False,
    }


@pytest.mark.parametrize("model", [Classification, Research, Plan, ModelReview, Diagnosis])
def test_agent_schemas_have_no_references(model):
    assert "$" not in str(strict_schema(model))


def test_invalid_answers_are_sent_back_once():
    provider = Scripted('{"items": [{"name": "too long"}]}', '```json\n{"items": []}\n```')
    assert ask(provider, "", "question", Answer).items == []
    assert "rejected" in provider.prompt

    with pytest.raises(StructuredOutputError):
        ask(Scripted("nope", "nope"), "", "question", Answer)


def test_agent_is_told_when_it_repeats_a_failing_call(tmp_path, fake_sandbox):
    bad = ("edit_file", {"path": "a.py", "old_text": "missing", "new_text": "x"})
    (tmp_path / "a.py").write_text("value = 1\n")
    provider, client = claude_provider([response(tool_use(bad[0], **bad[1])) for _ in range(3)])
    settings = Settings(anthropic_api_key="k", github_token=None, runs_dir=tmp_path / "runs")
    log = RunLog(settings.runs_dir, task="t", model="m")

    Agent(provider, settings, ToolExecutor(tmp_path, fake_sandbox), log, max_steps=3).run("t", [])

    results = [call["messages"][-1]["content"][0]["content"] for call in client.calls[1:]]
    assert REPEATED not in results[0] and REPEATED in results[1]


def test_old_tool_results_are_elided_before_the_context_overflows():
    sent = []

    def post(path, body):
        sent.append([dict(message) for message in body["messages"]])
        call = {"function": {"name": "read_file", "arguments": {"path": "a"}}}
        return {"message": {"content": "", "tool_calls": [call]}, "done_reason": "stop"}

    conversation = OllamaProvider(post, "m", num_ctx=16_384).start("rules", [], "task")
    for _ in range(8):
        turn = conversation.send()
        conversation.add_tool_results([ToolOutput(turn.tool_calls[0], "x" * 8_000)])
    conversation.send()

    last = sent[-1]
    results = [message["content"] for message in last if message["role"] == "tool"]
    assert last[0]["content"] == "rules" and last[1]["content"] == "task"
    assert ELIDED in results and ELIDED not in results[-KEPT_TOOL_RESULTS:]
