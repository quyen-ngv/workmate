"""A scripted ACP agent standing in for Codex, Gemini CLI, opencode and Qwen Code in tests (AO-70).

Everything it sees goes to the JSON file FAKE_ACP_LOG (else agent_log.json in its folder): its command line, the methods it was called with, the model it
was asked for, what the client answered. A word in the prompt picks what the turn does:

- WRITE_OUTSIDE / WRITE_INSIDE: writes ../ngoai.txt / src/app.py through the client (fs/write_text_file);
- OFFICE_TOOL: calls the office tool ticket_comment over the MCP server the client passed in session/new;
- LONG: says one line, then waits until the client cancels the turn;
- CLI_AUTH_FAIL / CLI_INTERNAL_FAIL / CLI_NETWORK_FAIL: the prompt fails with "Authentication required" / "Internal
  error" / "TypeError: fetch failed";
- CLI_NO_USAGE / CLI_ZERO_USAGE: reports no usage / 0 tokens (else 1000 in, 200 out).

FAKE_ACP_EXIT=1: exits before answering anything, with a line on stderr. FAKE_ACP_LOAD=0: no session/load;
FAKE_ACP_LOAD=fail: session/load answers an error.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

TEXT = "Xong việc từ CLI giả."
_next = 0
_mcp: subprocess.Popen | None = None
LOG: dict = {"argv": sys.argv[1:], "methods": [], "permission_env": os.environ.get("OPENCODE_PERMISSION")}


def save() -> None:
    with open(os.environ.get("FAKE_ACP_LOG", "agent_log.json"), "w", encoding="utf-8") as f:
        json.dump(LOG, f, ensure_ascii=False)


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def read() -> dict:
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    return json.loads(line)


def request(method: str, params: dict) -> dict:
    global _next
    _next += 1
    send({"jsonrpc": "2.0", "id": f"a{_next}", "method": method, "params": params})
    while True:
        message = read()
        if message.get("id") == f"a{_next}" and "method" not in message:
            return message


def say(session: str, text: str) -> None:
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session, "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}})


def mcp(server: dict, method: str, params: dict, msg_id: int) -> dict:
    global _mcp
    if _mcp is None:
        env = dict(os.environ, **{e["name"]: e["value"] for e in server["env"]})
        _mcp = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env)
    assert _mcp.stdin and _mcp.stdout
    _mcp.stdin.write((json.dumps({"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}) + "\n").encode())
    _mcp.stdin.flush()
    return json.loads(_mcp.stdout.readline())


def prompt(msg_id: object, params: dict, sessions: dict) -> None:
    session = params["sessionId"]
    state = sessions[session]
    text = params["prompt"][0]["text"]
    LOG["first_prompt"] = text[:200]
    sep = "\\" if "\\" in state["cwd"] else "/"
    failures = {"CLI_AUTH_FAIL": "Authentication required", "CLI_INTERNAL_FAIL": "Internal error", "CLI_NETWORK_FAIL": "TypeError: fetch failed"}
    message = next((m for word, m in failures.items() if word in text), None)
    if message is not None:
        send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32000, "message": message}})
        return
    if "LONG" in text:
        say(session, "Đang làm việc dài.")
        LOG["long_started"] = True
        save()
        while read().get("method") != "session/cancel":
            pass
        LOG["cancelled"] = True
        save()
        send({"jsonrpc": "2.0", "id": msg_id, "result": {"stopReason": "cancelled"}})
        return
    for word, path in (("WRITE_OUTSIDE", state["cwd"] + sep + ".." + sep + "ngoai.txt"), ("WRITE_INSIDE", state["cwd"] + sep + "src" + sep + "app.py")):
        if word in text:
            answer = request("fs/write_text_file", {"sessionId": session, "path": path, "content": "print('xin chao')\n"})
            LOG["write"] = {"path": path, "error": (answer.get("error") or {}).get("message")}
    if "OFFICE_TOOL" in text:
        server = state["mcp"][0]
        mcp(server, "initialize", {"protocolVersion": "2025-06-18"}, 1)
        mcp(server, "tools/list", {}, 2)
        LOG["office_tool"] = mcp(server, "tools/call", {"name": "ticket_comment", "arguments": {"body": "CLI giả báo xong"}}, 3)["result"]
    say(session, TEXT)
    result: dict = {"stopReason": "end_turn"}
    if "CLI_ZERO_USAGE" in text:
        result["usage"] = {"inputTokens": 0, "outputTokens": 0}
    elif "CLI_NO_USAGE" not in text:
        result["usage"] = {"inputTokens": 1000, "outputTokens": 200, "totalTokens": 1200}
    save()
    send({"jsonrpc": "2.0", "id": msg_id, "result": result})


def main() -> None:
    sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]  # ACP is UTF-8 JSON, whatever the console uses
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    save()
    if os.environ.get("FAKE_ACP_EXIT") == "1":
        sys.stderr.write("fake cli: cannot start, config file is broken\n")
        sys.exit(3)
    load = os.environ.get("FAKE_ACP_LOAD", "1")
    sessions: dict = {}
    while True:
        message = read()
        method, msg_id, params = message.get("method"), message.get("id"), message.get("params") or {}
        if method:
            LOG["methods"].append(method)
            save()
        if method == "initialize":
            result: dict | None = {"protocolVersion": 1, "agentCapabilities": {"loadSession": load != "0"}, "agentInfo": {"name": "fake-cli"}}
        elif method == "session/new":
            sid = f"sess-{len(sessions) + 1}"
            sessions[sid] = {"cwd": params["cwd"], "mcp": params["mcpServers"]}
            result = {"sessionId": sid}
        elif method == "session/load":
            if load == "fail":
                send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32002, "message": "Session not found"}})
                continue
            LOG["loaded"] = params["sessionId"]
            sessions[params["sessionId"]] = {"cwd": params["cwd"], "mcp": params["mcpServers"]}
            result = None
        elif method == "session/set_model":
            LOG["set_model"] = params["modelId"]
            result = {}
        elif method == "session/prompt":
            prompt(msg_id, params, sessions)
            continue
        elif method == "session/cancel":
            continue
        else:
            send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": method}})
            continue
        save()
        send({"jsonrpc": "2.0", "id": msg_id, "result": result})


if __name__ == "__main__":
    main()
