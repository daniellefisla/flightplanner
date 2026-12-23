#!/usr/bin/env python3
"""Interactive terminal CLI demonstrating programmatic Google ADK `InMemoryRunner`.

Usage:
    source .venv/bin/activate
    python run_cli.py

You can also run the exact same agent using the official ADK CLI tools:
    adk web .
    adk run flight_planner
"""

from __future__ import annotations

import asyncio
import sys

from google.adk.runners import InMemoryRunner
from google.genai import types

from flight_planner.agent import app
from flight_planner.config import (
    APP_NAME,
    SIM_ONLY_DISCLAIMER,
    get_default_simbrief_id,
    get_flash_model_name,
    get_pro_model_name,
    is_dynamic_model_routing_enabled,
)


async def run_interactive_session() -> None:
    """Start an interactive multi-turn CLI session with `flight_dispatcher_agent`."""
    print("=" * 76)
    print("  MSFS2024 SimBrief & Aviation Weather Flight Planner (Google ADK)")
    print(
        f"  Models: Pro={get_pro_model_name()} | Flash={get_flash_model_name()} | "
        f"Dynamic Routing={'ON' if is_dynamic_model_routing_enabled() else 'OFF'}"
    )
    print(f"  SimBrief ID: {get_default_simbrief_id() or '(ask in chat)'}")
    print(f"  {SIM_ONLY_DISCLAIMER}")
    print("  Type 'exit' or 'quit' to end the session.")
    print("=" * 76)

    runner = InMemoryRunner(app=app)
    try:
        session = await runner.session_service.create_session(
            app_name=APP_NAME,
            user_id="pilot_cli",
        )

        while True:
            try:
                user_text = input("\nPilot > ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nExiting flight planner. Blue skies!")
                break

            if not user_text:
                continue
            if user_text.lower() in {"exit", "quit", "q"}:
                print("Exiting flight planner. Blue skies!")
                break

            message = types.Content(
                role="user",
                parts=[types.Part.from_text(text=user_text)],
            )

            async for event in runner.run_async(
                user_id="pilot_cli",
                session_id=session.id,
                new_message=message,
            ):
                if not event.content or not event.content.parts:
                    continue
                for part in event.content.parts:
                    if part.function_call:
                        print(
                            f"  [{event.author}] -> calling tool: {part.function_call.name}()"
                        )
                    elif part.text:
                        print(f"\n[{event.author}]\n{part.text}")
    finally:
        await runner.close()


def main() -> None:
    try:
        asyncio.run(run_interactive_session())
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
