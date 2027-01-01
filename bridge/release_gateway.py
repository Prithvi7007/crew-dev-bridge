"""Client-side broker to the independently installed root-owned CREW release agent.

No shell, URLs, commits, file paths or migration names are accepted from MCP.
The host must separately authenticate SO_PEERCRED and revalidate everything.
"""
import json
import re
import socket

SOCKET = "/run/crew-release/release.sock"
OPS = frozenset(("capabilities", "plan", "start", "status"))


def call(operation: str, target: str | None = None, plan_digest: str | None = None) -> dict:
    if operation not in OPS:
        return {"ok": False, "error": "operation_not_allowed"}
    req = {"operation":operation}
    if target is not None:
        if type(target) is not str or not re.fullmatch(r"[a-z][a-z0-9-]{0,35}", target):
            return {"ok": False, "error":"invalid_release_target"}
        if operation == "start" and (type(plan_digest) is not str or not re.fullmatch(r"[a-f0-9]{64}",plan_digest)):
            return {"ok":False,"error":"exact_plan_digest_required"}
        if operation != "start" and plan_digest is not None:
            return {"ok":False,"error":"unexpected_plan_digest"}
        req["target"]=target
        if plan_digest is not None:
            req["plan_digest"]=plan_digest
    elif plan_digest is not None:
        return {"ok":False,"error":"target_required"}
    payload = (json.dumps(req) + "\n").encode()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(110 if target is not None and operation in ("plan", "capabilities", "start", "status") else 15)
            client.connect(SOCKET)
            client.sendall(payload)
            response = bytearray()
            while not response.endswith(b"\n"):
                chunk = client.recv(4096)
                if not chunk or len(response) + len(chunk) > 8192:
                    return {"ok": False, "error": "invalid_release_response"}
                response.extend(chunk)
        result = json.loads(response)
        if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
            return {"ok": False, "error": "invalid_release_response"}
        return result
    except (OSError, ValueError, UnicodeError):
        return {"ok": False, "error": "release_agent_unavailable"}
