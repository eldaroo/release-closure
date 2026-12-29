"""Handling of text we did not write: CI logs, test output, model output."""
import re
from collections.abc import Iterable

_SECRETS = re.compile(
    r"gh[a-z]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|sk-[\w-]{20,}|xox[a-z]-[\w-]{10,}|AKIA[0-9A-Z]{16}"
    r"|(?<=Bearer )[\w.~+/=-]{12,}|(?<=://)[^/\s:@]*:[^/\s@]+(?=@)"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]")


def clean(text: str, limit: int, secrets: Iterable[str] = ()) -> str:
    """Drop control characters, mask anything that looks like a secret, keep the tail."""
    text = _CONTROL.sub("", _ANSI.sub("", text))
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    text = _SECRETS.sub("[redacted]", text)
    return text if len(text) <= limit else "[start cut]\n" + text[-limit:]


def fence(text: str) -> str:
    """A Markdown code block the content cannot close, so it cannot mention people or add links."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}text\n{text}\n{ticks}"
