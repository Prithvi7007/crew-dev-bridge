"""Fixed read/trigger client for the independently installed Split release agent."""
import json
import socket

SOCKET = "/run/crew-split-release/release.sock"
OPS = ("capabilities", "plan", "start", "status")


def call(operation):
    if operation not in OPS:
        return {"ok": False, "error": "operation_not_allowed"}
    payload = (json.dumps({"operation": operation}, separators=(",", ":")) + "\n").encode()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(15)
            client.connect(SOCKET)
            client.sendall(payload)
            response = bytearray()
            while not response.endswith(b"\n"):
                part = client.recv(4096)
                if not part or len(response)+len(part)>8192:
                    return {"ok": False, "error": "invalid_release_response"}
                response.extend(part)
        data = json.loads(response)
        if not isinstance(data, dict) or type(data.get("ok")) is not bool:
            return {"ok": False, "error": "invalid_release_response"}
        return data
    except (OSError, ValueError, UnicodeError, TypeError):
        return {"ok": False, "error": "split_release_agent_unavailable"}
