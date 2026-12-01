"""Build a self-contained ZIP for the architecture of the running Python."""
import argparse
from importlib.metadata import distribution
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile

SOURCE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SOURCE))
from install import ICON_NAME, LABEL, NAME, build_icon, plist

EXEC = "CodexAutoResume"
SERVICE = "CodexAutoResumeService"


def build(version, output):
    architecture = platform.machine()
    if sys.platform != "darwin" or architecture not in {"arm64", "x86_64"}:
        raise SystemExit("A native arm64 or x86_64 macOS build environment is required.")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise SystemExit("Choose an x.y.z version.")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="codex-auto-resume-release-") as temp:
        stage = Path(temp)
        app = stage / f"{NAME}.app"
        contents = app / "Contents"
        binaries = contents / "MacOS"
        helpers = contents / "Helpers"
        resources = contents / "Resources"
        for folder in (binaries, helpers, resources):
            folder.mkdir(parents=True)
        plist(contents / "Info.plist", {
            "CFBundleName": NAME, "CFBundleDisplayName": NAME, "CFBundleIdentifier": LABEL,
            "CFBundleVersion": version, "CFBundleShortVersionString": version,
            "CFBundleExecutable": EXEC, "CFBundlePackageType": "APPL", "CFBundleIconFile": ICON_NAME,
            "LSMinimumSystemVersion": "13.0", "NSHighResolutionCapable": True,
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
        })
        target = f"{architecture}-apple-macos13.0"
        for source, name in (("Launcher.swift", EXEC), ("NetworkMonitor.swift", "CodexNetworkMonitor")):
            subprocess.run(["/usr/bin/swiftc", "-O", "-target", target, str(SOURCE / source),
                            "-o", str(binaries / name)], check=True)
        build_icon(stage, resources)
        bundled_service = helpers / SERVICE / SERVICE
        bundled_service.parent.mkdir()
        frozen_output = stage / "frozen"
        env = dict(os.environ, MACOSX_DEPLOYMENT_TARGET="13.0")
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--name", SERVICE, "--target-arch", architecture,
            "--onefile", "--noconfirm", "--clean", "--distpath", str(frozen_output),
            "--workpath", str(stage / "work"), "--specpath", str(stage / "spec"),
            "--add-data", f"{SOURCE / 'web'}:web", str(SOURCE / "packaged_entry.py"),
        ], cwd=SOURCE, env=env, check=True)
        (frozen_output / SERVICE).replace(bundled_service)
        for filename in ("LICENSE", "THIRD_PARTY.md"):
            shutil.copy2(SOURCE / filename, resources)
        shutil.copy2(Path(sysconfig.get_path("stdlib")) / "LICENSE.txt", resources / "LICENSE-CPython.txt")
        pyinstaller = distribution("pyinstaller")
        bootloader_license = next(p for p in pyinstaller.files if p.name == "COPYING.txt"
                                  and "licenses" in p.parts)
        shutil.copy2(pyinstaller.locate_file(bootloader_license), resources / "LICENSE-PyInstaller.txt")
        # GitHub-built binaries receive a local ad-hoc signature. Developer ID builds can
        # provide a signing identity without embedding certificates or credentials.
        identity = os.environ.get("CAR_SIGNING_IDENTITY", "-")
        command = ["/usr/bin/codesign", "--force", "--deep", "--sign", identity]
        if identity != "-":
            command += ["--options", "runtime", "--timestamp"]
        subprocess.run([*command, str(app)], check=True)
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], check=True)
        subprocess.run([str(bundled_service), "--help"], check=True)
        archive = output / f"CodexAutoResume-{version}-macOS-{architecture}.zip"
        subprocess.run(["/usr/bin/ditto", "-c", "-k", "--keepParent", str(app), str(archive)], check=True)
        print(archive)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", default="1.0.1")
    parser.add_argument("--output", type=Path, default=SOURCE / "dist")
    args = parser.parse_args()
    build(args.version, args.output)
