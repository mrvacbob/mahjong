#!/usr/bin/env python3
"""Summarises games played by Tools/llm_bot.py.

    python3 Tools/llm_report.py GAME_DIR...

Each GAME_DIR holds one game written by `mj selfplay --out` (000000.jsonl) and the
bot's decisions file for each model seat (decisions*.jsonl). For each it prints:

- how the answers were read (a clean ANSWER line, a loose number, truncated,
  unreadable, request error, budget) and what the engine substituted;
- the result: final scores and placement, wins, deal-ins, riichi, calls;
- tile efficiency on ordinary discards: how often the discard kept the hand at
  the lowest shanten on offer, and how often it also kept the most tiles that
  improve the hand (counting copies outside the hand, not what is visible on the
  table). This ignores defence and hand value, so a good player does not score
  100%: folding against a riichi lowers it on purpose.
- cost and time.

Needs ./mj for the shanten queries.
"""

from __future__ import annotations

import collections
import json
import os
import re
import subprocess
import sys

HONORS = "ESWNPFC"


def to_mpsz(tiles: list[str]) -> str:
    """mjai tile names to the `hand=` form (reds as 0, honors as z)."""
    suits: dict[str, list[str]] = {"m": [], "p": [], "s": [], "z": []}
    for t in tiles:
        if t in HONORS:
            suits["z"].append(str(HONORS.index(t) + 1))
        else:
            suits[t[1]].append("0" if t.endswith("r") else t[0])
    return "".join("".join(sorted(v, key=lambda d: (5.1 if d == "0" else int(d)))) + k for k, v in suits.items() if v) or "-"


def meld_spec(text: str) -> str | None:
    """A meld as the bot's prompt words it, in `melds=` form."""
    tiles = re.findall(r"\b(\d[mps]r?|[ESWNPFC])\b", text.split(" from ")[0])
    kind = text.split()[0]
    letter = {"chi": "c", "pon": "p", "daiminkan": "k", "ankan": "a", "kakan": "s"}.get(kind)
    return letter + to_mpsz(tiles) if letter and tiles else None


def parse_prompt(prompt: str):
    hand_line = re.search(r"^Your hand: (.*?)(?:   drawn: (\S+))?$", prompt, flags=re.M)
    hand = hand_line.group(1).split()
    drawn = hand_line.group(2)
    you = re.split(r"\n(?:Seat \d|Shimocha) \(", prompt.split("You (", 1)[1], maxsplit=1)[0].split("\n(A discard", 1)[0]
    melds_line = re.search(r"^  melds: (.*)$", you, flags=re.M)
    melds = []
    if melds_line:
        # A kakan line follows its pon: the pon it names is replaced.
        for part in melds_line.group(1).split("; "):
            if part.startswith("kakan"):
                added = part.split()[1]
                pon = re.findall(r"\b(\d[mps]r?|[ESWNPFC])\b", part.split("pon of ")[1])
                target = "p" + to_mpsz(pon)
                melds = [m for m in melds if m != target] + ["s" + to_mpsz(pon + [added])]
            else:
                spec = meld_spec(part)
                if spec:
                    melds.append(spec)
    riichi = bool(re.search(r"^You \([^)]*in riichi\)", prompt, flags=re.M))
    return hand, drawn, melds, riichi


def ask_engine(path: str, queries: list[str]) -> dict[str, tuple[int, int]]:
    """Runs `waits` queries through one ./mj process: query -> (shanten, count)."""
    text = "".join(f"{i} {q}\n" for i, q in enumerate(queries))
    out = subprocess.run([path], input=text, capture_output=True, text=True, check=True).stdout
    answers = {}
    for line in out.splitlines():
        parts = line.split()
        fields = dict(kv.split("=", 1) for kv in parts[1:] if "=" in kv)
        if "shanten" in fields:
            answers[queries[int(parts[0])]] = (int(fields["shanten"]), int(fields["count"]))
    return answers


def efficiency(rows: list[dict], engine: str) -> dict:
    # First every candidate hand as a query, then one engine run, then the tally.
    cases = []
    for r in rows:
        opts = r["options"]
        if r.get("fallback") or not r["chosen"].startswith("discard ") or not all(o.startswith("discard ") for o in opts):
            continue
        hand, drawn, melds, riichi = parse_prompt(r.get("table") or r["prompt"])
        if riichi or len(opts) < 2:
            continue
        tiles = hand + ([drawn] if drawn else [])
        queries = {}
        for o in opts:
            rest = list(tiles)
            rest.remove(o.split()[1])
            queries[o] = f"waits hand={to_mpsz(rest)} melds={','.join(melds) or '-'}"
        cases.append((r["chosen"], queries))
    answers = ask_engine(engine, sorted({q for _, qs in cases for q in qs.values()}))
    kept = best = total = skipped = 0
    for chosen, queries in cases:
        if any(q not in answers for q in queries.values()):
            skipped += 1
            continue
        scored = {o: answers[q] for o, q in queries.items()}
        low = min(s for s, _ in scored.values())
        top = max(c for s, c in scored.values() if s == low)
        s, c = scored[chosen]
        total += 1
        kept += s == low
        best += s == low and c == top
    return {"discards": total, "kept_shanten": kept, "best_ukeire": best, "skipped": skipped}


