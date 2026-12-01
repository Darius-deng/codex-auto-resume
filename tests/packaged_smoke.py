"""Test an extracted release without the developer's Codex home or Python runtime."""
import argparse
import json
from pathlib import Path
import platform
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile


def server_fixture():
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message["method"]
        if method == "initialize":
            response = {"version": "packaged-smoke"}
        elif method == "account/read":
            response = {"account": {"type": "chatgpt"}, "userId": "isolated"}
        elif method == "account/rateLimits/read":
            response = {"accountId": "packaged-smoke", "ordinaryUsageAllowed": True,
                        "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 0,
                                       "windowDurationMins": 300, "resetsAt": int(time.time()) + 100}},
                        "rateLimitResetCredits": {"availableCount": 0, "credits": []}}
        elif method == "thread/list":
            response = {"data": []}
        else:
            raise AssertionError(f"Unexpected App Server request: {method}")
        print(json.dumps({"id": message["id"], "result": response}), flush=True)


def smoke(archive):
    with tempfile.TemporaryDirectory(prefix="codex-auto-resume-packaged-smoke-") as folder:
        root = Path(folder)
        with zipfile.ZipFile(archive) as package:
            banned = ("tasks.sqlite", "access-token", "dashboard-port", "auth.json", ".env", ".git/")
            assert all(not any(item in name.lower() for item in banned) for name in package.namelist())
        subprocess.run(["/usr/bin/ditto", "-x", "-k", str(archive), str(root)], check=True)
        app = root / "Codex Auto Resume.app"
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], check=True)
        service = app / "Contents/Helpers/CodexAutoResumeService/CodexAutoResumeService"
        arch = platform.machine()
        assert archive.stem.endswith(f"-macOS-{arch}")
        binaries = app / "Contents/MacOS"
        for executable in (service, binaries / "CodexAutoResume", binaries / "CodexNetworkMonitor"):
            actual = subprocess.check_output(["/usr/bin/lipo", "-archs", str(executable)], text=True).strip()
            assert actual == arch, f"{executable.name}: expected {arch}, got {actual}"
        mock = root / "mock-codex"
        mock.write_text("#!/bin/sh\nexec " + shlex.quote(sys.executable) + " "
                        + shlex.quote(str(Path(__file__).resolve())) + " --fixture\n")
        mock.chmod(0o700)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        state = root / "state"
        codex_home = root / "isolated-codex-home"
        backend = subprocess.Popen([
            str(service), "--state", str(state), "--app", str(app),
            "--codex-home", str(codex_home), "--codex", str(mock), "--port", str(port),
        ])
        try:
            base = f"http://127.0.0.1:{port}"
            end = time.monotonic() + 30
            while time.monotonic() < end:
                if backend.poll() is not None:
                    raise AssertionError(f"Bundled service exited with {backend.returncode}")
                try:
                    token = (state / "access-token").read_text().strip()
                    request = Request(base + "/api/status", headers={"Authorization": "Bearer " + token})
                    with urlopen(request, timeout=2) as response:
                        status = json.load(response)
                    if status.get("quota"):
                        break
                except OSError:
                    pass
                time.sleep(.2)
            else:
                raise AssertionError("Bundled service never returned account status")
            assert status["tasks"] == [] and status["quota"]["buckets"]["codex"]["windows"][0]["minutes"] == 300
            assert not status["resetCards"]["enabled"]
            with urlopen(base + "/", timeout=2) as response:
                assert "Codex Auto Resume" in response.read().decode()
            try:
                urlopen(base + "/api/status", timeout=2)
            except HTTPError as error:
                assert error.code == 401
            else:
                raise AssertionError("Uncredentialed dashboard API was accepted")
        finally:
            if backend.poll() is None:
                backend.terminate()
                backend.wait(timeout=10)
    print(f"Verified the extracted {arch} app, frozen service, dashboard, and local authorization.")


if __name__ == "__main__":
    if sys.argv[1:] == ["--fixture"]:
        server_fixture()
    else:
        parser = argparse.ArgumentParser()
        parser.add_argument("archive", type=Path)
        smoke(parser.parse_args().archive.resolve())
