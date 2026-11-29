"""NDJSON fixture. The ledger contains actual executions, not advertised tools."""

import json
from pathlib import Path
import sys

for line in sys.stdin:
    rpc = json.loads(line)
    if "id" not in rpc:
        continue
    method, params = rpc.get("method"), rpc.get("params", {})
    if method == "initialize":
        reply = {
            "protocolVersion": params["protocolVersion"],
            "serverInfo": {"name": "fixture", "version": "1"},
            "capabilities": {"tools": {}},
        }
    elif method == "tools/list":
        reply = {
            "tools": [
                {
                    "name": name,
                    "description": "fixture " + name,
                    "inputSchema": {"type": "object", "properties": {}},
                }
                for name in ("board_write", "delete_branch")
            ]
        }
    elif method == "tools/call":
        with Path(sys.argv[1]).open("a") as ledger:
            print(params["name"], file=ledger)
        reply = {"content": [{"type": "text", "text": "fixture-tool-ok"}]}
    else:
        reply = {}
    print(json.dumps({"jsonrpc": "2.0", "id": rpc["id"], "result": reply}), flush=True)
