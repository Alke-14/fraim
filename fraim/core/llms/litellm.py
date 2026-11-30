# SPDX-License-Identifier: MIT
# Copyright (c) 2025 Resourcely Inc.

"""A wrapper around litellm"""

import asyncio
import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Protocol, Self, cast

import litellm
from litellm import ChatCompletionThinkingBlock, CustomStreamWrapper, ModelResponse
from litellm.types.utils import ChatCompletionMessageToolCall

from fraim.core.history import EventRecord, History
from fraim.core.llms.base import BaseLLM
from fraim.core.llms.cache import LLMCache
from fraim.core.llms.exceptions import AIUsageCapError
from fraim.core.llms.fallback import AllProvidersFailedError, ProviderAttempt, ProviderHealth, is_provider_failure
from fraim.core.messages import AssistantMessage, Function, Message, ToolCall
from fraim.core.messages.message import ThinkingBlock
from fraim.core.tools import BaseTool, execute_tool_calls
from fraim.core.utils.retry.http import is_quota_cap_error, should_retry_request as should_retry_http_request
from fraim.core.utils.retry.tenacity import with_retry


# Configure LiteLLM on module import
def _configure_litellm() -> None:
    # Allow LiteLLM to modify completion paramters to paper over
    # differences across the various providers. For example,
    # OpenAI allows a null "tools" parameter, while Anthropic requires
    # an empty list instead.
    litellm.modify_params = True
    logger = logging.getLogger(__name__)

    # Silence LiteLLM loggers
    litellm_loggers = [
        "httpx",
        "litellm",
        "LiteLLM",
        "LiteLLM Proxy",
        "LiteLLM Router",
        "litellm.proxy",
        "litellm.completion",
        "litellm.utils",
        "litellm.llms",
        "litellm.router",
        "litellm.cost_calculator",
        "litellm.utils.cost_calculator",
        "litellm.main",
    ]

    for logger_name in litellm_loggers:
        logger = logging.getLogger(logger_name)
        logger.setLevel(logging.ERROR)


_configure_litellm()

logger = logging.getLogger(__name__)


class Config(Protocol):
    """Subset of configuration needed to construct a LiteLLM instance"""

    model: str
    temperature: float


