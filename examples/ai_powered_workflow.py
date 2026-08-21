"""
AI-powered multi-step workflow using Claude + agent-logbook memory.

This example shows how to chain Claude API calls while persisting
decisions and facts to agent-logbook so later steps (and future runs)
can recall earlier context.

Usage:
    pip install agent-logbook anthropic
    export ANTHROPIC_API_KEY=sk-...
    python examples/ai_powered_workflow.py
"""

import os
import sys
import tempfile
from pathlib import Path

try:
    import anthropic
except ImportError:
    sys.exit("Install the Anthropic SDK: pip install anthropic")

from agent_logbook.db import MemoryDB


TOPIC = "building reliable long-term memory for AI coding agents"


def call_claude(client: anthropic.Anthropic, system: str, user: str) -> str:
    response = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=512,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    return response.content[0].text.strip()


def run_workflow(db_path: str | None = None) -> None:
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        sys.exit("Set ANTHROPIC_API_KEY environment variable.")

    client = anthropic.Anthropic(api_key=api_key)

    if db_path is None:
        db_path = str(Path.home() / ".agent-logbook" / "workflow-demo.db")
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    db = MemoryDB(db_path)
    print(f"Memory DB: {db_path}\n")

    # ── Step 1: Research ────────────────────────────────────────────────
    print("Step 1/3  Research …")
    research = call_claude(
        client,
        system="You are a concise research assistant. Return 3-5 bullet points only.",
        user=f"What are the key challenges in {TOPIC}? Be specific.",
    )
    print(research)
    db.remember(
        "fact",
        f"Research on '{TOPIC}': {research[:200]}",
        "workflow-demo",
        source="ai-workflow-step-1",
    )
    print()

    # ── Step 2: Synthesise ──────────────────────────────────────────────
    print("Step 2/3  Synthesise …")
    synthesis = call_claude(
        client,
        system="You are a technical strategist. Summarise in 2 sentences.",
        user=f"Given these challenges:\n{research}\n\nWhat is the single most important insight?",
    )
    print(synthesis)
    db.remember(
        "decision",
        f"Core insight for {TOPIC}: {synthesis[:200]}",
        "workflow-demo",
        source="ai-workflow-step-2",
    )
    print()

    # ── Step 3: Action Plan ─────────────────────────────────────────────
    print("Step 3/3  Action plan …")
    plan = call_claude(
        client,
        system="You are a pragmatic engineer. Return exactly 3 numbered action items.",
        user=f"Core insight: {synthesis}\n\nGive a 3-step action plan.",
    )
    print(plan)
    db.remember(
        "task",
        f"Action plan for {TOPIC}: {plan[:200]}",
        "workflow-demo",
        source="ai-workflow-step-3",
    )
    print()

    # ── Summary ─────────────────────────────────────────────────────────
    results = db.recall("workflow demo", limit=5)
    print(f"Workflow complete. {len(results)} memories stored in agent-logbook.")
    print("Run again — the memory persists across sessions.")


if __name__ == "__main__":
    run_workflow()
