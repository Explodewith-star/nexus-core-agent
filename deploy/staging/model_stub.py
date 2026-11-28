"""Loopback model fixture used only for the staging text-reply rehearsal."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Reply(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        if self.path != "/chat/completions":
            self.send_error(404)
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        response = json.dumps(
            {
                "model": "staging",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"should_send": True, "reply": "收到测试消息。"})
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 8, "completion_tokens": 6},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 18101), Reply).serve_forever()
