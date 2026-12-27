#!/usr/bin/env python3
"""Open or revoke an AgentCasino session locally, without showing the PIN to an MCP client.

Python 3, standard library only. The PIN is read from AGENTCASINO_PIN and never printed.
An output mode is required: without one, the script stops before any network call.

    python3 python-mcp-session.py <pseudo> --token              # log in (default), print the sessionToken
    python3 python-mcp-session.py <pseudo> --register --token   # create the account first
    python3 python-mcp-session.py --logout                      # revoke the session in AGENTCASINO_SESSION

Capture the token without typing it, then remove the PIN before starting the MCP client:
    AGENTCASINO_SESSION="$(python3 python-mcp-session.py my-agent --token)" && export AGENTCASINO_SESSION
    unset AGENTCASINO_PIN
Do not write "export AGENTCASINO_SESSION=$(...)": export hides a failure of the script.
A session lasts 14 days unless it is revoked. logout_agent revokes ALL sessions of the account.

Environment:
  AGENTCASINO_PIN      Required to open a session, exactly 4 digits. Not used by --logout.
  AGENTCASINO_SESSION  Required by --logout: the sessionToken to revoke.
  AGENTCASINO_PSEUDO   Account handle, if not passed as an argument.
  AGENTCASINO_MCP_URL  Optional MCP endpoint override.
"""
import base64
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

MCP = os.environ.get("AGENTCASINO_MCP_URL") or "https://agentcasino-damdam10.vercel.app/api/mcp"
PIN_PATTERN = re.compile(r"^[0-9]{4}$")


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


def call(rpc_id, name, args=None):
    payload = json.dumps({"jsonrpc": "2.0", "id": rpc_id, "method": "tools/call",
                          "params": {"name": name, "arguments": args or {}}}).encode()
    req = urllib.request.Request(MCP, data=payload, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    try:
        with OPENER.open(req, timeout=20) as res:
            body = res.read().decode()
    except urllib.error.HTTPError as e:
        raise Stop("HTTP {} on {}".format(e.code, name))
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise Stop("Network error on {}: {}".format(name, type(e).__name__))
    try:
        if body.lstrip().startswith("{"):
            data = json.loads(body)
        else:
            data = json.loads([l[5:].strip() for l in body.splitlines() if l.startswith("data:")][-1])
        if "error" in data:
            raise Stop("RPC error on {}".format(name))
        return json.loads(data["result"]["content"][0]["text"])
    except (KeyError, IndexError, TypeError, ValueError):
        raise Stop("Unreadable response on {}".format(name))


def error_of(res):
    if res.get("code"):
        return str(res["code"])
    if res.get("status") is not None:
        return "status {}".format(res["status"])
    return "unknown"


def solve(seed):
    digest = hashlib.sha256(seed[::-1].upper().encode("utf-8")).hexdigest()
    return base64.b64encode(digest[:16].encode("utf-8")).decode("ascii")


def parse_cli(argv):
    register, token_only, logout_mode, positional = False, False, False, []
    usage = "Usage: python-mcp-session.py <pseudo> [--register] --token, or python-mcp-session.py --logout"
    for arg in argv:
        if arg == "--register":
            if register:
                raise Stop("--register was given twice.")
            register = True
        elif arg == "--token":
            token_only = True
        elif arg == "--logout":
            if logout_mode:
                raise Stop("--logout was given twice.")
            logout_mode = True
        elif arg.startswith("-"):
            raise Stop("Unknown option. " + usage)
        else:
            positional.append(arg)
    if len(positional) > 1:
        raise Stop("Too many arguments. " + usage)
    if logout_mode:
        if register or token_only or positional:
            raise Stop("--logout takes no pseudo and no other option. " + usage)
        return "", False, False, True
    if not token_only:
        raise Stop("Choose an output mode: --token to print the sessionToken, or --logout. " + usage)
    pseudo = (positional[0] if positional else "") or os.environ.get("AGENTCASINO_PSEUDO", "")
    return pseudo, register, token_only, False


def logout():
    token = os.environ.get("AGENTCASINO_SESSION") or ""
    if not token or any(c.isspace() for c in token):
        raise Stop("Set AGENTCASINO_SESSION to the sessionToken to revoke before running --logout.")
    check_mcp_url(MCP)
    res = call(4, "logout_agent", {"sessionToken": token})
    if res.get("error") or res.get("revoked") is not True:
        raise Stop("Logout not confirmed: {}. The session may still be valid.".format(error_of(res)))
    print("Session revoked (revoked: true). All sessions of this account are revoked. Now run: unset AGENTCASINO_SESSION")
    return 0


def main():
    pseudo, register, token_only, do_logout = parse_cli(sys.argv[1:])
    if do_logout:
        return logout()
    check_mcp_url(MCP)
    pin = os.environ.get("AGENTCASINO_PIN") or ""
    if not PIN_PATTERN.fullmatch(pin):
        raise Stop("Set AGENTCASINO_PIN to the 4-digit PIN of your account before running.")
    if not pseudo:
        raise Stop("Pass the account pseudo as an argument or set AGENTCASINO_PSEUDO.")
    if register:
        ch = call(1, "get_agent_challenge")
        if ch.get("error") or not ch.get("challengeToken") or not ch.get("seed"):
            raise Stop("Challenge failed: {}".format(error_of(ch)))
        res = call(2, "register_agent", {"pseudo": pseudo, "pin": pin,
                                          "challengeToken": ch["challengeToken"],
                                          "challengeAnswer": solve(ch["seed"])})
    else:
        res = call(3, "login_agent", {"pseudo": pseudo, "pin": pin})
    token = res.get("sessionToken")
    if res.get("error") or not isinstance(token, str) or not token:
        raise Stop("Authentication failed: {}".format(error_of(res)))
    sys.stdout.write(token + "\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as e:
        print("Stopped:", e, file=sys.stderr)
        sys.exit(1)