class LiteLLM(BaseLLM):
    """A wrapper around LiteLLM"""

    def __init__(
        self,
        model: str,
        additional_model_params: dict[str, Any] | None = None,
        max_tool_iterations: int = 25,
        tools: Iterable[BaseTool] | None = None,
        max_retries: int = 2,
        base_delay: float = 1.0,
        max_delay: float = 120.0,
        fallback_models: Sequence[str] | None = None,
        fallback_model_params: Mapping[str, dict[str, Any]] | None = None,
        provider_health: ProviderHealth | None = None,
    ):
        self.model = model
        self.additional_model_params = additional_model_params or {}
        # Provider fallback: if `model` can't serve a request, try these in order. Duplicates and the primary
        # model are dropped so the chain never retries the same model twice.
        self.fallback_models: list[str] = list(dict.fromkeys(m for m in (fallback_models or []) if m and m != model))
        # Per-model parameter overrides (e.g. a different temperature requirement for a fallback model)
        self.fallback_model_params = dict(fallback_model_params or {})
        # Shared with copies made by with_tools() so a dead provider stays skipped across the whole run
        self.provider_health = provider_health or ProviderHealth()

        self.max_tool_iterations = max_tool_iterations
        if self.max_tool_iterations < 0:
            raise ValueError("max_tool_iterations must be a non-negative integer")

        self.tools = list(tools) if tools else []
        self.tools_dict = {tool.name: tool for tool in self.tools}
        self.tools_schema = [tool.to_openai_schema() for tool in self.tools]

        # Retry configuration
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.max_delay = max_delay

        # LLM response caching
        self.cache = LLMCache()

        # Cost tracking (with lock for thread-safe updates)
        self.total_cost = 0.0
        self._cost_lock = asyncio.Lock()

    def with_tools(self, tools: Iterable[BaseTool], max_tool_iterations: int | None = None) -> Self:
        if max_tool_iterations is None:
            max_tool_iterations = self.max_tool_iterations

        return self.__class__(
            model=self.model,
            additional_model_params=self.additional_model_params,
            max_tool_iterations=max_tool_iterations,
            tools=tools,
            max_retries=self.max_retries,
            base_delay=self.base_delay,
            max_delay=self.max_delay,
            fallback_models=self.fallback_models,
            fallback_model_params=self.fallback_model_params,
            provider_health=self.provider_health,
        )

    @property
    def models(self) -> list[str]:
        """The full chain of models, primary first."""
        return [self.model, *self.fallback_models]

    def _candidate_models(self) -> list[str]:
        """Models to try for the next request, in order.

        Models that are known to be unavailable are skipped so a dead provider isn't retried (with full backoff)
        for every request. If nothing looks available, retry the ones that merely cooled down after a transient
        failure, but never one that failed permanently (quota, credentials, unknown model).
        """
        if not self.fallback_models:
            return [self.model]

        health = self.provider_health
        available = [m for m in self.models if health.is_available(m)]
        if available:
            return available
        return [m for m in self.models if not health.is_permanently_unavailable(m)]

    def _quota_error(self, exc: BaseException, model: str) -> AIUsageCapError:
        provider = getattr(exc, "llm_provider", "") or (model.split("/")[0] if "/" in model else "")
        model_name = model or getattr(exc, "model", "")
        err_msg = getattr(exc, "message", "") or str(exc)
        return AIUsageCapError(message=err_msg, provider=provider, model=model_name, details=str(exc))

    async def _complete_with_fallback(
        self, history: History, messages: list[Message], use_tools: bool
    ) -> ModelResponse:
        """Make one completion request, falling back through the configured models if a provider fails.

        With no fallback models configured this behaves exactly like a single retried call: a hard quota cap is
        raised as AIUsageCapError and any other error propagates unchanged.
        """
        candidates = self._candidate_models()
        attempts: list[ProviderAttempt] = []

        for index, model in enumerate(candidates):
            completion_params = self._prepare_completion_params(messages=messages, use_tools=use_tools, model=model)

            logging.getLogger().debug(f"LLM request: {completion_params}")

            completion = self.cache(
                with_retry(
                    acompletion_text,
                    max_retries=self.max_retries,
                    base_delay=self.base_delay,
                    max_delay=self.max_delay,
                    retry_predicate=should_retry_acompletion,
                )
            )

            try:
                response = await completion(**completion_params)
            except Exception as exc:
                if not self.fallback_models:
                    # No fallback configured: original behavior.
                    if is_quota_cap_error(exc):
                        raise self._quota_error(exc, model) from exc
                    raise
                if not _should_fall_back(exc):
                    # The problem is our request or our code, not the provider; another model won't help.
                    raise

                self.provider_health.record_failure(model, exc)
                attempts.append(ProviderAttempt(model=model, error=exc))

                remaining = candidates[index + 1 :]
                if remaining:
                    reason = ProviderAttempt(model=model, error=exc).summary()
                    logger.warning(f"LLM provider failed, falling back to {remaining[0]}. {reason}")
                    history.append_record(EventRecord(description=f"{model} unavailable, trying {remaining[0]}"))
                continue

            self.provider_health.record_success(model)
            if attempts:
                logger.info(f"Request served by fallback model {model} after {len(attempts)} failed attempt(s)")
            return cast("ModelResponse", response)

        # Every candidate failed (or none were available). Include models skipped earlier because they were
        # already known to be down, so the error explains the whole chain.
        tried = {a.model for a in attempts}
        for model in self.models:
            last_error = self.provider_health.last_error(model)
            if model not in tried and last_error is not None:
                attempts.append(ProviderAttempt(model=model, error=last_error))
        raise AllProvidersFailedError(attempts) from (attempts[-1].error if attempts else None)

    async def _run_once(
        self, history: History, messages: list[Message], use_tools: bool
    ) -> tuple[ModelResponse, list[Message], bool]:
        """Execute one completion call and return response + updated messages + tools_executed flag.

        Returns:
            Tuple of (response, updated_messages, tools_executed)
        """
        thought_record = EventRecord(description="Thinking...")
        history.append_record(thought_record)

        response = await self._complete_with_fallback(history, messages, use_tools)

        thought_record.description = f"Thought for {thought_record.elapsed_seconds():.0f} seconds."

        # Calculate and track cost for this completion
        try:
            cost = litellm.completion_cost(completion_response=response)  # type: ignore
            async with self._cost_lock:
                self.total_cost += cost
            await history.add_cost(cost)
            logging.getLogger().debug(f"LLM cost: ${cost:.6f}, Total cost so far: ${self.total_cost:.6f}")
        except Exception as e:
            logging.getLogger().warning(f"Failed to calculate completion cost: {e!s}")

        message = response.choices[0].message  # type: ignore
        message_content = message.content or ""

        logging.getLogger().debug(f"LLM response: {message_content}")

        thinking_blocks = _convert_thinking_blocks(getattr(message, "thinking_blocks", []))
        tool_calls = _convert_tool_calls(getattr(message, "tool_calls", []))

        if len(tool_calls) == 0:
            # Final response. Don't log to history.
            return response, messages, False

        if message_content:
            history.append_record(EventRecord(description=message_content))

        # Execute tools using pre-built tools dictionary
        tool_messages = await execute_tool_calls(history, tool_calls, self.tools_dict)

        # Create assistant message with tool calls
        assistant_message = AssistantMessage(
            content=message_content, tool_calls=tool_calls, thinking_blocks=thinking_blocks
        )

        # Add assistant message and tool responses to conversation
        updated_messages = messages + [assistant_message] + tool_messages

        return response, updated_messages, True

    async def run(self, history: History, messages: list[Message]) -> ModelResponse:
        """Run completion with optional tool support, handling multiple iterations."""
        current_messages = messages.copy()

        for iteration in range(self.max_tool_iterations + 1):
            # Don't provide tools on the final iteration to force a final response
            use_tools = iteration < self.max_tool_iterations

            response, current_messages, tools_executed = await self._run_once(history, current_messages, use_tools)

            if not tools_executed:
                return response
        # In theory, we would never get here... But Gemini 2.5 doesn't always respect `use_tools = False` on
        # the final iteration. Our intent is to force a final answer, but sometimes it returns another tool call.
        # So let's loop a few more times --- still with use_tools = False` --- to give a chance for a final answer.
        EXTRA_ITERATIONS = 3
        for _ in range(EXTRA_ITERATIONS):
            response, current_messages, tools_executed = await self._run_once(history, current_messages, False)
            if not tools_executed:
                return response
        # Still no final answer, so give up with an error.
        raise Exception(f"LLM failed to return a final answer after {EXTRA_ITERATIONS} extra attempts")

    def _prepare_completion_params(
        self, messages: list[Message], use_tools: bool, model: str | None = None
    ) -> dict[str, Any]:
        """Prepare parameters for litellm.acompletion call.

        Args:
            messages: The conversation so far
            use_tools: Whether to offer tools on this request
            model: Model to call. Defaults to the primary model; pass a fallback model to build its request.
        """
        model = model or self.model

        # Convert Pydantic Message objects to dictionaries for LiteLLM compatibility
        messages_dict = [message.model_dump() for message in messages]

        if model != self.model:
            # Thinking blocks carry provider-specific signatures and are only valid for the model that produced
            # them, so don't replay them to a fallback model.
            for message_dict in messages_dict:
                message_dict.pop("thinking_blocks", None)

        params = {
            "model": model,
            "messages": messages_dict,
            **self.additional_model_params,
            **self.fallback_model_params.get(model, {}),
        }

        if use_tools:
            params["tools"] = self.tools_schema
        else:
            params["tools"] = []
            params["tool_choice"] = "none"

        return params


