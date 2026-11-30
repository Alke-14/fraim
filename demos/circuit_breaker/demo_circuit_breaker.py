# SPDX-License-Identifier: MIT
"""Demo script comparing Fraim's original behavior vs. our resilient contributions:

1. Proposal 1: Quota Circuit Breaker & Clean Diagnostic Panel (Kevin Hernandez)
2. Proposal 2: Multi-Provider Fallback Chaining (Kevin Adkins)

Usage:
    # 1. Run Proposal 1: Quota Circuit Breaker (clean panel, terminates immediately on attempt 1)
    uv run python demos/circuit_breaker/demo_circuit_breaker.py

    # 2. Run Proposal 2: Multi-Provider Fallback (primary fails -> seamlessly finishes on secondary)
    uv run python demos/circuit_breaker/demo_circuit_breaker.py --fallback

    # 3. Run Chain Exhaustion: All Providers Failed (clean diagnostic panel listing all models)
    uv run python demos/circuit_breaker/demo_circuit_breaker.py --all-failed

    # 4. Simulate Old Baseline Behavior: (5 retries, terminal stall, raw traceback)
    uv run python demos/circuit_breaker/demo_circuit_breaker.py --legacy
"""

import asyncio
import sys
import time
from unittest.mock import Mock, patch

import litellm.exceptions as le
from rich.console import Console

from fraim.cli.commands.run import _display_all_providers_failed, _display_quota_cap_error
from fraim.core.history import History
from fraim.core.llms import LiteLLM
from fraim.core.llms.exceptions import AIUsageCapError
from fraim.core.llms.fallback import AllProvidersFailedError
from fraim.core.messages import UserMessage

console = Console()


def _create_mock_response(content: str, model: str = "gemini/gemini-flash-latest") -> Mock:
    mock_response = Mock()
    mock_response.model = model
    mock_choice = Mock()
    mock_message = Mock()
    mock_message.content = content
    mock_message.tool_calls = []
    mock_message.thinking_blocks = []
    mock_choice.message = mock_message
    mock_response.choices = [mock_choice]
    return mock_response


def simulate_legacy_behavior() -> None:
    """Simulates the old baseline behavior documented in Milestone 1:
    LiteLLM retrying multiple times on quota exhaustion, locking the terminal,
    and finally crashing with a raw traceback.
    """
    console.print("\n" + "=" * 75, style="bold red")
    console.print("▶ SIMULATING OLD BASELINE BEHAVIOR (Without Circuit Breaker)", style="bold red")
    console.print("=" * 75, style="bold red")
    console.print("Sending code diff to model with 5 retries and exponential backoff...\n")

    start_time = time.time()
    for attempt in range(1, 4):
        console.print(
            f"[{time.strftime('%X')}] [yellow]WARNING[/yellow] Attempt {attempt} failed: "
            f"HTTP 429 RateLimitError (quota exceeded). Retrying in {2**attempt}s..."
        )
        time.sleep(1.0)  # Brief pause to simulate the terminal stall

    console.print(
        f"\n[{time.strftime('%X')}] [bold red]ERROR[/bold red] All retry attempts exhausted after {time.time() - start_time:.1f}s."
    )
    console.print("Crashing with unhandled exception:\n")
    time.sleep(0.5)

    raise le.RateLimitError(
        message="Resource has been exhausted (e.g. check quota). Quota exceeded for quota metric 'Queries per day'",
        llm_provider="gemini",
        model="gemini/gemini-flash-latest",
    )


async def run_resilient_circuit_breaker() -> int:
    """Demonstrates Proposal 1 (Kevin Hernandez):
    1. Intercepts quota cap on attempt #1.
    2. Zero wasted retries (immediate cutoff).
    3. Displays styled Rich diagnostic banner with actionable remediation.
    4. Exits with clean code 1 (no hung CI/CD runners).
    """
    console.print("\n" + "=" * 75, style="bold blue")
    console.print("▶ DEMO: PROPOSAL 1 — QUOTA CIRCUIT BREAKER & RICH DISPLAY", style="bold blue")
    console.print("=" * 75, style="bold blue")
    console.print("Initiating scan with Google Gemini (simulating quota/billing limit reached)...\n")

    llm = LiteLLM(model="gemini/gemini-flash-latest", max_retries=2)
    messages = [UserMessage(content="Review this authentication diff for vulnerabilities.")]

    simulated_quota_error = le.RateLimitError(
        message="Resource has been exhausted (e.g. check quota). Quota exceeded for quota metric 'Queries per day'",
        llm_provider="gemini",
        model="gemini/gemini-flash-latest",
    )

    with patch("litellm.acompletion", side_effect=simulated_quota_error) as mock_acompletion:
        try:
            await llm.run(History(), messages)
        except AIUsageCapError as err:
            console.print(
                f"[bold green]✔ Circuit Breaker Triggered:[/bold green] LiteLLM call count: {mock_acompletion.call_count} (Immediate cutoff, 0 retries)"
            )
            console.print("Rendering clean user diagnostic banner:\n")
            _display_quota_cap_error(err)
            console.print("Process exited cleanly with status code 1. CI/CD pipeline does not freeze.\n")
            return 1
    return 0


