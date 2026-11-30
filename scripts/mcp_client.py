"""SSH-launched stdio bridge to the supervised loopback service; never prints tokens."""
import argparse
import json
from pathlib import Path
import sys
import urllib.request


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", choices=["owner", "work", "personal"], default="owner")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    token = (Path.home() / ".config/ai-memory/clients" / (args.profile + ".token")).read_text().strip()
    for line in sys.stdin:
        if not line.strip():
            continue
        request = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("Expected a JSON-RPC object")
            req = urllib.request.Request(
                f"http://127.0.0.1:{args.port}/mcp", data=json.dumps(request).encode(),
                headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=90) as response:
                raw = response.read()
            if raw and "id" in request:
                print(raw.decode(), flush=True)
        except Exception:
            # Do not include request content, bearer headers or provider errors in logs.
            if isinstance(request, dict) and "id" not in request:
                continue
            print(json.dumps({"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None,
                              "error": {"code": -32603, "message": "Memory bridge unavailable or invalid request"}}), flush=True)


if __name__ == "__main__":
    main()
