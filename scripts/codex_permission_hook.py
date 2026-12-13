"""Codex managed PreToolUse hook for AgentGate shell commands and patches."""
import json
import os
import socket
import sys


def main() -> None:
    output = {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": "AgentGate did not approve this operation.",
    }
    response = {"hookSpecificOutput": output}
    try:
        event = json.loads(sys.stdin.buffer.read(1024 * 1024))
        payload = {"token": os.environ["AGENTGATE_CODEX_APPROVAL_TOKEN"], "event": event}
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(os.environ["AGENTGATE_CODEX_APPROVAL_SOCKET"])
            client.sendall(json.dumps(payload).encode() + b"\n")
            with client.makefile("rb") as reply:
                allowed = reply.readline(16) == b"allow\n"
        if allowed:
            response = {"continue": True}
    except (KeyError, OSError, ValueError, TypeError):
        pass
    print(json.dumps(response))


if __name__ == "__main__":
    main()
