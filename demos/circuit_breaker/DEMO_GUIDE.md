# Joint Resilience Contribution — Demo Guide & Presentation Quick-Card

This guide walks through how to demonstrate both **Resilience Contributions** developed for Fraim:
1. **Proposal 1: Quota Circuit Breaker & Clean Diagnostic Display** *(Kevin Hernandez)*
2. **Proposal 2: Multi-Provider Fallback Chaining** *(Kevin Adkins)*

---

## 1. Quick Pre-Demo Dry-Run Checklist

Run this quick checklist before your presentation to ensure your local environment is 100% verified:

- [ ] **Step 1: Check Python environment & dependencies**
  ```bash
  uv sync --python 3.12 --all-groups
  ```
- [ ] **Step 2: Run all unit & integration tests**
  ```bash
  uv run pytest
  ```
  *(Expected: 469 passed in ~7s)*
- [ ] **Step 3: Test legacy baseline simulation**
  ```bash
  uv run python demos/circuit_breaker/demo_circuit_breaker.py --legacy
  ```
  *(Expected: Stalls with retry loop, then dumps unhandled stack trace)*
- [ ] **Step 4: Test Proposal 1 (Quota Circuit Breaker)**
  ```bash
  uv run python demos/circuit_breaker/demo_circuit_breaker.py
  ```
  *(Expected: Cutoff on attempt 1, clean Rich panel, exit code 1)*
- [ ] **Step 5: Test Proposal 2 (Multi-Provider Fallback)**
  ```bash
  uv run python demos/circuit_breaker/demo_circuit_breaker.py --fallback
  ```
  *(Expected: Primary fails -> secondary model serves request -> scan completes!)*
- [ ] **Step 6: Test Chain Exhaustion (All Providers Failed)**
  ```bash
  uv run python demos/circuit_breaker/demo_circuit_breaker.py --all-failed
  ```
  *(Expected: Clean diagnostic banner listing every attempted model)*
- [ ] **Step 7: Verify formatting and static types**
  ```bash
  make format-check && make lint-fix-check && make typecheck
  ```
  *(Expected: 0 errors across 134 source files)*

---

## 2. Presentation Flow & Script (What to tell the Professor)

> *"In our Milestone 1 baseline evaluation with Fraim, we observed two critical failure modes when auditing application diffs and IaC manifests with commercial LLMs:*
> 
> *1. **Quota Freezes**: When an API ceiling was reached (such as Google Cloud's $4 quota cap or OpenAI's `insufficient_quota`), Fraim entered a 5-retry loop with exponential delays up to 120 seconds. This froze the developer's terminal or CI/CD runner before crashing with a 40-line raw Python stack trace.*
> 
> *2. **Single-Provider Vulnerability**: If the primary AI provider suffered an outage or credit limit, the entire scan failed, leading to silent false negatives or blocked releases.*
> 
> *For our Milestone 3 contribution, we implemented a dual resilience framework:*
> * **Kevin Hernandez** designed the **Quota Circuit Breaker** and **Rich Diagnostic Display**, stopping retries on attempt #1 and providing actionable troubleshooting.*
> * **Kevin Adkins** designed the **Multi-Provider Fallback Architecture**, allowing seamless failover across providers (e.g., Claude -> Gemini Flash) with persistent health tracking.*
> 
> *Together, these eliminate both terminal freezes and scan downtime."*

---

## 3. Live Demo Steps

### Part 1: The Problem (Legacy Baseline)
```bash
uv run python demos/circuit_breaker/demo_circuit_breaker.py --legacy
```
- **Observed**: Retries on exponential backoff, terminal stalls, and dumps an unhandled `RateLimitError` stack trace.
- **Talking Point**: Point out that retrying a hard quota cap is futile because waiting 2, 4, or 8 seconds cannot replenish spent account billing credits.

### Part 2: Proposal 1 — Quota Circuit Breaker (Kevin Hernandez)
```bash
uv run python demos/circuit_breaker/demo_circuit_breaker.py
```
- **Observed**: Immediate cutoff on **attempt 1** (0 retries). A clean, styled Rich panel renders provider name, model, root cause, and concrete steps to resolve. Exits with clean code 1 (fails closed without freezing).

### Part 3: Proposal 2 — Multi-Provider Fallback (Kevin Adkins)
```bash
uv run python demos/circuit_breaker/demo_circuit_breaker.py --fallback
```
- **Observed**: Anthropic Claude encounters a credit exhaustion error. Fraim automatically falls back to Google Gemini Flash. The vulnerability scan succeeds, and results are emitted with zero disruption!

### Part 4: Chain Exhaustion Guardrail (Both Proposals)
```bash
uv run python demos/circuit_breaker/demo_circuit_breaker.py --all-failed
```
- **Observed**: When every configured model in the chain fails, Fraim catches `AllProvidersFailedError` and outputs a diagnostic banner detailing each provider's error and remediation steps.

---

## 4. Summary Presentation Quick-Card

| Step | Command | Focus / Key Takeaway | Speaker |
| :--- | :--- | :--- | :--- |
| **1. The Problem** | `uv run python demos/circuit_breaker/demo_circuit_breaker.py --legacy` | Terminal stall, wasted retries, raw Python traceback | Shared |
| **2. Proposal 1** | `uv run python demos/circuit_breaker/demo_circuit_breaker.py` | Quota classification, 0 retries, Rich diagnostic panel | Kevin H. |
| **3. Proposal 2** | `uv run python demos/circuit_breaker/demo_circuit_breaker.py --fallback` | Primary failover to secondary provider without scan crash | Kevin A. |
| **4. Exhaustion** | `uv run python demos/circuit_breaker/demo_circuit_breaker.py --all-failed` | Fail-closed guardrail listing all attempted models | Shared |
| **5. TDD Proof** | `uv run pytest` (469 passed) | Test-Driven Development with 100% passing tests | Shared |
