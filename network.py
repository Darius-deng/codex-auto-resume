"""macOS connectivity events and a credential-free TLS reachability check."""
import asyncio
from contextlib import suppress


async def reachable():
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection("chatgpt.com", 443, ssl=True, ssl_handshake_timeout=4),
            timeout=5,
        )
    except (OSError, TimeoutError):
        return False
    writer.close()
    with suppress(OSError, TimeoutError):
        await asyncio.wait_for(writer.wait_closed(), timeout=1)
    return True


async def watch(executable, on_event):
    if not executable.is_file():
        return
    while True:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                str(executable), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            while line := await process.stdout.readline():
                on_event(line.decode("ascii", errors="ignore").strip())
        except OSError:
            pass
        finally:
            if process and process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                await process.wait()
        on_event("unknown")
        await asyncio.sleep(10)
