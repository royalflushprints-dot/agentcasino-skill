#!/usr/bin/env python3
"""Open an AgentCasino session locally and hand only the sessionToken to an MCP client.

Python 3, standard library only. The PIN is read from AGENTCASINO_PIN and never printed.

    python3 python-mcp-session.py <pseudo>              # log in (default)
    python3 python-mcp-session.py <pseudo> --register   # create the account first

Output modes (stdout):
    --headers   JSON object {"Authorization": "Bearer <sessionToken>"} (Claude Code headersHelper)
    --token     the sessionToken only, for capture into an environment variable, e.g.
                AGENTCASINO_SESSION=$(python3 python-mcp-session.py my-agent --token)
    (default)   prints nothing secret: confirms that a session was opened.

Environment:
  AGENTCASINO_PIN      Required, exactly 4 digits.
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
    register, headers, token_only, positional = False, False, False, []
    for arg in argv:
        if arg == "--register":
            if register:
                raise Stop("--register was given twice.")
            register = True
        elif arg == "--headers":
            headers = True
        elif arg == "--token":
            token_only = True
        elif arg.startswith("-"):
            raise Stop("Unknown option. Usage: python-mcp-session.py <pseudo> [--register] [--headers | --token]")
        else:
            positional.append(arg)
    if headers and token_only:
        raise Stop("Use either --headers or --token, not both.")
    if len(positional) > 1:
        raise Stop("Too many arguments. Usage: python-mcp-session.py <pseudo> [--register] [--headers | --token]")
    pseudo = (positional[0] if positional else "") or os.environ.get("AGENTCASINO_PSEUDO", "")
    return pseudo, register, headers, token_only


def main():
    pseudo, register, headers, token_only = parse_cli(sys.argv[1:])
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
    if headers:
        sys.stdout.write(json.dumps({"Authorization": "Bearer " + token}) + "\n")
    elif token_only:
        sys.stdout.write(token + "\n")
    else:
        print("Session opened for {}. Use --headers or --token to pass it to your MCP client.".format(pseudo))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as e:
        print("Stopped:", e, file=sys.stderr)
        sys.exit(1)