def _convert_thinking_blocks(raw_thinking_blocks: list[ChatCompletionThinkingBlock] | None) -> list[ThinkingBlock]:
    """Convert raw LiteLLM thinking blocks to our Pydantic ThinkingBlock models."""
    if raw_thinking_blocks is None:
        return []

    return [
        ThinkingBlock(type=tb["type"], thinking=tb["thinking"], signature=tb["signature"]) for tb in raw_thinking_blocks
    ]


def _convert_tool_calls(raw_tool_calls: list[ChatCompletionMessageToolCall] | None) -> list[ToolCall]:
    """Convert raw LiteLLM tool calls to our Pydantic ToolCall models.

    Args:
        raw_tool_calls: Raw tool calls from LiteLLM response

    Returns:
        List of Pydantic ToolCall models
    """
    if raw_tool_calls is None:
        return []

    return [
        ToolCall(
            id=tc.id, function=Function(name=tc.function.name or "", arguments=tc.function.arguments), type="function"
        )
        for tc in raw_tool_calls
    ]


class MalformedModelResponseError(ValueError):
    """An error raised when a model response is malformed"""


async def acompletion_text(**kwargs: Any) -> ModelResponse:
    """
    Wrapper around litellm.acompletion that validates the response has the expected shape for a non-streaming
    text completion response.

    This is needed because some model providers (e.g., Google Gemini 2.5) can return
    200 HTTP responses with malformed response objects that lack the expected 'choices' array.

    Args:
        **kwargs: Arguments to pass to litellm.acompletion

    Returns:
        ModelResponse with guaranteed valid text completion structure

    Raises:
        MalformedModelResponseError: If the response lacks expected structure, with detailed error message
    """
    response = await litellm.acompletion(**kwargs)
    validate_text_model_response(response)
    return cast("ModelResponse", response)


def validate_text_model_response(response: ModelResponse | CustomStreamWrapper) -> None:
    """
    Validate that a response is a proper text completion ModelResponse.

    Args:
        response: The response to validate

    Raises:
        MalformedModelResponseError: With detailed message describing the specific validation failure
    """
    # Check if it's a ModelResponse-like object
    if not hasattr(response, "choices"):
        raise MalformedModelResponseError("Response missing 'choices' attribute")

    # Check that choices exists and is not empty
    choices = getattr(response, "choices", None)
    if not choices:
        raise MalformedModelResponseError("Response has empty or missing 'choices' field")
    first_choice = choices[0]

    # Check that the first choice has a message
    message = getattr(first_choice, "message", None)
    if not message:
        raise MalformedModelResponseError("First choice has missing 'message' attribute")

    # For non-streaming responses, check that message has content field
    # (we allow None or empty string content, just need the field to exist)
    if not hasattr(message, "content"):
        raise MalformedModelResponseError("Message has missing 'content' attribute")


def should_retry_acompletion(exception: BaseException) -> bool:
    """
    Retry the acompletion request if a retriable HTTP error occurs or if the response is malformed.

    Args:
        exception: The exception to check

    Returns:
        True if the completion should be retried, False otherwise
    """
    return should_retry_http_request(exception) or isinstance(exception, MalformedModelResponseError)


def _should_fall_back(exception: BaseException) -> bool:
    """Whether an error from one provider should make us try the next model in the fallback chain."""
    return is_provider_failure(exception) or isinstance(exception, MalformedModelResponseError)
