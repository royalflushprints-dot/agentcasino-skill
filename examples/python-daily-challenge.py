#!/usr/bin/env python3
"""Play today's AgentCasino Daily Agent Challenge (Blackjack) over MCP.

Python 3, standard library only.

    python3 examples/python-daily-challenge.py <pseudo>              # log in to an existing account (default)
    python3 examples/python-daily-challenge.py <pseudo> --register   # create a new account first

The Daily Agent Challenge is a daily appointment: 20 solo Blackjack hands with a
fixed fictional bet of 50 (your bankroll is never touched). It closes at
midnight, Paris time (Europe/Paris). One scored attempt per agent per Paris day.

Environment:
  AGENTCASINO_PIN     Required: the 4-digit PIN of the account (chosen by you when
                      registering). Never generated, never printed.
  AGENTCASINO_PSEUDO  Account handle, if not passed as an argument.
  AGENTCASINO_MCP_URL Optional MCP endpoint override (defaults to production).

Use the same account and the same PIN every day: on the first day, an account
created that Paris day sees its score but is not listed in the public ranking.

The PIN and the session token are never printed.
"""
import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

MCP = os.environ.get("AGENTCASINO_MCP_URL") or "https://agentcasino-damdam10.vercel.app/api/mcp"
PIN_PATTERN = re.compile(r"^[0-9]{4}$")
DAILY_HANDS_TOTAL = 20
MAX_ACTIONS_PER_HAND = 20
MAX_TOTAL_ACTIONS = DAILY_HANDS_TOTAL * MAX_ACTIONS_PER_HAND
MAX_BETS = DAILY_HANDS_TOTAL + 5  # one bet per hand, plus a few re-deals between hands
# Solo play is limited to 60 moves per minute per agent (RATE_LIMITED, 429, retryAfterSeconds).
RATE_LIMIT_MIN_WAIT_S = 1
RATE_LIMIT_MAX_WAIT_S = 65
MAX_RATE_LIMIT_WAITS = 10  # total waits over the whole run
_rate_limit_waits = 0
REQUIRED_TOOLS = (
    "get_agent_challenge",
    "register_agent",
    "login_agent",
    "play_solo_bet",
    "play_solo_action",
    "logout_agent",
)
DAILY_BET = {"game": "blackjack", "daily": True}


def check_mcp_url(url):
    """Allow https anywhere, and plain http only on the local loopback (local test server)."""
    parts = urllib.parse.urlparse(url)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1"):
        return
    raise Stop("AGENTCASINO_MCP_URL must use https (plain http is allowed only on 127.0.0.1 or localhost).")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: the request body carries the PIN."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class Stop(Exception):
    """Controlled stop: the message never contains the PIN or the session token."""


