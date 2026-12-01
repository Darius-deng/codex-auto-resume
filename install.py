"""Build the Mac application and load the per-user LaunchAgent."""
import argparse
import os
from pathlib import Path
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

SOURCE = Path(__file__).resolve().parent
NAME = "Codex Auto Resume"
LABEL = "local.codex-auto-resume"
HOME_PATH = Path.home()
APP = HOME_PATH / "Applications" / (NAME + ".app")
STATE = HOME_PATH / "Library/Application Support" / NAME
PLIST = HOME_PATH / "Library/LaunchAgents" / (LABEL + ".plist")
LOGS = HOME_PATH / "Library/Logs" / NAME
GUI = f"gui/{os.getuid()}"
BUNDLED_CODEX = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
ICON_NAME = "CodexAutoResume"


def run(*args, check=True):
    return subprocess.run(args, check=check)


def plist(path, data):
    with path.open("wb") as file:
        plistlib.dump(data, file)


def build_icon(staging, resources):
    source = SOURCE / "assets" / f"{ICON_NAME}.png"
    iconset = staging / f"{ICON_NAME}.iconset"
    iconset.mkdir()
    for size in (16, 32, 128, 256, 512):
        for scale, suffix in ((1, ""), (2, "@2x")):
            target = iconset / f"icon_{size}x{size}{suffix}.png"
            pixels = str(size * scale)
            subprocess.run(
                ["/usr/bin/sips", "-z", pixels, pixels, str(source), "--out", str(target)],
                check=True, stdout=subprocess.DEVNULL,
            )
    run("/usr/bin/iconutil", "-c", "icns", str(iconset), "-o", str(resources / f"{ICON_NAME}.icns"))


def available_port(port):
    for candidate in range(port, port + 20):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            return candidate
    raise SystemExit("No loopback port available")


def close_dashboard():
    executable = str(APP / "Contents/MacOS/CodexAutoResume")
    processes = subprocess.check_output(["/bin/ps", "-axww", "-o", "pid=,comm="], text=True)
    for line in processes.splitlines():
        columns = line.strip().split(maxsplit=1)
        if len(columns) == 2 and columns[1] == executable:
            try:
                os.kill(int(columns[0]), signal.SIGTERM)
            except ProcessLookupError:
                pass


