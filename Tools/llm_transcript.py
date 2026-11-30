#!/usr/bin/env python3
"""Writes a game played by Tools/llm_bot.py as a transcript to read.

    python3 Tools/llm_transcript.py GAME_DIR...

For each decisions*.jsonl in a GAME_DIR it writes transcript*.md beside it: every
message the model was sent and every reply, in order, with what was played and a
flag where the answer was not read cleanly. Replies longer than --clip words are
cut in the middle. Where the provider returned the model's reasoning, or a
summary of it, that is shown before the reply.
"""

from __future__ import annotations

import argparse
import json
import os


def clip(text: str, limit: int) -> str:
    words = text.split()
    if len(words) <= limit:
        return text
    half = limit // 2
    return " ".join(words[:half]) + f"\n\n[... {len(words) - limit} words left out ...]\n\n" + " ".join(words[-half:])


def quote(text: str) -> str:
    return "\n".join("> " + line if line else ">" for line in text.splitlines()) or "> (nothing)"


def thinking(text: str | None, limit: int) -> list[str]:
    if not (text or "").strip():
        return []
    return ["<details><summary>Thinking</summary>", "", clip(text, limit), "", "</details>", ""]


def render(path: str, limit: int) -> str:
    rows = [json.loads(line) for line in open(path)]
    first = next((r for r in rows if r.get("kind") != "note"), rows[0])
    out = [f"# {first.get('model')} — {os.path.basename(os.path.dirname(os.path.abspath(path)))}", "",
           " ".join(f"{k}={first[k]}" for k in ("seat", "memory", "effort", "narrate") if k in first), ""]
    hand = None
    n = 0
    for r in rows:
        if r.get("kind") == "note":
            out += ["### Note to self", "", "Asked:", "", quote(r.get("prompt") or ""), "", "Wrote:", "", quote(clip(r.get("reply") or "", limit)), ""]
            continue
        if r.get("round") != hand:
            hand = r.get("round")
            out += [f"## Hand {hand}", ""]
        n += 1
        flags = []
        if r.get("how") not in ("answer", "fake"):
            flags.append(f"read as: {r.get('how')}")
        if r.get("asked_again"):
            flags.append("asked again")
        if r.get("fallback"):
            flags.append("played for the model")
        if r.get("dropped"):
            flags.append("reply not kept in the conversation")
        out += [f"### {n}. played: {r.get('chosen')}" + (f"  ⚠ {'; '.join(flags)}" if flags else ""), "",
                "```", r.get("prompt") or "", "```", ""]
        if r.get("asked_again"):
            out += thinking(r.get("first_thinking"), limit)
            out += ["First reply:", "", quote(clip(r.get("first_reply") or "", limit)), "",
                    "Asked again with the legal answer lines. Reply:", ""]
        out += thinking(r.get("thinking"), limit)
        out += [quote(clip(r.get("reply") or "", limit)), ""]
        if r.get("error"):
            out += [f"Error: `{str(r['error'])[:300]}`", ""]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dirs", nargs="+")
    ap.add_argument("--clip", type=int, default=400)
    args = ap.parse_args()
    for d in args.dirs:
        for f in sorted(os.listdir(d)):
            if f.startswith("decisions") and f.endswith(".jsonl"):
                target = os.path.join(d, "transcript" + f[len("decisions"):-len(".jsonl")] + ".md")
                with open(target, "w") as fh:
                    fh.write(render(os.path.join(d, f), args.clip))
                print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
