"""Loopback-only management and launchd service entry point."""
import argparse
import asyncio
import concurrent.futures
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import threading
from urllib.parse import urlsplit

from appserver import AppServer, Disconnected, RPCError
import network
from worker import ActionError, UUID, Store, Worker

WEB = Path(__file__).resolve().parent / "web"
STATIC = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
          "/app.js": ("app.js", "text/javascript"), "/icon.png": ("icon.png", "image/png")}


class Dashboard(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, token, worker, loop):
        self.port = port
        self.token = token
        self.worker = worker
        self.loop = loop
        self.origin = f"http://127.0.0.1:{port}"
        super().__init__(("127.0.0.1", port), Handler)

    async def route(self, path, method, data):
        w = self.worker
        if method == "GET":
            if path == "/api/status":
                return w.status()
            if path == "/api/threads":
                return await w.candidate_threads()
            if path.startswith("/api/logs/"):
                task_id = path.removeprefix("/api/logs/")
                if UUID.fullmatch(task_id):
                    return w.store.logs(task_id)
        if method == "POST":
            task_id = data.get("id")
            if path in {"/api/enroll", "/api/priority", "/api/enable", "/api/stop", "/api/track_new",
                        "/api/ignore", "/api/recheck"}:
                if not isinstance(task_id, str) or not UUID.fullmatch(task_id):
                    raise ActionError("会话 ID 格式不正确。")
            value = data.get("value")
            if path in {"/api/enroll", "/api/priority"} and (type(value) is not int or not 1 <= value <= 5):
                raise ActionError("优先级须为 1 到 5。")
            if path == "/api/enroll":
                await w.enroll(task_id, value)
                return w.status()
            if path in {"/api/pause", "/api/enable", "/api/reset-cards"} and type(value) is not bool:
                raise ActionError("开关值不正确。")
            if path == "/api/reset-cards":
                await w.configure_resets(value)
                return w.status()
            if path == "/api/reset-cards/schedule-earliest":
                if type(value) is not int or not 1 <= value <= 60:
                    raise ActionError("提前时间须为 1 到 60 分钟。")
                await w.schedule_earliest_reset(value * 60)
                return w.status()
            if path in {"/api/pause", "/api/priority", "/api/enable", "/api/stop", "/api/track_new",
                        "/api/recheck", "/api/quota-reserve"}:
                await w.controls(path.removeprefix("/api/"), task_id, value)
                return w.status()
            if path == "/api/ignore":
                w.ignore_candidate(task_id)
                return w.status()
            if path == "/api/discover":
                await w.discover()
                return w.status()
            if path == "/api/refresh":
                await w.refresh()
                w.wake()
                return w.status()
            if path == "/api/notification":
                if not w.notify("Codex Auto Resume 测试通知"):
                    raise ActionError("无法启动 macOS 通知程序。")
                return {"ok": True}
        raise FileNotFoundError()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def respond(self, status, content, content_type="application/json"):
        if content_type == "application/json":
            content = json.dumps(content, ensure_ascii=False).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type if content_type.startswith("image/")
                             else f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def handle_request(self, method):
        if self.headers.get("Host") != f"127.0.0.1:{self.server.port}":
            self.respond(403, {"error": "拒绝此 Host。"})
            return
        parsed = urlsplit(self.path)
        if parsed.netloc or parsed.scheme:
            self.respond(400, {"error": "请求路径无效。"})
            return
        if method == "GET" and parsed.path in STATIC:
            name, content_type = STATIC[parsed.path]
            self.respond(200, (WEB / name).read_bytes(), content_type)
            return
        if not secrets.compare_digest(self.headers.get("Authorization", "").encode(),
                                      ("Bearer " + self.server.token).encode()):
            self.respond(401, {"error": "请通过 Mac 上的 Codex Auto Resume 应用打开面板。"})
            return
        origin = self.headers.get("Origin")
        if origin is not None and origin != self.server.origin:
            self.respond(403, {"error": "拒绝跨来源请求。"})
            return
        data = {}
        if method == "POST":
            try:
                length = int(self.headers.get("Content-Length", 0))
                if self.headers.get_content_type() != "application/json" or not 0 < length <= 4096:
                    raise ValueError()
                self.connection.settimeout(8)
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError()
            except (ValueError, TimeoutError):
                self.respond(400, {"error": "请求格式无效。"})
                return
        future = asyncio.run_coroutine_threadsafe(self.server.route(parsed.path, method, data), self.server.loop)
        try:
            self.respond(200, future.result(180))
        except FileNotFoundError:
            self.respond(404, {"error": "页面不存在。"})
        except ActionError as error:
            self.respond(409, {"error": str(error)})
        except (concurrent.futures.TimeoutError, Disconnected, RPCError, OSError):
            self.respond(503, {"error": "Codex App Server 暂时无法完成请求。"})


def get_token(state):
    target = state / "access-token"
    if not target.exists():
        with target.open("x") as file:
            file.write(secrets.token_urlsafe(32))
    return target.read_text().strip()


def notification(app):
    def send(message):
        try:
            result = subprocess.run(
                ["/usr/bin/open", "-g", "-j", "-n", "-a", str(app), "--args", "--notify", message],
                check=False, timeout=4, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False
    return send


async def main(args):
    os.umask(0o077)
    args.state.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = (args.state / "service.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("Codex Auto Resume 已经运行。")
    token = get_token(args.state)
    connection = Store(args.state / "tasks.sqlite3")
    app = AppServer(args.codex, lambda *e: worker.event(*e), lambda m: worker.handle_request(m))
    worker = Worker(connection, app, args.codex_home, notification(args.app), probe=network.reachable)
    loop = asyncio.get_running_loop()
    dashboard = Dashboard(args.port, token, worker, loop)
    thread = threading.Thread(target=dashboard.serve_forever, daemon=True)
    thread.start()
    (args.state / "dashboard-port").write_text(str(args.port))
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    print(f"Codex Auto Resume is listening on 127.0.0.1:{args.port}", flush=True)
    monitor = args.app / "Contents/MacOS/CodexNetworkMonitor"
    watching = asyncio.create_task(network.watch(monitor, worker.network_event))
    task = asyncio.create_task(worker.run())
    resets = asyncio.create_task(worker.resets.run())
    stopping = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait((task, resets, stopping), return_when=asyncio.FIRST_COMPLETED)
        for complete in done:
            complete.result()
    finally:
        task.cancel()
        resets.cancel()
        stopping.cancel()
        watching.cancel()
        await asyncio.gather(task, resets, stopping, watching, return_exceptions=True)
        await app.close()
        dashboard.shutdown()
        dashboard.server_close()
        connection.db.close()
        lock.close()


def parse():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--codex-home", required=True, type=Path)
    parser.add_argument("--app", required=True, type=Path)
    parser.add_argument("--codex", required=True)
    parser.add_argument("--port", type=int, default=17765)
    return parser.parse_args()


if __name__ == "__main__":
    asyncio.run(main(parse()))
