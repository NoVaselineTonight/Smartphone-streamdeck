"""Claude Code status line script that also feeds the phone deck.

Claude Code pipes session JSON to this script each time it redraws its status line.
We save the `rate_limits` part (5-hour and 7-day windows) to usage.json next to this
file, where server.py picks it up, and print a short status line in return.
"""
import json
import os
import sys
import time
from pathlib import Path

OUT = Path(__file__).resolve().parent / "usage.json"


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return
    limits = data.get("rate_limits")
    if limits:
        tmp = OUT.with_suffix(".tmp")
        tmp.write_text(json.dumps({"saved_at": time.time(), "rate_limits": limits}), encoding="utf-8")
        os.replace(tmp, OUT)

    parts = [(data.get("model") or {}).get("display_name", "Claude")]
    for key, name in (("five_hour", "5h"), ("seven_day", "7d")):
        pct = ((limits or {}).get(key) or {}).get("used_percentage")
        if pct is not None:
            parts.append(f"{name} {round(pct)}%")
    print(" | ".join(parts))


if __name__ == "__main__":
    main()
