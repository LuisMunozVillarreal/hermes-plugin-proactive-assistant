"""Single-request JSON judgment using the active Hermes profile."""

import json
from datetime import datetime, timezone
from pathlib import Path

import engine

MAX_OUTPUT = 1024
MAX_INPUT_BYTES = 32768
DAILY_TOKENS = 48000
DAILY_CALLS = 3


def _dispatch(prompt):
    from agent.auxiliary_client import _create_openai_client
    from hermes_cli.config import load_config
    from hermes_cli.runtime_provider import resolve_runtime_provider

    config = load_config()["model"]
    provider = config["provider"].strip()
    model = config["default"].strip()
    if not provider or provider == "auto" or not model:
        raise RuntimeError("Missing explicit default")
    route = resolve_runtime_provider(requested=provider, target_model=model)
    if route["provider"] != provider or not route["api_key"] or not route["base_url"]:
        raise RuntimeError("Unavailable default")
    # Bypass auxiliary wrappers that can strip token limits or retry.
    with _create_openai_client(
        api_key=route["api_key"], base_url=route["base_url"], max_retries=0, timeout=45
    ) as client:
        if route["api_mode"] == "chat_completions":
            response = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_completion_tokens=MAX_OUTPUT,
                n=1,
                store=False,
            )
            (choice,) = response.choices
            valid = choice.finish_reason == "stop" and not choice.message.tool_calls
            usage = response.usage
            return (
                choice.message.content if valid else None,
                usage.prompt_tokens,
                usage.completion_tokens,
                usage.total_tokens,
            )
        if route["api_mode"] != "codex_responses":
            raise RuntimeError("Unsupported transport")
        with client.responses.create(
            model=model,
            instructions="Return one JSON object only.",
            input=[
                {"role": "user", "content": [{"type": "input_text", "text": prompt}]}
            ],
            tools=[],
            store=False,
            stream=True,
            max_output_tokens=MAX_OUTPUT,
        ) as events:
            for event in events:
                if event.type in {
                    "response.completed",
                    "response.incomplete",
                    "response.failed",
                }:
                    response = event.response
                    kinds = [item.type for item in response.output]
                    valid = (
                        event.type == "response.completed"
                        and response.status == "completed"
                        and kinds.count("message") == 1
                        and set(kinds) <= {"reasoning", "message"}
                    )
                    usage = response.usage
                    return (
                        response.output_text if valid else None,
                        usage.input_tokens,
                        usage.output_tokens,
                        usage.total_tokens,
                    )
                if event.type == "error":
                    break
    raise RuntimeError("Incomplete response")


def _reserve(db, now, tokens):
    day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
    db.execute("BEGIN IMMEDIATE")
    db.execute("""CREATE TABLE IF NOT EXISTS judgments(
        id INTEGER PRIMARY KEY, day TEXT NOT NULL, tokens INTEGER NOT NULL,
        actual INTEGER NOT NULL DEFAULT 0)""")
    calls, spent = db.execute(
        "SELECT count(*), coalesce(sum(tokens), 0) FROM judgments WHERE day=?", (day,)
    ).fetchone()
    if calls >= DAILY_CALLS or spent + tokens > DAILY_TOKENS:
        raise RuntimeError("Daily judgment budget exhausted")
    entry = db.execute(
        "INSERT INTO judgments(day, tokens) VALUES (?, ?)", (day, tokens)
    )
    db.commit()  # A crash or unknown usage retains the full reservation.
    return entry.lastrowid


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_constant(value):
    raise ValueError


def judge(home: Path, prompt: str, now: float) -> dict:
    """Use home for accounting, never to override the active provider profile."""
    try:
        size = len(prompt.encode("utf-8"))
        if not prompt.strip() or size > MAX_INPUT_BYTES:
            raise ValueError
        # Reserve one token per UTF-8 byte plus instructions and message framing.
        reserved = size + 512 + MAX_OUTPUT
        with engine.ledger(home) as db:
            entry = _reserve(db, now, reserved)
            text, inputs, outputs, total = _dispatch(prompt)
            if (
                any(type(n) is not int or n < 0 for n in (inputs, outputs, total))
                or inputs == 0
                or inputs + outputs != total
            ):
                raise ValueError
            db.execute(
                "UPDATE judgments SET tokens=?, actual=1 WHERE id=?", (total, entry)
            )
            if inputs > size + 512 or not 0 < outputs <= MAX_OUTPUT:
                raise ValueError
        result = json.loads(
            text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant
        )
        if not isinstance(result, dict):
            raise ValueError
        return result
    except Exception:
        # SDK exceptions can include sensitive request and response details.
        raise RuntimeError("Judgment unavailable") from None