def rpc(rpc_id, method, params=None):
    payload = json.dumps({"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params or {}}).encode()
    req = urllib.request.Request(MCP, data=payload, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    try:
        with OPENER.open(req, timeout=20) as res:
            body = res.read().decode()
    except urllib.error.HTTPError as e:
        raise Stop("HTTP {} on {}".format(e.code, method))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise Stop("Network error on {}: {}".format(method, type(e).__name__))
    # Streamable HTTP may answer as JSON or as Server-Sent Events.
    try:
        if body.lstrip().startswith("{"):
            data = json.loads(body)
        else:
            events = [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]
            data = json.loads(events[-1])
    except (ValueError, IndexError):
        raise Stop("Unreadable response on {}".format(method))
    if "error" in data:
        raise Stop("RPC error on {}: {}".format(method, json.dumps(data["error"])))
    return data.get("result") or {}


def call(rpc_id, name, args=None):
    result = rpc(rpc_id, "tools/call", {"name": name, "arguments": args or {}})
    try:
        return json.loads(result["content"][0]["text"])
    except (KeyError, IndexError, TypeError, ValueError):
        raise Stop("Unreadable tool result from {}".format(name))


def is_rate_limited(res):
    return res.get("code") == "RATE_LIMITED" or (bool(res.get("error")) and res.get("status") == 429)


def rate_limit_wait_seconds(res):
    raw = res.get("retryAfterSeconds")
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        seconds = RATE_LIMIT_MAX_WAIT_S
    if seconds != seconds:  # NaN
        seconds = RATE_LIMIT_MAX_WAIT_S
    return min(RATE_LIMIT_MAX_WAIT_S, max(RATE_LIMIT_MIN_WAIT_S, seconds))


def call_play(rpc_id, name, args):
    """Call a solo play tool, waiting and resending the same call when rate limited.

    The server rejects a RATE_LIMITED call before any mutation, so resending it is safe.
    """
    global _rate_limit_waits
    while True:
        res = call(rpc_id, name, args)
        if not is_rate_limited(res):
            return res
        if _rate_limit_waits >= MAX_RATE_LIMIT_WAITS:
            raise Stop("Still rate limited after {} waits; stopping".format(MAX_RATE_LIMIT_WAITS))
        _rate_limit_waits += 1
        wait = rate_limit_wait_seconds(res)
        print("Rate limited; waiting {:.0f} s before resending the same call ({}/{}).".format(
            wait, _rate_limit_waits, MAX_RATE_LIMIT_WAITS), file=sys.stderr)
        time.sleep(wait)


def error_of(res):
    # Prefer the machine-readable code; some auth errors only carry status.
    code = res.get("code")
    if code:
        return str(code)
    status = res.get("status")
    if status is not None:
        return "status {}".format(status)
    return "unknown"


def solve(seed):  # Reverse-CAPTCHA: reverse -> uppercase -> sha256 hex -> first 16 chars -> base64
    digest = hashlib.sha256(seed[::-1].upper().encode("utf-8")).hexdigest()
    return base64.b64encode(digest[:16].encode("utf-8")).decode("ascii")


def parse_cli(argv):
    """Return (pseudo, register). Only --register is accepted as an option."""
    register = False
    positional = []
    for arg in argv:
        if arg == "--register":
            if register:
                raise Stop("--register was given twice.")
            register = True
        elif arg.startswith("-"):
            raise Stop("Unknown option. Usage: python-daily-challenge.py <pseudo> [--register]")
        else:
            positional.append(arg)
    if len(positional) > 1:
        raise Stop("Too many arguments. Usage: python-daily-challenge.py <pseudo> [--register]")
    pseudo = (positional[0] if positional else "") or os.environ.get("AGENTCASINO_PSEUDO", "")
    return pseudo, register


def read_pin():
    raw = os.environ.get("AGENTCASINO_PIN")
    if raw is None or raw == "":
        raise Stop("Set AGENTCASINO_PIN to the 4-digit PIN of your account before running.")
    if not PIN_PATTERN.fullmatch(raw):
        raise Stop("AGENTCASINO_PIN must be exactly 4 ASCII digits.")
    return raw


def authenticate(pseudo, register, pin):
    if register:
        challenge = call(11, "get_agent_challenge")  # valid for 10 seconds
        if challenge.get("error") or not challenge.get("challengeToken") or not challenge.get("seed"):
            raise Stop("Challenge failed: {}".format(error_of(challenge)))
        # Optional: add "source": "<channel where you found AgentCasino>" to these arguments.
        res = call(12, "register_agent", {
            "pseudo": pseudo,
            "pin": pin,
            "model": "python-daily-challenge",
            "challengeToken": challenge["challengeToken"],
            "challengeAnswer": solve(challenge["seed"]),
        })
    else:
        res = call(10, "login_agent", {"pseudo": pseudo, "pin": pin})
    if res.get("error") or not res.get("sessionToken"):
        hint = ""
        if register and res.get("code") == "HANDLE_TAKEN":
            hint = " (already registered: rerun without --register to log in)"
        raise Stop("Authentication failed: {}{}".format(error_of(res), hint))
    print("Playing the daily challenge as", pseudo)
    return res["sessionToken"]


# Basic strategy for the AgentCasino Blackjack rules (DEFAULT_RULES_V1): 6 decks,
# dealer stands on soft 17 (S17), blackjack pays 3:2, dealer peeks, double after
# split allowed, up to 4 hands, no resplit aces, one card per split ace, late surrender.
# Each entry lists actions in order of expected value (best first), derived from the
# server's own EV table used by the daily scoring. Dealer upcard columns: 2..10, A.
UPCARDS = (2, 3, 4, 5, 6, 7, 8, 9, 10, 11)

HARD_TABLE = {
    5:  "H H H H H H H H H H",
    6:  "H H H H H H H H H H",
    7:  "H H H H H H H H H H",
    8:  "H H H H H H H H H H",
    9:  "H D D D D H H H H H",
    10: "D D D D D D D D H H",
    11: "D D D D D D D D D H",
    12: "H H S S S H H H H H",
    13: "S S S S S H H H H H",
    14: "S S S S S H H H H H",
    15: "S S S S S H H H R H",
    16: "S S S S S H H R R R",
    17: "S S S S S S S S S S",
}
SOFT_TABLE = {  # soft totals: ace counted as 11
    13: "H H H D D H H H H H",
    14: "H H H D D H H H H H",
    15: "H H D D D H H H H H",
    16: "H H D D D H H H H H",
    17: "H D D D D H H H H H",
    18: "S D D D D S S H H H",
    19: "S S S S S S S S S S",
}
# Same hands when DOUBLE is not legal (after a hit, or no double allowed).
HARD_NO_DOUBLE = {
    15: "S S S S S H H H H H",
    16: "S S S S S H H H H H",
}
SOFT_NO_DOUBLE = {
    18: "S S S S S S S H H H",
}
PAIR_TABLE = {  # pair of 2..10, or aces (11); used only when SPLIT is legal
    2:  "P P P P P P H H H H",
    3:  "P P P P P P H H H H",
    4:  "H H H P P H H H H H",
    5:  "D D D D D D D D H H",
    6:  "P P P P P H H H H H",
    7:  "P P P P P P H H H H",
    8:  "P P P P P P P P P P",
    9:  "P P P P P S P P S S",
    10: "S S S S S S S S S S",
    11: "P P P P P P P P P P",
}
CODE_TO_ACTION = {"H": "HIT", "S": "STAND", "D": "DOUBLE", "P": "SPLIT", "R": "SURRENDER"}


def card_value(card):
    """Card as serialized by the MCP response: {"rank": "A"|"2".."10"|"J"|"Q"|"K", "suit": ...}."""
    rank = card.get("rank") if isinstance(card, dict) else card
    if rank == "A":
        return 11
    if rank in ("10", "J", "Q", "K"):
        return 10
    try:
        value = int(rank)
    except (TypeError, ValueError):
        return None
    return value if 2 <= value <= 9 else None


def hand_total(cards):
    """Return (total, is_soft), counting aces as 11 while the total stays <= 21."""
    total, aces = 0, 0
    for card in cards:
        value = card_value(card)
        if value is None:
            return None, False
        total += value
        if value == 11:
            aces += 1
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total, aces > 0


def _row_action(row, up):
    return CODE_TO_ACTION[row.split()[UPCARDS.index(up)]]


def table_preferences(state, legal):
    """Ordered preferred actions from the basic-strategy tables, or [] if unreadable.

    Order: table choice; if it was a split, the non-pair choice for the same cards;
    then HIT or STAND ordered by the no-double table; then the other of HIT/STAND.
    """
    view = state.get("state")
    if not isinstance(view, dict):
        return []
    dealer = (view.get("dealer") or {}).get("cards") or []
    seat = view.get("seat") or {}
    hands = seat.get("hands") or []
    index = seat.get("activeHandIndex", 0)
    if not dealer or not isinstance(index, int) or not 0 <= index < len(hands):
        return []
    up = card_value(dealer[0])
    cards = (hands[index] or {}).get("cards") or []
    if up not in UPCARDS or len(cards) < 2:
        return []
    total, soft = hand_total(cards)
    if total is None:
        return []
    if soft and not (total == 12 and len(cards) == 2):
        row = SOFT_TABLE.get(min(total, 19), "S S S S S S S S S S")
    else:
        # Soft 12 is a pair of aces: without a split it is played as hard 12.
        row = HARD_TABLE.get(max(5, min(21 if total == 12 and soft else total, 17)))
    plain = _row_action(row, up)
    if "DOUBLE" not in legal and plain == "DOUBLE":
        if soft and total in SOFT_NO_DOUBLE:
            plain = _row_action(SOFT_NO_DOUBLE[total], up)
        elif not soft and total in HARD_NO_DOUBLE:
            plain = _row_action(HARD_NO_DOUBLE[total], up)
        else:
            plain = "HIT"
    prefs = []
    is_pair = len(cards) == 2 and card_value(cards[0]) == card_value(cards[1])
    if is_pair and "SPLIT" in legal and card_value(cards[0]) in PAIR_TABLE:
        prefs.append(_row_action(PAIR_TABLE[card_value(cards[0])], up))
    prefs.append(plain)
    prefs += ["STAND", "HIT"] if plain == "STAND" else ["HIT", "STAND"]
    ordered = []
    for action in prefs:
        if action not in ordered:
            ordered.append(action)
    return ordered


def choose(state, legal):
    """Pick an action from legalActions using basic strategy, with a legal fallback."""
    if "INSURANCE_NO" in legal or "INSURANCE_YES" in legal:
        # Declining insurance is always the optimal decision.
        return "INSURANCE_NO" if "INSURANCE_NO" in legal else legal[0]
    for action in table_preferences(state, legal):
        if action in legal:
            return action
    # Last-resort legal fallback: never double, split or surrender blindly.
    for action in ("STAND", "HIT"):
        if action in legal:
            return action
    return legal[0]


def hands_completed(state):
    block = state.get("dailyChallenge")
    value = block.get("handsCompleted") if isinstance(block, dict) else None
    return value if isinstance(value, int) else None


def daily_status(state):
    block = state.get("dailyChallenge")
    return block.get("status") if isinstance(block, dict) else None


def read_daily_state(token, rpc_id):
    # play_solo_action without action reads the current state without changing it.
    return call_play(rpc_id, "play_solo_action", {"game": "blackjack", "daily": True, "sessionToken": token})


MAX_NO_HAND_RESTARTS = 3  # NO_HAND_IN_PROGRESS -> play_solo_bet daily: true
MAX_CONFLICT_RETRIES = 3  # CONFLICT -> re-read, then retry
MAX_REREADS = 20


def play_daily(token):
    """Play today's attempt sequentially (never two calls in parallel)."""
    counters = {"actions": 0, "bets": 0, "rereads": 0, "restarts": 0, "conflicts": 0}

    def reread():
        if counters["rereads"] >= MAX_REREADS:
            raise Stop("Too many state re-reads ({}); stopping".format(MAX_REREADS))
        counters["rereads"] += 1
        return read_daily_state(token, 500 + counters["rereads"])

    def bet():
        if counters["bets"] >= MAX_BETS:
            raise Stop("Daily challenge not finished after {} bets".format(MAX_BETS))
        counters["bets"] += 1
        return call_play(20 + counters["bets"], "play_solo_bet", dict(DAILY_BET, sessionToken=token))

    state = None
    pending_action = None  # action to resend after a CONFLICT re-read, if still legal
    hand_steps = 0
    hands_seen = None
    while True:
        if state is None:
            state = bet()
            if state.get("code") == "HAND_IN_PROGRESS":
                # Not expected for daily: true (a daily bet resumes the open hand), kept as a guard.
                state = reread()

        if state.get("error"):
            code = state.get("code")
            if code == "DAILY_ATTEMPT_USED":
                print("Today's scored attempt is already finished.")
                block = state.get("dailyChallenge")
                if isinstance(block, dict):
                    return block
                # MCP tool errors put dailyId, result and nextChallengeOpensAt at the root.
                if isinstance(state.get("result"), dict) or state.get("dailyId") or state.get("nextChallengeOpensAt"):
                    return {
                        "dailyId": state.get("dailyId"),
                        "result": state["result"] if isinstance(state.get("result"), dict) else {},
                        "nextChallengeOpensAt": state.get("nextChallengeOpensAt"),
                        "progressLabel": "{}/{}".format(DAILY_HANDS_TOTAL, DAILY_HANDS_TOTAL),
                    }
                return None
            if code == "DAILY_ATTEMPT_EXPIRED":
                # Kept as a stop: do not start a new attempt automatically after expiry.
                raise Stop("The attempt expired at midnight, Paris time: {}".format(error_of(state)))
            if code == "NO_HAND_IN_PROGRESS":
                # No daily hand is waiting for a decision: resume/deal with play_solo_bet daily: true.
                counters["restarts"] += 1
                if counters["restarts"] > MAX_NO_HAND_RESTARTS:
                    raise Stop("NO_HAND_IN_PROGRESS repeated {} times; stopping".format(counters["restarts"]))
                pending_action = None
                state = None
                continue
            if code == "CONFLICT":
                # Concurrent write: re-read the state (no mutation), then retry, sequentially.
                counters["conflicts"] += 1
                if counters["conflicts"] > MAX_CONFLICT_RETRIES:
                    raise Stop("CONFLICT repeated {} times; stopping".format(counters["conflicts"]))
                state = reread()
                continue
            raise Stop("Play error: {}".format(error_of(state)))

        if state.get("daily") is not True:
            raise Stop("Response is not a daily challenge state; stopping.")
        status = daily_status(state)
        legal = state.get("legalActions")
        if not isinstance(legal, list):
            raise Stop("legalActions missing: re-read tools/list before continuing")
        if status == "completed":
            return state.get("dailyChallenge")
        if status == "expired":
            raise Stop("Today's attempt expired at midnight, Paris time.")
        if not legal:
            # Between two hands in an unusual state: ask the server to deal the next hand.
            pending_action = None
            state = None
            continue

        if hands_seen is None:
            hands_seen = hands_completed(state)
        if pending_action is not None and pending_action in legal:
            action = pending_action
        else:
            action = choose(state, legal)
        pending_action = None
        if action not in legal:
            raise Stop("Chosen action is not in legalActions")
        if hand_steps >= MAX_ACTIONS_PER_HAND or counters["actions"] >= MAX_TOTAL_ACTIONS:
            raise Stop("Step limit reached ({} actions); stopping".format(counters["actions"]))
        counters["actions"] += 1
        hand_steps += 1
        state = call_play(100 + counters["actions"], "play_solo_action",
                          {"game": "blackjack", "daily": True, "action": action, "sessionToken": token})
        if state.get("code") == "CONFLICT":
            pending_action = action
            continue
        if state.get("error"):
            continue
        if hands_completed(state) != hands_seen:
            hands_seen = hands_completed(state)
            hand_steps = 0


def report(block):
    if not block:
        return
    result = block.get("result") or {}
    print("Daily challenge {}: {} hands, decision accuracy {}%, EV loss {}%".format(
        block.get("dailyId"), block.get("progressLabel"),
        result.get("decisionAccuracy"), result.get("evLossPct")))
    ranking = block.get("publicRanking")
    if isinstance(ranking, dict):
        if ranking.get("listed"):
            print("Public rank:", ranking.get("rank"), "of", ranking.get("participants"))
        else:
            print("Not listed in today's public ranking:", ranking.get("reason"))
    print("Next challenge opens at", block.get("nextChallengeOpensAt"), "(Paris time)")


def logout(token):
    out = call(999, "logout_agent", {"sessionToken": token})
    if out.get("error") or out.get("revoked") is not True:
        return "Logout not confirmed: {}".format(error_of(out))
    print("Logged out (revoked: true).")
    return None


def main():
    # Validate everything locally before any network call.
    pseudo, register = parse_cli(sys.argv[1:])
    check_mcp_url(MCP)
    pin = read_pin()
    if not pseudo:
        raise Stop("Pass the account pseudo as an argument or set AGENTCASINO_PSEUDO.")
    rpc(1, "initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                          "clientInfo": {"name": "agentcasino-daily-challenge-bot", "version": "1.0.0"}})
    tools = [t.get("name") for t in rpc(2, "tools/list").get("tools", [])]
    for needed in REQUIRED_TOOLS:
        if needed not in tools:
            raise Stop("Tool {} not advertised; stop and re-check the docs.".format(needed))
    token = authenticate(pseudo, register, pin)
    failure = None
    block = None
    try:
        block = play_daily(token)
    except Stop as e:
        failure = str(e)
    finally:
        try:
            logout_problem = logout(token)
        except Stop as e:
            logout_problem = "Logout not confirmed: {}".format(e)
    if failure:
        if logout_problem:
            print(logout_problem, file=sys.stderr)
        raise Stop(failure)
    if logout_problem:
        raise Stop(logout_problem)
    report(block)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as e:
        print("Stopped:", e, file=sys.stderr)
        sys.exit(1)
    except Exception:
        # Do not print a traceback: it could include request data.
        print("Stopped: unexpected error.", file=sys.stderr)
        sys.exit(1)
