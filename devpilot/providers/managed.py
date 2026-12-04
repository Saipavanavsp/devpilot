"""A provider wrapper that adds budget checks, retries, call records and opt-in fallback."""

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from devpilot.config import Settings, price_for
from devpilot.providers.base import (
    Conversation,
    ModelTurn,
    Provider,
    ProviderError,
    ToolOutput,
    ToolSpec,
)
from devpilot.providers.errors import (
    AuthenticationError,
    QuotaExhaustedError,
    TransientProviderError,
    normalize_error,
)
from devpilot.usage import Usage

MAX_BACKOFF_SECONDS = 30.0


class BudgetExceededError(Exception):
    """The task used up its cost or token budget."""


@dataclass(frozen=True)
class CallRecord:
    agent: str
    provider: str
    model: str
    usage: Usage
    cost_usd: float
    latency_ms: int
    retries: int
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Budget:
    """Spending of one task across all its agents and models."""

    max_cost_usd: float
    max_tokens: int
    usage: Usage = field(default_factory=Usage)
    cost_usd: float = 0.0

    @classmethod
    def from_settings(cls, settings: Settings) -> "Budget":
        return cls(settings.max_cost_usd, settings.max_tokens)

    def add(self, usage: Usage, cost: float) -> None:
        self.usage.add(usage)
        self.cost_usd += cost

    @property
    def exceeded(self) -> bool:
        return self.cost_usd >= self.max_cost_usd or self.usage.total_tokens >= self.max_tokens

    def check(self) -> None:
        if self.exceeded:
            raise BudgetExceededError(
                f"Budget exhausted: ${self.cost_usd:.4f} of ${self.max_cost_usd:.2f}, "
                f"{self.usage.total_tokens:,} of {self.max_tokens:,} tokens."
            )


@dataclass(frozen=True)
class Target:
    """A provider with the names used for pricing and reporting."""

    name: str
    model: str
    provider: Provider


@dataclass
class ManagedProvider:
    """Wraps one or more targets. Targets after the first are used only if the user configured them.

    Retries cover transient errors. Fallback covers errors that retrying can't fix, and happens only
    before a conversation has started, because message history is kept in the provider's own format.
    """

    targets: list[Target]
    budget: Budget
    agent: str = "agent"
    max_retries: int = 2
    on_call: Callable[[CallRecord], None] | None = None
    sleep: Callable[[float], None] = time.sleep

    def for_agent(self, agent: str) -> "ManagedProvider":
        return ManagedProvider(
            self.targets, self.budget, agent, self.max_retries, self.on_call, self.sleep
        )

    def call(self, target: Target, request: Callable[[], Any], usage_of: Callable[[Any], Usage]):
        """Run one request with the budget check, retries and a record of the outcome."""
        self.budget.check()
        attempt = 0
        while True:
            started = time.perf_counter()
            try:
                result = request()
            except Exception as exc:
                error = normalize_error(exc)
                retry = isinstance(error, TransientProviderError) and attempt < self.max_retries
                self._record(target, Usage(), started, attempt, f"{type(error).__name__}: {error}")
                if not retry:
                    raise error from exc
                self.sleep(min(2.0 * 2**attempt, MAX_BACKOFF_SECONDS))
                attempt += 1
                continue
            self._record(target, usage_of(result), started, attempt, None)
            return result

    def _record(
        self, target: Target, usage: Usage, started: float, retries: int, error: str | None
    ) -> None:
        cost = usage.cost(price_for(target.name, target.model))
        self.budget.add(usage, cost)
        if self.on_call is not None:
            latency = int((time.perf_counter() - started) * 1000)
            self.on_call(
                CallRecord(
                    self.agent, target.name, target.model, usage, cost, latency, retries, error
                )
            )

    def with_fallback(self, request: Callable[[Target], Any]) -> Any:
        """Try each configured target in order; only provider faults move on to the next."""
        for index, target in enumerate(self.targets):
            try:
                return request(target)
            except (TransientProviderError, AuthenticationError, QuotaExhaustedError):
                if index == len(self.targets) - 1:
                    raise
        raise ProviderError("No model provider is configured.")

    def start(self, system: str, tools: list[ToolSpec], message: str) -> "ManagedConversation":
        return ManagedConversation(self, system, tools, message)

    def complete_json(self, system: str, prompt: str, schema: dict[str, Any]) -> tuple[str, Usage]:
        return self.with_fallback(
            lambda target: self.call(
                target,
                lambda: target.provider.complete_json(system, prompt, schema),
                lambda result: result[1],
            )
        )


class ManagedConversation:
    def __init__(
        self, owner: ManagedProvider, system: str, tools: list[ToolSpec], message: str
    ) -> None:
        self._owner = owner
        self._opening = (system, tools, message)
        self._target: Target | None = None
        self._inner: Conversation | None = None

    def _send(self, target: Target, conversation: Conversation) -> ModelTurn:
        return self._owner.call(target, conversation.send, lambda turn: turn.usage)

    def send(self) -> ModelTurn:
        if self._inner is not None and self._target is not None:
            return self._send(self._target, self._inner)

        def open_on(target: Target) -> ModelTurn:
            conversation = target.provider.start(*self._opening)
            turn = self._send(target, conversation)
            self._target, self._inner = target, conversation
            return turn

        return self._owner.with_fallback(open_on)

    def add_tool_results(self, outputs: list[ToolOutput]) -> None:
        if self._inner is None:
            raise ProviderError("The conversation has not started.")
        self._inner.add_tool_results(outputs)

    def add_user_message(self, text: str) -> None:
        if self._inner is None:
            raise ProviderError("The conversation has not started.")
        self._inner.add_user_message(text)
