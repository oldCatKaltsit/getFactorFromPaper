"""Read only usage fields from the session for this specific one-shot process."""
import io
import json
import time
from pathlib import Path
from typing import NamedTuple


class Usage(NamedTuple):
    prompt: int
    cached: int
    completion: int
    session_id: str


def _stream(path):
    try:
        from compression import zstd
        return zstd.open(path, "rt", encoding="utf8")
    except ImportError:
        import zstandard
        return io.TextIOWrapper(zstandard.open(path, "rb"), encoding="utf8")


def _counts(u):
    inp, out = u["inputTokens"], u["outputTokens"]
    cached, written = u.get("cacheReadTokens", 0), u.get("cacheWriteTokens", 0)
    total = u["totalTokens"]
    if any(type(n) is not int or n < 0 for n in (inp, out, cached, written, total)):
        raise ValueError("Invalid DSH counters")
    if total == inp + out + cached + written:
        inp += cached + written
    if not total or total != inp + out or cached + written > inp:
        raise ValueError("Inconsistent DSH total")
    return inp, cached, out


def read_session(path):
    steps = {}
    with _stream(path) as stream:
        for line in stream:
            event = json.loads(line)
            if event.get("type") != "assistant/message":
                continue
            # stream[].chunk.usage is a duplicate, never sum it again.
            counts = _counts(event["data"]["usage"])
            seq = event["seq"]
            if steps.setdefault(seq, counts) != counts:
                raise ValueError("Conflicting DSH events")
    if not steps:
        raise ValueError("No DSH usage")
    return Usage(*(sum(column) for column in zip(*steps.values())), path.parent.name)


def lookup_usage(home, cwd, attempts=4):
    # cwd ends in a fresh alphanumeric directory, unique even for simultaneous calls.
    suffix = "-" + Path(cwd).name + "--"
    root = Path(home) / "sessions"
    for attempt in range(attempts):
        if attempt:
            time.sleep(0.15)
        try:
            paths = list(root.glob("*" + suffix + "/session-*/session.v4.jsonl.zstd"))
            if len(paths) == 1:
                return read_session(paths[0])
        except Exception:
            # Handles incomplete writes, corrupt zstd, unknown schemas and missing codecs.
            continue
    return None
