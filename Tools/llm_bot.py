#!/usr/bin/env python3
"""An mjai bot that asks a language model for each decision.

Run it as an external bot that is sent its legal replies:

    ./mj selfplay --length east --timeout 180000 \\
        --seat "0=mjai+offers:python3 Tools/llm_bot.py --model VENDOR/MODEL ..."

The model keeps one conversation per hand (`--memory hand`, the default): each
decision adds a message with what has happened since its last decision, its hand
and its legal actions on a line, and on its own turn the whole table as well. It
answers with the name of an action. Every decision is asked, a forced one
included, so the model follows the game turn by turn. Its replies stay in the
conversation, and so does its hidden reasoning where the provider returns it
(the client back ends keep theirs in the session). The log records whatever
reasoning text the provider gives back, its own words or a summary. An answer that is not a legal
action is asked once more, with every legal answer line spelled out. A reply cut off at the token
limit is the exception: only the action played is kept. When a hand ends the model is
asked for a short note to itself, and the next hand opens with that note.
`--memory game` keeps one conversation for the whole game instead, with no notes.
`--memory none` asks each decision afresh with the whole table and nothing else.

The key is read from --key-file and is never printed or logged. Spending is
tracked in a ledger file shared by every bot process of a run; once the ledger
reaches --budget the bot stops calling the model and plays the fallback (pass,
else discard the drawn tile, else the first discard). The same fallback stands in
for an answer that cannot be read; after three failed requests in a row the bot
exits.

`--model fake` chooses without any request, for testing the plumbing.

`--model cli:claude:MODEL` and `--model cli:codex:MODEL` ask a locally installed
command-line client instead (`claude -p`, `codex exec`), with its tools off and
in an empty directory, so the model sees only the prompt. The game's conversation
is one client session, resumed for each decision. Those run on the
client's own login, need no key, and are not counted in the ledger.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
import urllib.error
import urllib.request

URL = "https://openrouter.ai/api/v1/chat/completions"
WINDS = {"E": "East", "S": "South", "W": "West", "N": "North"}
# What a request is assumed to cost when the reply does not say.
UNKNOWN_COST = 0.05

SYSTEM = """You are playing four-player riichi mahjong under {rules} rules.
Tiles: 1m-9m are manzu, 1p-9p pinzu, 1s-9s souzu; 5mr, 5pr and 5sr are the red fives;
E S W N are the winds; P is haku (white dragon), F is hatsu (green), C is chun (red).
The other three players are named by where they sit from you, which never changes
during the game: Shimocha plays right after you, Toimen sits across, and Kamicha
plays right before you (the only player whose discards you can chi). Seat winds
change each hand and are given with the table.
On each decision you are shown {shown} and your
legal actions. Play by choosing a legal action from the list. {narrate}
end your reply with an answer line in one of these forms:
ANSWER: discard <tile to discard>
ANSWER: pon/chi <the two tiles from your hand>
ANSWER: ankan/kakan <tile to kan>
ANSWER: daiminkan/riichi/tsumo/ron/kyuushu/pass"""

NARRATE = {
    "may": "You may narrate your play for yourself and spectators, but",
    "do": "Narrate your play for yourself and spectators, and",
}

SHOWN = {
    "game": "what has happened since your last decision, your hand (and on your own turn the whole table)",
    "none": "the table as you see it",
}
SHOWN["hand"] = SHOWN["game"]

HAND_MEMORY = """
You remember only the current hand. When a hand ends you will be asked to write a
note to yourself; that note is all you keep from the hands before."""

NOTE_REQUEST = """This hand is over. Write the note you will be given at the start of the next hand.
It replaces your previous note, so carry forward anything from it that still
matters: how each opponent plays, the score situation, what you mean to do. Keep
it under 200 words. Reply with the note only."""


class Table:
    """What one seat can see, folded from the events it is sent."""

    def __init__(self) -> None:
        self.seat = 0
        self.scores = [0, 0, 0, 0]
        self.news: list[str] = []  # what has happened since the last decision
        self.reset("E", 1, 0, 0, 0, None, [0, 0, 0, 0], [])

    def reset(self, bakaze, kyoku, honba, kyotaku, oya, dora, scores, hand) -> None:
        self.bakaze, self.kyoku, self.honba, self.kyotaku, self.oya = bakaze, kyoku, honba, kyotaku, oya
        self.dora = [dora] if dora else []
        self.scores = list(scores)
        self.hand = sorted(hand, key=tile_key)
        self.drawn = None
        self.ponds = [[], [], [], []]
        self.melds = [[], [], [], []]
        self.riichi = [None, None, None, None]  # None, "declared" or "accepted"
        self.draws = 0
        self.last = ""

    def take(self, tile: str) -> None:
        """Removes a tile from the concealed tiles; the drawn tile joins the hand."""
        if self.drawn == tile:
            self.drawn = None
            return
        if tile in self.hand:
            self.hand.remove(tile)
        if self.drawn:
            self.hand.append(self.drawn)
            self.hand.sort(key=tile_key)
            self.drawn = None

    def who(self, s: int) -> str:
        """A player's name: by where they sit from this seat."""
        return ("You", "Shimocha", "Toimen", "Kamicha")[(s - self.seat) % 4]

    def by_player(self, values: list[int]) -> str:
        order = [(self.seat + i) % 4 for i in range(4)]
        return ", ".join(f"{self.who(s)} {values[s]:+d}" if min(values) < 0 or max(values) < 1000
                         else f"{self.who(s)} {values[s]}" for s in order)

    def apply(self, m: dict) -> None:
        t, a = m["type"], m.get("actor")
        me = a == self.seat
        if t == "start_game":
            self.seat = m.get("id", 0)
        elif t == "start_kyoku":
            self.reset(m["bakaze"], m["kyoku"], m["honba"], m["kyotaku"], m["oya"], m["dora_marker"],
                       m["scores"], m["tehais"][self.seat])
            self.last = "The hand has just been dealt."
            self.news.append(f"--- New hand: {WINDS[self.bakaze]} {self.kyoku}, honba {self.honba}. "
                             f"Dealer: {self.who(self.oya)}. Scores: {self.by_player(self.scores)}. ---")
        elif t == "tsumo":
            self.draws += 1
            if me:
                self.drawn = m["pai"]
                self.last = f"You drew {m['pai']}."
                self.news.append(self.last)
        elif t == "dahai":
            if me:
                self.take(m["pai"])
            mark = "*" if self.riichi[a] == "declared" else ""
            self.ponds[a].append(m["pai"] + mark)
            self.last = f"{self.who(a)} discarded {m['pai']}."
            self.news.append(self.last[:-1] + (" (the tile just drawn)" if m.get("tsumogiri") else "")
                             + (", declaring riichi." if mark else "."))
        elif t in ("chi", "pon", "daiminkan"):
            if me:
                for x in m["consumed"]:
                    self.take(x)
            self.melds[a].append(f"{t} {' '.join(m['consumed'])} + {m['pai']} from {self.who(m['target'])}")
            if self.ponds[m["target"]]:
                self.ponds[m["target"]][-1] += "(called)"
            self.last = f"{self.who(a)} called {t} on {m['pai']}."
            self.news.append(f"{self.who(a)} called {t} on {m['pai']} from {self.who(m['target'])}, "
                             f"using {' '.join(m['consumed'])}.")
        elif t == "ankan":
            if me:
                for x in m["consumed"]:
                    self.take(x)
            self.melds[a].append(f"ankan {' '.join(m['consumed'])}")
            self.last = f"{self.who(a)} declared a closed kan of {m['consumed'][0]}."
            self.news.append(self.last)
        elif t == "kakan":
            if me:
                self.take(m["pai"])
            self.melds[a].append(f"kakan {m['pai']} added to the pon of {' '.join(m['consumed'])}")
            self.last = f"{self.who(a)} declared an added kan with {m['pai']}."
            self.news.append(self.last)
        elif t == "dora":
            self.dora.append(m["dora_marker"])
            self.news.append(f"New dora indicator: {m['dora_marker']}.")
        elif t == "reach":
            self.riichi[a] = "declared"
            self.last = ("You declared riichi; now choose the riichi discard." if me
                         else f"{self.who(a)} declared riichi.")
            if me:
                self.news.append("You declared riichi.")
        elif t == "reach_accepted":
            self.riichi[a] = "accepted"
            if "scores" in m:
                self.scores = list(m["scores"])
            self.kyotaku += 1
        elif t == "hora":
            self.scores = list(m.get("scores", self.scores))
            how = "tsumo" if m["target"] == a else f"ron from {self.who(m['target'])}"
            yaku = ", ".join(f"{n} {v}" for n, v in m.get("yakus", []))
            self.news.append(f"{self.who(a)} won by {how} on {m['pai']} ({yaku}). "
                             f"Score changes: {self.by_player(m['deltas'])}.")
        elif t == "ryukyoku":
            self.scores = list(m.get("scores", self.scores))
            if m.get("reason") == "exhaustive":
                tenpai = [self.who(i) for i, x in enumerate(m["tenpais"]) if x]
                self.news.append(f"Exhaustive draw. Tenpai: {', '.join(tenpai) or 'nobody'}. "
                                 f"Score changes: {self.by_player(m['deltas'])}.")
            else:
                self.news.append(f"Abortive draw ({m.get('reason')}).")
        elif t == "end_game":
            self.news.append(f"The game is over. Final scores: {self.by_player(m.get('scores', self.scores))}.")

    def take_news(self) -> str:
        text = "\n".join(self.news)
        self.news = []
        return text

    def describe(self, last: bool = True) -> str:
        seat_wind = lambda s: list(WINDS.values())[(s - self.oya) % 4]
        lines = [
            f"Round: {WINDS[self.bakaze]} {self.kyoku}, honba {self.honba}, riichi sticks on the table {self.kyotaku}.",
            f"Dealer: {self.who(self.oya)}.",
            f"Dora indicators: {' '.join(self.dora)}",
            f"Tiles left in the wall: {max(0, 70 - self.draws)}",
            "",
        ]
        for s in [(self.seat + i) % 4 for i in range(4)]:
            name = self.who(s)
            riichi = ", in riichi" if self.riichi[s] else ""
            lines.append(f"{name} ({seat_wind(s)}, {self.scores[s]} points{riichi}):")
            lines.append(f"  discards: {' '.join(self.ponds[s]) or '(none)'}")
            if self.melds[s]:
                lines.append(f"  melds: {'; '.join(self.melds[s])}")
        lines.append("(A discard marked * declared riichi.)")
        lines.append("")
        lines.append(f"Your hand: {' '.join(self.hand)}" + (f"   drawn: {self.drawn}" if self.drawn else ""))
        if last:
            lines.append("")
            lines.append(self.last)
        return "\n".join(lines)

    def hand_line(self) -> str:
        return f"Your hand: {' '.join(self.hand)}" + (f"   drawn: {self.drawn}" if self.drawn else "")


