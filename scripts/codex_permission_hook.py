"""Codex managed PermissionRequest hook for AgentGate workspace edits."""
import json
import os
import socket
import sys


def main() -> None:
    path = os.environ.get("AGENTGATE_CODEX_APPROVAL_SOCKET")
    if not path:
        return

    allowed = False
    try:
        event = json.loads(sys.stdin.buffer.read(1024 * 1024))
        payload = {"token": os.environ["AGENTGATE_CODEX_APPROVAL_TOKEN"], "event": event}
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(path)
            client.sendall(json.dumps(payload).encode() + b"\n")
            with client.makefile("rb") as reply:
                allowed = reply.readline(16) == b"allow\n"
    except (KeyError, OSError, ValueError):
        pass
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {"behavior": "allow" if allowed else "deny"},
        },
    }))


if __name__ == "__main__":
    main()
