"""PII redaction, blocked topics, JSON-schema validation."""
import json
import re

import jsonschema

# Devanagari digits map 1:1 to ASCII, so match positions stay valid on the original text.
_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

# Order matters: +91 numbers must be taken before the 12-digit Aadhaar pattern.
_PATTERNS = [
    ("EMAIL", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    ("PAN", re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{5}\d{4}[A-Za-z](?![A-Za-z0-9])")),
    ("PHONE", re.compile(r"(?<![\w+])\+91[\s-]?\d{5}[\s-]?\d{5}(?!\d)")),
    ("AADHAAR", re.compile(r"(?<![A-Za-z0-9])[2-9]\d{3}[\s-]?\d{4}[\s-]?\d{4}(?![A-Za-z0-9])")),
    ("PHONE", re.compile(r"(?<![A-Za-z0-9])(?:91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?![A-Za-z0-9])")),
    ("PHONE", re.compile(r"(?<![\w+])\+\d{1,3}[\s-]?\d{3,5}[\s-]?\d{3,4}[\s-]?\d{3,4}(?!\d)")),
]


def redact(text: str) -> str:
    for label, pattern in _PATTERNS:
        spans = [m.span() for m in pattern.finditer(text.translate(_DIGITS))]
        for start, end in reversed(spans):
            text = text[:start] + f"[{label}]" + text[end:]
    return text


def redact_messages(messages):
    """Redact message content and tool-call arguments without touching ids or names."""
    out, found = [], False
    for msg in messages:
        msg = dict(msg)
        content = msg.get("content")
        if isinstance(content, str):
            msg["content"] = redact(content)
            found |= msg["content"] != content
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    clean = redact(part["text"])
                    found |= clean != part["text"]
                    part = {**part, "text": clean}
                parts.append(part)
            msg["content"] = parts
        if msg.get("tool_calls"):
            calls = []
            for call in msg["tool_calls"]:
                fn = dict(call.get("function") or {})
                args = fn.get("arguments") or ""
                fn["arguments"] = redact(args)
                found |= fn["arguments"] != args
                calls.append({**call, "function": fn})
            msg["tool_calls"] = calls
        out.append(msg)
    return out, found


def text_of(message) -> str:
    content = message.get("content")
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content or ""


def blocked_topic(messages, topics):
    text = " ".join(text_of(m) for m in messages if m.get("role") == "user").lower()
    text = re.sub(r"\s+", " ", text)
    for topic in topics:
        words = str(topic).lower().strip()
        if words and re.search(rf"(?<!\w){re.escape(words)}(?:s|es)?(?!\w)", text):
            return topic
    return None


def check_json(content: str, schema: dict):
    """Returns (cleaned_json_string, None) or (None, error message)."""
    text = (content or "").strip()
    fenced = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fenced:
        text = fenced.group(1)
    try:
        jsonschema.validate(json.loads(text), schema)
    except json.JSONDecodeError as exc:
        return None, f"not valid JSON: {exc}"
    except jsonschema.ValidationError as exc:
        return None, f"schema violation at {list(exc.absolute_path)}: {exc.message}"
    except jsonschema.SchemaError as exc:
        return None, f"invalid schema: {exc.message}"
    return text, None