async def run_fallback_demo() -> int:
    """Demonstrates Proposal 2 (Kevin Adkins):
    1. Primary model (Anthropic Claude) encounters quota exhaustion / credit limit.
    2. Circuit breaker catches failure and immediately transfers request to secondary (Gemini Flash).
    3. Scan completes successfully with zero false negatives!
    """
    console.print("\n" + "=" * 75, style="bold green")
    console.print("▶ DEMO: PROPOSAL 2 — MULTI-PROVIDER FALLBACK RESILIENCE", style="bold green")
    console.print("=" * 75, style="bold green")
    console.print("Configured Primary: [bold cyan]anthropic/claude-sonnet-4-0[/bold cyan]")
    console.print("Configured Fallback: [bold cyan]gemini/gemini-flash-latest[/bold cyan]\n")

    llm = LiteLLM(
        model="anthropic/claude-sonnet-4-0",
        fallback_models=["gemini/gemini-flash-latest"],
        max_retries=1,
    )
    messages = [UserMessage(content="Audit auth/jwt.py for authorization bypasses.")]

    primary_error = le.RateLimitError(
        message="Your credit balance is too low to access the Claude API.",
        llm_provider="anthropic",
        model="claude-sonnet-4-0",
    )
    secondary_response = _create_mock_response(
        "Vulnerability Found: CVE-2024-XXXX Missing JWT signature validation in auth/jwt.py:48",
        model="gemini/gemini-flash-latest",
    )

    with patch("litellm.acompletion", side_effect=[primary_error, secondary_response]) as mock_call:
        history = History()
        console.print("[dim]Sending scan request...[/dim]")
        resp = await llm.run(history, messages)

        console.print(f"\n[bold green]✔ Fallback Succeeded![/bold green] Total calls made: {mock_call.call_count}")
        console.print(f"• Primary Result: [red]Failed (Credit balance too low)[/red]")
        console.print(f"• Fallback Result: [green]Served by {secondary_response.model}[/green]")
        console.print(f"• Scan Output: [italic]{resp.choices[0].message.content}[/italic]\n")
        return 0


async def run_all_failed_demo() -> int:
    """Demonstrates Chain Exhaustion:
    When every model in the fallback chain fails, Fraim halts cleanly with a comprehensive
    diagnostic banner listing each attempted provider and actionable next steps.
    """
    console.print("\n" + "=" * 75, style="bold magenta")
    console.print("▶ DEMO: FALLBACK CHAIN EXHAUSTION (All Providers Failed)", style="bold magenta")
    console.print("=" * 75, style="bold magenta")
    console.print("Primary: [cyan]anthropic/claude-sonnet-4-0[/cyan] (Fails: Billing Cap)")
    console.print("Fallback: [cyan]gemini/gemini-flash-latest[/cyan] (Fails: Service Outage)\n")

    llm = LiteLLM(
        model="anthropic/claude-sonnet-4-0",
        fallback_models=["gemini/gemini-flash-latest"],
        max_retries=0,
    )
    messages = [UserMessage(content="Scan terraform/main.tf")]

    error1 = le.RateLimitError("Credit balance too low", "anthropic", "claude-sonnet-4-0")
    error2 = le.ServiceUnavailableError("503 Service Unavailable", "gemini", "gemini-flash-latest")

    with patch("litellm.acompletion", side_effect=[error1, error2]):
        try:
            await llm.run(History(), messages)
        except AllProvidersFailedError as err:
            console.print("[bold red]✔ Handled Exhaustion:[/bold red] Caught AllProvidersFailedError.")
            console.print("Rendering diagnostic banner for all attempted providers:\n")
            _display_all_providers_failed(err)
            console.print("Process exited cleanly with status code 1.\n")
            return 1
    return 0


if __name__ == "__main__":
    if "--legacy" in sys.argv:
        try:
            simulate_legacy_behavior()
        except Exception:
            import traceback

            traceback.print_exc()
            sys.exit(1)
    elif "--fallback" in sys.argv:
        sys.exit(asyncio.run(run_fallback_demo()))
    elif "--all-failed" in sys.argv:
        sys.exit(asyncio.run(run_all_failed_demo()))
    else:
        sys.exit(asyncio.run(run_resilient_circuit_breaker()))
