"""Deterministic Responses/MCP tool round trip on the smoke project's internal network."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import time
from uuid import uuid4

MODEL = "gpt-6.1-sol"


class Server(BaseHTTPRequestHandler):
    def respond(self, obj, content_type="application/json"):
        body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            return self.respond({"ok": True})
        if self.path != "/v1/models":
            return self.send_error(404)
        if self.headers.get("version") != "catalog":
            return self.respond(
                {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "offline"}]}
            )
        self.respond(
            {
                "models": [
                    dict(
                        slug=MODEL,
                        display_name=MODEL,
                        description="offline",
                        default_reasoning_level="high",
                        supported_reasoning_levels=[dict(effort="high", description="test")],
                        shell_type="shell_command",
                        visibility="list",
                        supported_in_api=True,
                        priority=0,
                        base_instructions="offline test",
                        supports_reasoning_summaries=False,
                        support_verbosity=False,
                        supports_parallel_tool_calls=False,
                        experimental_supported_tools=[],
                        input_modalities=["text"],
                        context_window=128000,
                        truncation_policy=dict(mode="bytes", limit=10000),
                        prefer_websockets=False,
                    )
                ]
            }
        )

    def do_POST(self):
        if self.path != "/v1/responses":
            return self.send_error(404)
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if req.get("model") != MODEL:
            return self.send_error(400, "unexpected model")
        inputs = json.dumps(req.get("input", []))
        if "PIN_CHECK_FIRST" not in inputs and "PIN_CHECK_RESUME" not in inputs:
            return self.send_error(400, "unexpected prompt")
        uid = uuid4().hex
        if "PIN_CHECK_RESUME" not in inputs and "fixture-tool-ok" not in inputs:
            opts = [
                (t["name"], None) for t in req.get("tools", []) if t.get("name", "").endswith("board_write")
            ]
            opts += [
                (t["name"], ns["name"])
                for ns in req.get("tools", [])
                for t in ns.get("tools", [])
                if t.get("name", "").endswith("board_write")
            ]
            if not opts:
                return self.send_error(400, "fixture MCP tool not found")
            name, namespace = opts[0]
            item = dict(
                type="function_call",
                id="fc_" + uid,
                call_id="call_" + uid,
                name=name,
                arguments="{}",
                status="completed",
            )
            if namespace:
                item["namespace"] = namespace
            deltas = [
                (
                    "response.function_call_arguments.delta",
                    dict(item_id=item["id"], output_index=0, delta="{}"),
                ),
                (
                    "response.function_call_arguments.done",
                    dict(item_id=item["id"], output_index=0, arguments="{}"),
                ),
            ]
            start = dict(item, status="in_progress", arguments="")
        else:
            text = "LOCAL_MIXED_OK"
            part = dict(type="output_text", text=text, annotations=[])
            item = dict(
                type="message", id="msg_" + uid, role="assistant", status="completed", content=[part]
            )
            fields = dict(item_id=item["id"], output_index=0, content_index=0)
            deltas = [
                ("response.content_part.added", dict(fields, part=dict(part, text=""))),
                ("response.output_text.delta", dict(fields, delta=text)),
                ("response.output_text.done", dict(fields, text=text)),
                ("response.content_part.done", dict(fields, part=part)),
            ]
            start = dict(item, status="in_progress", content=[])
        resp = dict(
            id="resp_" + uid,
            object="response",
            created_at=int(time()),
            model=MODEL,
            status="completed",
            output=[item],
            error=None,
            incomplete_details=None,
            usage=dict(
                input_tokens=8,
                output_tokens=2,
                total_tokens=10,
                input_tokens_details={"cached_tokens": 0},
                output_tokens_details={"reasoning_tokens": 0},
            ),
        )
        if not req.get("stream"):
            return self.respond(resp)
        pending = dict(resp, status="in_progress", output=[], usage=None)
        events = [
            ("response.created", dict(response=pending)),
            ("response.in_progress", dict(response=pending)),
            ("response.output_item.added", dict(output_index=0, item=start)),
            *deltas,
            ("response.output_item.done", dict(output_index=0, item=item)),
            ("response.completed", dict(response=resp)),
        ]
        self.respond(
            (
                "".join(
                    f"event: {event}\ndata: {json.dumps(dict(data, type=event, sequence_number=i))}\n\n"
                    for i, (event, data) in enumerate(events)
                )
                + "data: [DONE]\n\n"
            ).encode(),
            "text/event-stream",
        )


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 4180), Server).serve_forever()
