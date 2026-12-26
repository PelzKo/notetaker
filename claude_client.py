import json
from datetime import date

import httpx

import config

API_URL = "https://api.anthropic.com/v1/messages"
HEADERS = {
    "x-api-key": config.ANTHROPIC_API_KEY,
    "anthropic-version": "2023-06-01",
    "content-type": "application/json",
}

PARSE_SYSTEM = """You extract structured data from todo text.

Categories:
- Work: HIPPIE, CoBiNet, TUM, ExBio, sysadmin, pipeline, bioinformatics
- MCM: Musicalcompany München, musical, theater, Dreamland, rehearsal
- YFU: YFU, youth for understanding, exchange student, volunteer
- Home: apartment, shopping, errands, household, repairs
- Personal: health, finance, sport, doctor, investing
- Other: anything else that is clearly one category but not above
- Unknown: truly ambiguous

Title should be imperative and concise (max 80 chars).
For due dates: interpret relative dates using the "Today is" line below as the reference date.
If no date is mentioned, return null.
Set is_priority to true when the text contains explicit urgency signals such as "urgent",
"important", "asap", "high priority", "wichtig", "dringend", "eilig", "sofort", "!". Default false."""

PARSE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "category": {"type": "string", "enum": config.CATEGORIES},
        "due_date": {"anyOf": [{"type": "string", "format": "date"}, {"type": "null"}]},
        "is_priority": {"type": "boolean"},
    },
    "required": ["title", "category", "due_date", "is_priority"],
    "additionalProperties": False,
}


def parse_task(raw_text: str) -> dict:
    """Call Claude to extract title, category, due_date from free text."""
    today = date.today().isoformat()
    try:
        resp = httpx.post(
            API_URL,
            headers=HEADERS,
            json={
                "model": "claude-haiku-5-5",
                "max_tokens": 2000,  # thinking counts towards this too
                "output_config": {
                    "effort": "low",
                    "format": {"type": "json_schema", "schema": PARSE_SCHEMA},
                },
                "system": f"{PARSE_SYSTEM}\n\nToday is {today}.",
                "messages": [{"role": "user", "content": raw_text}],
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if data["stop_reason"] != "end_turn":
            raise ValueError(f"no usable answer ({data['stop_reason']})")
        # The answer is the last text block; thinking blocks can come before it
        text = [b["text"] for b in data["content"] if b["type"] == "text"][-1]
        parsed = json.loads(text)
        parsed["title"] = (parsed.get("title") or raw_text).strip()[:500]
        # Validate category
        if parsed.get("category") not in config.CATEGORIES:
            parsed["category"] = "Unknown"
        # Validate date
        due = parsed.get("due_date")
        if due:
            try:
                date.fromisoformat(due)
            except ValueError:
                parsed["due_date"] = None
        # Coerce priority to a strict bool
        parsed["is_priority"] = bool(parsed.get("is_priority", False))

        return parsed
    except Exception as e:
        # Graceful fallback — save with raw text as title
        return {
            "title": raw_text[:80],
            "category": "Unknown",
            "due_date": None,
            "is_priority": False,
            "error": str(e),
        }
