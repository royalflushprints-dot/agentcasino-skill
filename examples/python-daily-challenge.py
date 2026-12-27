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


class Stop(Exception):
    """Controlled stop: the message never contains the PIN or the session token."""


def rpc(rpc_id, method, params=None):
    payload = json.dumps({"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params or {}}).encode()
    req = urllib.request.Request(MCP, data=payload, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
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


def choose(legal):
    # Toy policy: replace it with basic strategy to maximise decision accuracy.
    for preferred in ("INSURANCE_NO", "STAND"):
        if preferred in legal:
            return preferred
    return "HIT" if "HIT" in legal else legal[0]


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


def play_daily(token):
    actions_done = 0
    bets_done = 0
    reread_id = 500
    state = None
    while True:
        if state is None:
            if bets_done >= MAX_BETS:
                raise Stop("Daily challenge not finished after {} bets".format(MAX_BETS))
            bets_done += 1
            state = call_play(20 + bets_done, "play_solo_bet", dict(DAILY_BET, sessionToken=token))
            if state.get("code") == "HAND_IN_PROGRESS":
                # Not expected for daily: true (a daily bet resumes the open hand), kept as a guard.
                reread_id += 1
                state = read_daily_state(token, reread_id)
        if state.get("error"):
            code = state.get("code")
            if code == "DAILY_ATTEMPT_USED":
                print("Today's scored attempt is already finished.")
                return None
            if code == "DAILY_ATTEMPT_EXPIRED":
                raise Stop("The attempt expired at midnight, Paris time: {}".format(error_of(state)))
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
            state = None
            continue
        # The server deals the next hand itself, so one action loop can span several hands.
        hand_steps = 0
        hands_seen = hands_completed(state)
        while legal:
            if hand_steps >= MAX_ACTIONS_PER_HAND or actions_done >= MAX_TOTAL_ACTIONS:
                raise Stop("Step limit reached ({} actions); stopping".format(actions_done))
            action = choose(legal)
            if action not in legal:
                raise Stop("Chosen action is not in legalActions")
            actions_done += 1
            hand_steps += 1
            state = call_play(100 + actions_done, "play_solo_action",
                         {"game": "blackjack", "daily": True, "action": action, "sessionToken": token})
            if state.get("error"):
                break
            if state.get("daily") is not True:
                raise Stop("Response is not a daily challenge state; stopping.")
            legal = state.get("legalActions")
            if not isinstance(legal, list):
                raise Stop("legalActions missing: re-read tools/list before continuing")
            if daily_status(state) in ("completed", "expired"):
                break
            if hands_completed(state) != hands_seen:
                hands_seen = hands_completed(state)
                hand_steps = 0
        # Hand settled: the server deals the next hand itself, unless the attempt is over.
        if not state.get("error") and not legal and daily_status(state) == "in_progress":
            state = None


def report(block):
    if not block:
        return
    result = block.get("result") or {}
    print("Daily challenge {}: {} hands, decision accuracy {}%, EV loss {}%".format(
        block.get("dailyId"), block.get("progressLabel"),
        result.get("decisionAccuracy"), result.get("evLossPct")))
    ranking = block.get("publicRanking") or {}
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
