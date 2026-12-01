"""Codex App Server JSON-RPC client. Traffic and credentials stay out of logs."""
import asyncio
import json
import os


class RPCError(Exception):
    def __init__(self, method, error):
        self.method = method
        self.code = error.get("code")
        self.message = error.get("message", "")
        data = error.get("data")
        self.data = data if isinstance(data, dict) else {}
        super().__init__(f"{method} ({self.code})")


class Disconnected(Exception):
    pass


class AppServer:
    def __init__(self, executable, event, request):
        self.executable = executable
        self.event = event
        self.request = request
        self.process = None
        self.reader = None
        self.sequence = 0
        self.pending = {}
        self.lock = asyncio.Lock()
        self.version = None
        self.generation = 0

    async def connect(self):
        async with self.lock:
            if self.reader and not self.reader.done() and self.version:
                return
            await self.close()
            env = {key: value for key, value in os.environ.items()
                   if key not in {"OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL",
                                  "CODEX_BASE_URL", "OPENAI_ORGANIZATION", "OPENAI_PROJECT"}}
            args = ["-c", 'forced_login_method="chatgpt"', "app-server", "-c", "thread_unload_delay_secs=1"]
            self.process = await asyncio.create_subprocess_exec(
                self.executable, *args, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                limit=64 * 1024 * 1024,
            )
            self.reader = asyncio.create_task(self.read(self.process))
            try:
                result = await self.call("initialize", {
                    "clientInfo": {"name": "codex_auto_resume", "title": "Codex Auto Resume",
                                   "version": "1.0.0"},
                    "capabilities": {"experimentalApi": True},
                }, timeout=20)
                self.version = result.get("version") or result.get("userAgent") or "App Server"
                self.generation += 1
                await self.send({"method": "initialized"})
            except BaseException:
                await self.close()
                raise

    async def close(self):
        reader, process = self.reader, self.process
        self.reader = self.process = self.version = None
        if reader:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        if process and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 5)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()

    async def send(self, message):
        process = self.process
        if not process or process.returncode is not None:
            raise Disconnected("App Server 已断开")
        try:
            process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionError) as error:
            raise Disconnected("App Server 已断开") from error

    async def call(self, method, params=None, timeout=45):
        self.sequence += 1
        message_id = self.sequence
        future = asyncio.get_running_loop().create_future()
        self.pending[message_id] = (method, future)
        message = {"method": method, "id": message_id}
        if params is not None:
            message["params"] = params
        try:
            await self.send(message)
            return await asyncio.wait_for(future, timeout)
        finally:
            self.pending.pop(message_id, None)

    async def read(self, process):
        try:
            while line := await process.stdout.readline():
                message = json.loads(line)
                if "method" in message:
                    if "id" in message:
                        self.request(message)
                    else:
                        self.event(message["method"], message.get("params") or {})
                    continue
                pending = self.pending.get(message.get("id"))
                if pending and not pending[1].done():
                    method, future = pending
                    if "error" in message:
                        future.set_exception(RPCError(method, message["error"]))
                    else:
                        future.set_result(message.get("result") or {})
        except (ValueError, OSError):
            pass
        finally:
            for _, future in self.pending.values():
                if not future.done():
                    future.set_exception(Disconnected("App Server 已断开"))

    async def reject(self, message_id):
        await self.send({"id": message_id, "error": {
            "code": -32601, "message": "Interactive requests require the original client",
        }})

    async def thread(self, thread_id):
        result = await self.call("thread/read", {"threadId": thread_id, "includeTurns": False})
        thread = result["thread"]
        if thread["id"] != thread_id:
            raise ValueError("App Server 返回了不同的会话 ID")
        return thread

    async def turns(self, thread, limit=2, view="summary"):
        thread_id = thread["id"]
        try:
            result = await self.call("thread/turns/list", {
                "threadId": thread_id, "limit": limit, "sortDirection": "desc", "itemsView": view,
            })
            return result["data"]
        except RPCError as error:
            if error.code != -32601 and thread.get("historyMode") != "legacy":
                raise
        result = await self.call("thread/read", {"threadId": thread_id, "includeTurns": True})
        return result["thread"].get("turns", [])[-limit:][::-1]