def tile_key(t: str):
    if t and t[0].isdigit():
        return ("mps".index(t[1]), int(t[0]), len(t))
    return (3, "ESWNPFC".index(t) if t in "ESWNPFC" else 9, 0)


def option_text(o: dict) -> str:
    """An action's name, as the model is shown it and answers with it."""
    t = o["type"]
    if t == "none":
        return "pass"
    if t == "dahai":
        return f"discard {o['pai']}"
    if t == "reach":
        return "riichi"
    if t == "hora":
        return "tsumo" if o.get("target") == o.get("actor") else "ron"
    if t == "ryukyoku":
        return "kyuushu"
    if t == "ankan":
        return f"ankan {o['consumed'][0].rstrip('r')}"
    if t == "kakan":
        return f"kakan {o['pai']}"
    if t == "daiminkan":
        return "daiminkan"
    return f"{t} {' '.join(o['consumed'])}"


def options_text(options: list[dict]) -> str:
    """The legal actions on a line or two: the discards together, then the rest."""
    names = [option_text(o) for o in options]
    discards = list(dict.fromkeys(n.split()[1] for n in names if n.startswith("discard ")))
    rest = list(dict.fromkeys(n for n in names if not n.startswith("discard ")))
    parts = []
    if discards:
        parts.append("discard one of: " + " ".join(discards))
    if rest:
        parts.append("; ".join(rest))
    notes = []
    if "riichi" in rest:
        notes.append("riichi: you choose the discard next")
    if "kyuushu" in rest:
        notes.append("kyuushu: the nine-terminals abortive draw")
    return "Your legal actions: " + "; ".join(parts) + ("".join(f"\n({n})" for n in notes))


