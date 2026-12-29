"""A hook that tells a delegate at work that its board has something new.

python -I -S badge.py <claude|codex|agy> <board folder> <delegate id>

The CLI runs it after every tool call (agy: before every model call), so it imports next to nothing and stops at
a file size when nothing changed. It prints counts, never what a teammate wrote, and each arrival once.
Whatever goes wrong here must not get in the way of the work: it then stays silent.
"""

import json
import os
import sys

ROUTINE = 3  # facts and finished pieces are worth an interruption only in a group


def look(folder: str, me: str) -> str:
    log, hint = os.path.join(folder, "log.ndjson"), os.path.join(folder, "cursors", me + ".hint")
    size = os.stat(log).st_size
    try:
        with open(hint, encoding="ascii") as file:
            seen_size, told = map(int, file.read().split())
    except (OSError, ValueError):
        seen_size, told = -1, 0
    if size == seen_size:
        return ""
    try:
        with open(os.path.join(folder, "cursors", me + ".read"), encoding="ascii") as file:
            told = max(told, int(file.read()))
    except (OSError, ValueError):
        pass
    with open(log, "rb") as file:
        lines = file.read(size).split(b"\n")[:-1]
    counts: dict[str, int] = {}
    mine, urgent, joined = set(), False, False
    for seq, line in enumerate(lines, 1):
        try:
            entry = json.loads(line)
            by, op, kind = entry["by"], entry["op"], entry.get("kind")
        except (ValueError, KeyError, TypeError):
            continue
        if by == me:
            mine.add(seq)
            joined = joined or op == "join"
            continue
        if seq <= told:
            continue
        if op == "join" and not joined:  # it was there first, so the brief named it
            continue
        if op == "join":
            name = "teammate started"
        elif by == "lead" and kind:
            name = "from the lead"
        elif op == "claim":
            name = "claim"
        elif kind in ("fact", "fail", "question", "done"):
            name = "reply to you" if entry.get("ref") in mine else kind
        else:
            continue
        urgent = urgent or name not in ("fact", "done")
        counts[name] = counts.get(name, 0) + 1
    tell = urgent or sum(counts.values()) >= ROUTINE
    os.makedirs(os.path.dirname(hint), exist_ok=True)
    with open(hint, "w", encoding="ascii") as file:
        file.write(f"{size} {len(lines) if tell else told}")
    if not tell:
        return ""
    return f"[board: {', '.join(f'{n} {name}' for name, n in counts.items())}. See it with the board tool, op=read]"


def main() -> None:
    app, folder, me = sys.argv[1:4]
    sys.stdin.buffer.read()  # the CLI writes the event there and may mind a closed pipe
    if not (note := look(folder, me)):
        return
    if app == "agy":
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": note}}]}))
    else:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": note}}))


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001, S110
        pass
