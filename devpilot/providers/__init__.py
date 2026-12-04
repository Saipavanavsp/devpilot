from collections.abc import Callable
from dataclasses import replace

from devpilot.config import Settings
from devpilot.providers.base import (
    Conversation,
    ModelTurn,
    Provider,
    ProviderError,
    ToolCall,
    ToolOutput,
)
from devpilot.providers.managed import Budget, CallRecord, ManagedProvider, Target

__all__ = [
    "Conversation",
    "ModelTurn",
    "Provider",
    "ProviderError",
    "ToolCall",
    "ToolOutput",
    "make_managed_provider",
    "make_provider",
]


def make_provider(settings: Settings) -> Provider:
    # Imported lazily so only the SDK for the configured provider has to load.
    if settings.provider == "ollama":
        from devpilot.providers.ollama import OllamaProvider

        return OllamaProvider.from_url(
            settings.ollama_url, settings.model, settings.effort, settings.ollama_num_ctx
        )
    api_key = settings.require_api_key()
    if settings.provider == "gemini":
        from devpilot.providers.gemini import GeminiProvider

        return GeminiProvider.from_key(api_key, settings.model, settings.effort)
    from devpilot.providers.claude import ClaudeProvider

    return ClaudeProvider.from_key(api_key, settings.model, settings.effort)


def make_managed_provider(
    settings: Settings,
    budget: Budget,
    on_call: Callable[[CallRecord], None] | None = None,
    provider: Provider | None = None,
) -> ManagedProvider:
    """The configured provider, plus the fallback if (and only if) the user configured one."""
    targets = [Target(settings.provider, settings.model, provider or make_provider(settings))]
    if settings.fallback_provider and settings.fallback_model:
        other = replace(
            settings, provider=settings.fallback_provider, model=settings.fallback_model
        )
        targets.append(Target(other.provider, other.model, make_provider(other)))
    return ManagedProvider(
        targets, budget, max_retries=settings.provider_max_retries, on_call=on_call
    )