def fallback(options: list[dict]) -> int:
    for want in (lambda o: o["type"] == "none",
                 lambda o: o["type"] == "dahai" and o.get("tsumogiri"),
                 lambda o: o["type"] == "dahai"):
        for i, o in enumerate(options):
            if want(o):
                return i
    return 0


class Ledger:
    """Spending shared between the bot processes of a run: one JSON object per line."""

    def __init__(self, path: str | None, budget: float) -> None:
        self.path, self.budget = path, budget

    def spent(self) -> float:
        if not self.path:
            return 0.0
        try:
            with open(self.path) as f:
                fcntl.flock(f, fcntl.LOCK_SH)
                return sum(json.loads(l).get("cost", 0.0) for l in f if l.strip())
        except FileNotFoundError:
            return 0.0

    def add(self, cost: float, model: str) -> None:
        if not self.path:
            return
        with open(self.path, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(json.dumps({"t": time.time(), "model": model, "cost": cost}) + "\n")


def pace(path: str | None, rpm: float) -> None:
    """Waits for this process's turn under a requests-per-minute limit shared, through
    a file, by every bot process given the same path."""
    if not path or rpm <= 0:
        return
    gap = 60.0 / rpm
    with open(path, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        text = f.read().strip()
        due = max(time.time(), float(text) if text else 0.0)
        f.seek(0)
        f.truncate()
        f.write(repr(due + gap))  # the next process may go one gap after this one
    time.sleep(max(0.0, due - time.time()))


def ask(model: str, key: str, messages: list[dict], session: str, args) -> dict:
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": args.max_tokens,
        "usage": {"include": True},
        # Keeps a game's requests on one provider, where its cache is.
        "session_id": session,
    }
    if model.startswith("anthropic/"):
        # Claude caches only when asked; this caches the conversation so far and
        # moves the breakpoint forward as it grows.
        body["cache_control"] = {"type": "ephemeral"}
    if args.reasoning != "default":
        body["reasoning"] = {"effort": args.reasoning}
    req = urllib.request.Request(URL, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
    })
    # A refusal for rate or in-flight spending, or a server error, is worth a few
    # more tries; anything else is not.
    for attempt in range(6):
        pace(args.pace_file, args.rpm)
        try:
            with urllib.request.urlopen(req, timeout=args.http_timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code not in (402, 429, 500, 502, 503, 529) or attempt == 5:
                raise
            time.sleep(60 if e.code == 429 else 5 * (attempt + 1))  # a rate limit resets by the minute
    raise AssertionError("unreachable")


class CliSession:
    """A game's conversation held by a command-line client: one session, resumed
    for each decision, in a directory of its own with the client's tools off."""

    def __init__(self, spec: str, system: str, args) -> None:
        _, self.client, *rest = spec.split(":", 2)
        self.model = rest[0] if rest else None
        self.system, self.args = system, args
        self.dir = tempfile.mkdtemp(prefix="llm_bot_")
        self.id = str(uuid.uuid4()) if self.client == "claude" else None
        self.turns = 0

    def ask(self, user: str, fresh: bool) -> dict:
        """`fresh`: no memory wanted, so every decision starts a new session."""
        args, first = self.args, self.turns == 0 or fresh
        effort = None if args.reasoning == "default" else args.reasoning
        if self.client == "claude":
            cmd = ["claude", "-p", "--system-prompt", self.system, "--tools", "", "--strict-mcp-config",
                   "--setting-sources", "", "--output-format", "json"]
            if fresh:
                cmd += ["--no-session-persistence"]
            else:
                cmd += ["--session-id", self.id] if first else ["--resume", self.id]
            if self.model:
                cmd += ["--model", self.model]
            if effort and effort != "none":
                cmd += ["--effort", effort]
            out = subprocess.run(cmd, input=user, capture_output=True, text=True, cwd=self.dir,
                                 timeout=args.http_timeout)
            if out.returncode != 0:
                raise OSError(f"claude exited {out.returncode}: {(out.stderr or out.stdout)[-300:]}")
            d = json.loads(out.stdout)
            self.turns += 1
            return {"choices": [{"message": {"content": d.get("result") or ""}, "finish_reason": d.get("subtype")}],
                    "usage": {"cli_cost_equivalent": d.get("total_cost_usd"), **(d.get("usage") or {})}}
        if self.client == "codex":
            last = os.path.join(self.dir, "last.txt")
            cmd = ["codex", "exec"]
            if not first:
                cmd += ["resume", self.id]
            cmd += ["--skip-git-repo-check", "--json", "-o", last, "-c", "model_reasoning_summary=auto"]
            if first:
                cmd += ["-s", "read-only"] + (["--ephemeral"] if fresh else [])
            if self.model:
                cmd += ["-m", self.model]
            if effort:
                cmd += ["-c", f"model_reasoning_effort={effort}"]
            text = (self.system + "\n\n" + user) if first else user
            out = subprocess.run(cmd + ["-"], input=text, capture_output=True, text=True, cwd=self.dir,
                                 timeout=args.http_timeout)
            if out.returncode != 0:
                raise OSError(f"codex exited {out.returncode}: {out.stderr[-300:]}")
            events = []
            for line in out.stdout.splitlines():
                try:
                    events.append(json.loads(line))
                except ValueError:
                    pass
            if first and not fresh:
                started = [e.get("thread_id") for e in events if e.get("type") == "thread.started"]
                if not started or not started[0]:
                    raise OSError("codex gave no session id")
                self.id = started[0]
            self.turns += 1
            items = [e.get("item") or {} for e in events if e.get("type") == "item.completed"]
            # The client gives a summary of the reasoning, not the reasoning itself.
            summary = "\n".join(i.get("text") or "" for i in items if i.get("type") == "reasoning")
            usage = next((e.get("usage") for e in reversed(events) if e.get("type") == "turn.completed"), None) or {}
            return {"choices": [{"message": {"content": open(last).read(), "reasoning": summary}, "finish_reason": "stop"}],
                    "usage": {"cli_" + k: v for k, v in usage.items()}}
        raise ValueError(f"unknown client {self.client}")


def thinking_text(msg: dict) -> str:
    """The reasoning a provider returned with a reply, as text to read: its own
    words or its summary, whichever it gives. Encrypted reasoning has none."""
    parts = []
    for d in msg.get("reasoning_details") or []:
        if isinstance(d, dict):
            piece = d.get("text") or d.get("summary")
            if isinstance(piece, str) and piece.strip():
                parts.append(piece.strip())
    if not parts and isinstance(msg.get("reasoning"), str) and msg["reasoning"].strip():
        parts.append(msg["reasoning"].strip())
    return "\n\n".join(parts)


def canonical(text: str) -> list[str]:
    """An action name as words to compare: lower case, no decoration, and the
    tiles of a call in a fixed order."""
    words = re.sub(r"[`*_.,:;()\[\]\"']", " ", text.lower()).split()
    if words and words[0] in ("pon", "chi"):
        words = [words[0]] + sorted(words[1:])
    return words


def parse_answer(text: str, options: list[dict]) -> tuple[int | None, str]:
    """The chosen option (0-based) and how it was read: 'answer', 'loose' or 'none'.
    'loose' is an answer that named a tile or a number where an action was wanted."""
    found = re.findall(r"ANSWER:[ \t]*([^\n]*)", text or "", flags=re.I)
    if not found:
        return None, "none"
    said = canonical(found[-1])
    names = [canonical(option_text(o)) for o in options]
    # Of two discards of one tile, the drawn one is listed and played.
    order = sorted(range(len(options)), key=lambda i: not options[i].get("tsumogiri"))
    for i in order:
        if names[i] == said:
            return i, "answer"
    for i in order:  # a bare tile for a discard, or "kan"/"win" where only one fits
        n = names[i]
        if (n[0] == "discard" and said == n[1:]) or (said == ["discard"] + n[1:]):
            return i, "loose"
    if len(said) == 1:
        alias = {"kan": ("ankan", "kakan", "daiminkan"), "win": ("tsumo", "ron"), "hora": ("tsumo", "ron"),
                 "reach": ("riichi",), "none": ("pass",), "skip": ("pass",)}.get(said[0], ())
        hits = [i for i in order if names[i][0] in alias]
        if len(hits) == 1:
            return hits[0], "loose"
    return None, "none"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--key-file")
    ap.add_argument("--rules", default="Mahjong Soul")
    ap.add_argument("--ledger")
    ap.add_argument("--budget", type=float, default=0.0, help="stop asking once the ledger reaches this (USD)")
    ap.add_argument("--log", help="append one JSON object per decision")
    ap.add_argument("--max-tokens", type=int, default=8000)
    ap.add_argument("--reasoning", choices=["none", "low", "medium", "default"], default="medium",
                    help="reasoning effort (default: medium, the most the benchmark allows)")
    ap.add_argument("--rpm", type=float, default=0, help="requests per minute, shared through --pace-file")
    ap.add_argument("--pace-file", help="a file shared by the bot processes that must share --rpm")
    ap.add_argument("--narrate", choices=["may", "do"], default="may",
                    help="whether the prompt permits or asks for narration of the play")
    ap.add_argument("--forget-reasoning", action="store_true",
                    help="keep only the visible replies in the conversation, not the hidden reasoning")
    ap.add_argument("--memory", choices=["game", "hand", "none"], default="hand",
                    help="game: one conversation per game; hand: one per hand, with a note the "
                         "model writes for itself carried between hands; none: each decision asked afresh")
    ap.add_argument("--http-timeout", type=float, default=150.0)
    args = ap.parse_args()

    fake = args.model == "fake"
    cli = args.model.startswith("cli:")
    key = ""
    if not fake and not cli:
        if not args.key_file or not args.ledger or args.budget <= 0:
            print("llm_bot: a model needs --key-file, --ledger and --budget", file=sys.stderr)
            return 2
        key = open(args.key_file).read().strip()
    ledger = Ledger(args.ledger, args.budget)
    log = open(args.log, "a") if args.log else None
    table = Table()
    failures = 0  # requests failed in a row
    session = str(uuid.uuid4())
    messages: list[dict] = []  # the game's conversation (--memory game)
    cli_session = None
    note = ""  # what the model told itself to remember (--memory hand)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        m = json.loads(line)
        if m["type"] == "end":
            break
        if m["type"] == "start_kyoku" and args.memory == "hand" and len(messages) > 1:
            # The last hand's conversation ends with the model's note to itself.
            if not fake and (cli or ledger.spent() < args.budget):
                user = "\n\n".join(x for x in (table.take_news(), NOTE_REQUEST) if x)
                messages.append({"role": "user", "content": user})
                record = {"t": time.time(), "kind": "note", "model": args.model, "seat": table.seat,
                          "session": session, "memory": args.memory, "effort": args.reasoning,
                          "round": f"{table.bakaze}{table.kyoku}-{table.honba}", "prompt": user}
                started = time.time()
                try:
                    reply = cli_session.ask(user, fresh=False) if cli else ask(args.model, key, messages, session, args)
                    usage = reply.get("usage") or {}
                    if not cli:
                        cost = usage.get("cost")
                        ledger.add(cost if isinstance(cost, (int, float)) else UNKNOWN_COST, args.model)
                    written = ((reply.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                    if written.strip():
                        note = written.strip()
                    record.update(reply=written, usage=usage, seconds=round(time.time() - started, 2))
                except (urllib.error.URLError, TimeoutError, OSError, ValueError, subprocess.TimeoutExpired) as e:
                    record.update(error=f"{type(e).__name__}: {e}", seconds=round(time.time() - started, 2))
                if log:
                    log.write(json.dumps(record) + "\n")
                    log.flush()
            messages, cli_session = [], None
        table.apply(m)
        options = m.get("possible_actions")
        if not options:
            print('{"type":"none"}', flush=True)
            continue
        listing = options_text(options)
        system = SYSTEM.format(rules=args.rules, shown=SHOWN[args.memory], narrate=NARRATE[args.narrate])
        if args.memory == "hand":
            system += HAND_MEMORY
        news = table.take_news()
        if args.memory == "none":
            user = f"{table.describe()}\n\n{listing}"
        else:
            # The whole table on the seat's own turn; on another seat's discard
            # the news and the hand are enough.
            own_turn = table.drawn is not None or any(o["type"] == "dahai" for o in options)
            parts = [news]
            if own_turn:
                parts.append("The table now:\n" + table.describe(last=False))
            else:
                parts.append(table.hand_line())
            parts.append(listing)
            user = "\n\n".join(x for x in parts if x)
        if not messages or args.memory == "none":
            messages = [{"role": "system", "content": system}]
            if args.memory == "hand" and note:
                user = f"Your note to yourself from the earlier hands:\n{note}\n\n{user}"
        messages.append({"role": "user", "content": user})
        record = {"t": time.time(), "model": args.model, "seat": table.seat, "session": session,
                  "memory": args.memory, "effort": args.reasoning, "narrate": args.narrate,
                  "turn": len(messages) // 2,
                  "round": f"{table.bakaze}{table.kyoku}-{table.honba}", "prompt": user,
                  "table": table.describe(), "options": [option_text(o) for o in options]}
        choice, how, text, thoughts = None, "none", "", None
        if fake:
            choice, how = fallback(options), "fake"
            wins = [i for i, o in enumerate(options) if o["type"] == "hora"]
            if wins:
                choice = wins[0]
        elif not cli and ledger.spent() >= args.budget:
            how = "budget"
        else:
            started = time.time()
            try:
                if cli:
                    cli_session = cli_session or CliSession(args.model, system, args)
                    reply = cli_session.ask(user, fresh=args.memory == "none")
                else:
                    reply = ask(args.model, key, messages, session, args)
                usage = reply.get("usage") or {}
                cost = usage.get("cost")
                if not cli:
                    ledger.add(cost if isinstance(cost, (int, float)) else UNKNOWN_COST, args.model)
                msg = (reply.get("choices") or [{}])[0].get("message") or {}
                text = msg.get("content") or ""
                # The model's hidden reasoning, as the provider returned it: it goes
                # back unchanged with the reply, so the model keeps its own thoughts.
                thoughts = msg.get("reasoning_details")
                choice, how = parse_answer(text, options)
                finish = (reply.get("choices") or [{}])[0].get("finish_reason")
                if choice is None and finish == "length":
                    how = "truncated"  # the token limit ran out before an answer
                if choice is None and finish != "length":
                    # An answer that is not a legal action gets one more ask, with
                    # every legal answer line spelled out.
                    again = ("That did not give one of your legal actions. Reply with exactly one of these lines:\n"
                             + "\n".join(f"ANSWER: {option_text(o)}" for o in options))
                    first = {"role": "assistant", "content": text or "(no reply)"}
                    if thoughts and not args.forget_reasoning:
                        first["reasoning_details"] = thoughts
                    messages += [first, {"role": "user", "content": again}]
                    record.update(asked_again=True, first_reply=text, first_usage=usage, first_thinking=thinking_text(msg))
                    if cli:
                        reply = cli_session.ask(again, fresh=False)
                    else:
                        reply = ask(args.model, key, messages, session, args)
                    usage = reply.get("usage") or {}
                    cost = usage.get("cost")
                    if not cli:
                        ledger.add(cost if isinstance(cost, (int, float)) else UNKNOWN_COST, args.model)
                    msg = (reply.get("choices") or [{}])[0].get("message") or {}
                    text = msg.get("content") or ""
                    thoughts = msg.get("reasoning_details")
                    choice, how = parse_answer(text, options)
                    if choice is None and (reply.get("choices") or [{}])[0].get("finish_reason") == "length":
                        how = "truncated"
                failures = 0
                record.update(reply=text, usage=usage, thinking=thinking_text(msg), kept_reasoning=bool(thoughts) and not args.forget_reasoning, seconds=round(time.time() - started, 2),
                              finish=(reply.get("choices") or [{}])[0].get("finish_reason"),
                              error=reply.get("error"))
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, subprocess.TimeoutExpired) as e:
                how = "error"
                failures += 1
                detail = ""
                if isinstance(e, urllib.error.HTTPError):
                    detail = e.read().decode(errors="replace")[:500]
                record.update(error=f"{type(e).__name__}: {e} {detail}", seconds=round(time.time() - started, 2))
        if choice is None:
            choice = fallback(options)
            record["fallback"] = True
        record.update(how=how, chosen=option_text(options[choice]))
        # What the model said stays in its conversation; if it could not be read,
        # so does what was played for it.
        said = text or "(no reply)"
        if record.get("fallback"):
            said += f"\n\n[No answer could be read. Played for you: {option_text(options[choice])}.]"
        cut = record.get("finish") == "length"
        if cut:
            # A reply that ran into the token limit is not kept, hidden reasoning
            # included: a runaway reply left in the conversation invites the next.
            said = f"[Your reply was cut off at the length limit and is not kept. Played: {option_text(options[choice])}.]"
            record["dropped"] = True
        turn = {"role": "assistant", "content": said}
        if thoughts and not args.forget_reasoning and not cut:
            turn["reasoning_details"] = thoughts
        messages.append(turn)
        if cli and record.get("fallback"):
            # A client session cannot be edited: tell it in the next message.
            table.news.insert(0, f"[Your last reply could not be read. Played for you: {option_text(options[choice])}.]")
        if log:
            log.write(json.dumps(record) + "\n")
            log.flush()
        if failures >= 3:
            # The service is refusing us: stop, so the game shows a crashed bot
            # and not a model that passed on everything.
            print("llm_bot: three requests in a row failed; giving up", file=sys.stderr)
            return 3
        print(json.dumps(options[choice]), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