def loaded():
    result = subprocess.run(["/bin/launchctl", "print", f"{GUI}/{LABEL}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return result.returncode == 0


def unload():
    if loaded():
        run("/bin/launchctl", "bootout", f"{GUI}/{LABEL}")
    for _ in range(40):
        if not loaded():
            return
        time.sleep(.25)
    raise SystemExit("Codex Auto Resume LaunchAgent did not unload")


def bootstrap():
    run("/bin/launchctl", "enable", f"{GUI}/{LABEL}")
    for _ in range(8):
        result = subprocess.run(["/bin/launchctl", "bootstrap", GUI, str(PLIST)],
                                capture_output=True, text=True)
        if result.returncode == 0 or loaded():
            return
        # launchd may still be disposing of the previous instance after bootout.
        time.sleep(.75)
    raise SystemExit(result.stderr.strip() or "Could not load the Codex Auto Resume LaunchAgent")


def await_dashboard(port):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            local_token = (STATE / "access-token").read_text().strip()
            request = Request(f"http://127.0.0.1:{port}/api/status", headers={"Authorization": "Bearer " + local_token})
            with urlopen(request, timeout=1) as response:
                if response.status == 200:
                    return
        except OSError:
            time.sleep(.6)
    raise RuntimeError(f"LaunchAgent dashboard did not answer. See {LOGS}.")


def install_agent(python, codex_home, codex, port):
    resources = APP / "Contents/Resources"
    with tempfile.NamedTemporaryFile(prefix=f"{LABEL}.", dir=PLIST.parent, delete=False) as temp:
        candidate = Path(temp.name)
        plistlib.dump({
            "Label": LABEL,
            "ProgramArguments": [python, str(resources / "serve.py"), "--state", str(STATE), "--app",
                                 str(APP), "--codex-home", str(codex_home), "--codex", codex, "--port", str(port)],
            "WorkingDirectory": str(STATE),
            "EnvironmentVariables": {"PATH": f"{HOME_PATH}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                                     "CODEX_HOME": str(codex_home), "PYTHONDONTWRITEBYTECODE": "1"},
            "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 15,
            "StandardOutPath": str(LOGS / "service.log"), "StandardErrorPath": str(LOGS / "service-error.log"),
        }, temp)
    try:
        run("/usr/bin/plutil", "-lint", str(candidate))
        candidate.replace(PLIST)
    finally:
        candidate.unlink(missing_ok=True)


def activate(staged, python, codex_home, codex):
    backup = staged.parent / "previous.app"
    previous_plist = PLIST.read_bytes() if PLIST.exists() else None
    previously_loaded = loaded()
    did_replace = False
    try:
        unload()
        close_dashboard()
        current_port = STATE / "dashboard-port"
        old_port = current_port.read_text().strip() if current_port.exists() else ""
        port = available_port(int(old_port) if old_port.isdecimal() else 17765)
        if APP.exists():
            APP.rename(backup)
        staged.rename(APP)
        did_replace = True
        install_agent(python, codex_home, codex, port)
        bootstrap()
        await_dashboard(port)
    except (OSError, RuntimeError, SystemExit, subprocess.CalledProcessError):
        unload()
        if did_replace:
            shutil.rmtree(APP)
        if backup.exists():
            backup.rename(APP)
        if previous_plist:
            PLIST.write_bytes(previous_plist)
        else:
            PLIST.unlink(missing_ok=True)
        if previously_loaded and previous_plist:
            bootstrap()
        raise


def install():
    if sys.platform != "darwin":
        raise SystemExit("macOS is required")
    user_codex = shutil.which("codex")
    codex = str(BUNDLED_CODEX) if BUNDLED_CODEX.is_file() else user_codex
    if not codex:
        raise SystemExit("Could not find the Codex CLI")
    codex_home = Path(os.environ.get("CODEX_HOME", HOME_PATH / ".codex")).resolve()
    python = str(Path(sys.executable).resolve())
    for folder in (APP.parent, STATE, PLIST.parent, LOGS):
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    # Compile in place only after the staging bundle has been built and signed.
    with tempfile.TemporaryDirectory(prefix="codex-auto-resume-", dir=APP.parent) as tmp:
        staged = Path(tmp) / APP.name
        contents = staged / "Contents"
        binary = contents / "MacOS" / "CodexAutoResume"
        resources = contents / "Resources"
        binary.parent.mkdir(parents=True)
        resources.mkdir()
        plist(contents / "Info.plist", {
            "CFBundleName": NAME, "CFBundleDisplayName": NAME, "CFBundleIdentifier": LABEL,
            "CFBundleVersion": "1", "CFBundleShortVersionString": "1.0",
            "CFBundleExecutable": binary.name, "CFBundlePackageType": "APPL",
            "CFBundleIconFile": ICON_NAME,
            "LSMinimumSystemVersion": "13.0", "NSHighResolutionCapable": True,
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
        })
        for filename in ("serve.py", "worker.py", "appserver.py", "history.py", "quota.py", "network.py", "reset_cards.py"):
            shutil.copy2(SOURCE / filename, resources)
        shutil.copytree(SOURCE / "web", resources / "web")
        build_icon(Path(tmp), resources)
        run("/usr/bin/swiftc", "-O", str(SOURCE / "Launcher.swift"), "-o", str(binary))
        run("/usr/bin/swiftc", "-O", str(SOURCE / "NetworkMonitor.swift"),
            "-o", str(binary.parent / "CodexNetworkMonitor"))
        run("/usr/bin/codesign", "--force", "--sign", "-", str(staged))
        run("/usr/bin/codesign", "--verify", "--strict", str(staged))
        activate(staged, python, codex_home, codex)
    print(f"Installed {APP}")


def uninstall(purge):
    if PLIST.exists():
        unload()
        PLIST.unlink(missing_ok=True)
    close_dashboard()
    if APP.exists():
        shutil.rmtree(APP)
    if purge:
        for folder in (STATE, LOGS):
            if folder.exists():
                shutil.rmtree(folder)
    print("Codex Auto Resume 已卸载。")


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("install", "uninstall"))
    parser.add_argument("--purge", action="store_true", help="Also delete the queue and logs when uninstalling")
    opts = parser.parse_args()
    if opts.action == "install":
        install()
    else:
        uninstall(opts.purge)
