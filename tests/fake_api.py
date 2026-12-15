"""A fake Messages API on this machine, for running the real Claude Code without Claude: it plays a script,
one step for each request that offers tools. A step is the final text, or a tool call as (name, input)."""

import json
from typing import Any

from aiohttp import web


class FakeApi:
    def __init__(self, script: list[Any]):
        self.script = list(script)
        self.calls = 0
        self.results: dict[int, str] = {}  # what each tool call returned, by its place in the script
        self.url = ""

    async def messages(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        for message in body.get("messages", []):
            for block in message["content"] if isinstance(message["content"], list) else []:
                if block.get("type") == "tool_result":
                    self.results[int(block["tool_use_id"].removeprefix("toolu_"))] = str(block.get("content"))
        step = self.script.pop(0) if body.get("tools") and self.script else "done"
        if isinstance(step, str):
            block, delta, stop = {"type": "text", "text": ""}, {"type": "text_delta", "text": step}, "end_turn"
        else:
            block = {"type": "tool_use", "id": f"toolu_{self.calls}", "name": step[0], "input": {}}
            delta, stop = {"type": "input_json_delta", "partial_json": json.dumps(step[1])}, "tool_use"
            self.calls += 1
        message = {"id": "msg_1", "type": "message", "role": "assistant", "model": body.get("model"), "content": [],
                   "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
        if not body.get("stream"):
            return web.json_response({**message, "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"})
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for event in ({"type": "message_start", "message": message},
                      {"type": "content_block_start", "index": 0, "content_block": block},
                      {"type": "content_block_delta", "index": 0, "delta": delta}, {"type": "content_block_stop", "index": 0},
                      {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 1}},
                      {"type": "message_stop"}):
            await response.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        await response.write_eof()
        return response

    async def start(self) -> None:
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_post("/v1/messages", self.messages)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", 0).start()
        self.url = f"http://127.0.0.1:{self.runner.addresses[0][1]}"

    async def stop(self) -> None:
        await self.runner.cleanup()