def result(log_path: str, seat: int = 0) -> dict:
    out = collections.Counter()
    scores = None
    for line in open(log_path):
        m = json.loads(line)
        t = m["type"]
        if t == "hora":
            if m["actor"] == seat:
                out["wins"] += 1
            elif m.get("target") == seat:
                out["deal_ins"] += 1
        elif t == "reach_accepted" and m["actor"] == seat:
            out["riichi"] += 1
        elif t in ("chi", "pon", "daiminkan") and m["actor"] == seat:
            out["calls"] += 1
        elif t == "start_kyoku":
            out["hands"] += 1
        elif t == "end_game":
            scores = m["scores"]
    if scores:
        order = sorted(range(4), key=lambda s: (-scores[s], s))
        out["place"] = order.index(seat) + 1
        out["score"] = scores[seat]
    return dict(out)


def main() -> int:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    engine = os.path.join(here, "mj")
    # A game directory holds one decisions file per model seat.
    logs = []
    for d in sys.argv[1:]:
        logs += sorted(os.path.join(d, f) for f in os.listdir(d) if f.startswith("decisions") and f.endswith(".jsonl"))
    for path in logs:
        d = os.path.dirname(path)
        every = [json.loads(l) for l in open(path)]
        notes = [r for r in every if r.get("kind") == "note"]
        rows = [r for r in every if r.get("kind") != "note"]
        if not rows:
            continue
        how = collections.Counter(r["how"] for r in rows)
        summary = open(os.path.join(d, "summary.txt")).read() if os.path.exists(os.path.join(d, "summary.txt")) else ""
        subs = re.search(r"^substitutions (.*)$", summary, flags=re.M)
        cost = sum((r.get("usage") or {}).get("cost") or 0 for r in every)
        cost += sum((r.get("first_usage") or {}).get("cost") or 0 for r in every)
        again = [r for r in rows if r.get("asked_again")]
        secs = [r["seconds"] for r in rows if "seconds" in r]
        out_tokens = [(r.get("usage") or {}).get("completion_tokens") or 0 for r in rows if r.get("usage")]
        eff = efficiency(rows, engine)
        log = os.path.join(d, "000000.jsonl")
        res = result(log, rows[0].get("seat", 0)) if os.path.exists(log) else {}
        finished = "place" in res
        words = sorted(len((r.get("reply") or "").split()) for r in rows)
        label = " ".join(f"{k}={rows[0][k]}" for k in ("seat", "memory", "effort", "narrate") if k in rows[0])
        print(f"{rows[0]['model']}  ({os.path.basename(os.path.normpath(d))}; {label})" + ("" if finished else "  [game not finished]"))
        print(f"  decisions {len(rows)}: " + ", ".join(f"{k} {v}" for k, v in how.most_common()))
        if again:
            print(f"  asked again after an answer that was not legal: {len(again)}, of which {sum(1 for r in again if not r.get('fallback'))} then answered")
        if subs:
            print(f"  engine substitutions: {subs.group(1)}")
        if notes:
            print(f"  notes to self: {sum(1 for r in notes if (r.get('reply') or '').strip())} written of {len(notes)} asked")
        if res:
            print("  result: " + ", ".join(f"{k} {res[k]}" for k in ("place", "score", "hands", "wins", "deal_ins", "riichi", "calls") if k in res))
        if eff["discards"]:
            n = eff["discards"]
            print(f"  discards judged {n}: kept lowest shanten {eff['kept_shanten']} ({100 * eff['kept_shanten'] / n:.0f}%), "
                  f"and widest acceptance {eff['best_ukeire']} ({100 * eff['best_ukeire'] / n:.0f}%)"
                  + (f"; {eff['skipped']} skipped" if eff["skipped"] else ""))
        if secs:
            print(f"  cost ${cost:.3f}; median {sorted(secs)[len(secs) // 2]:.1f}s per decision, "
                  f"median reply {words[len(words) // 2]} words; total {sum(secs) / 60:.0f} min; median output {sorted(out_tokens)[len(out_tokens) // 2] if out_tokens else 0} tokens")
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
