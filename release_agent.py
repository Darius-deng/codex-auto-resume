"""First-run launchd setup for the downloadable, self-contained app."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import install


def find_codex(home):
    locations = (Path("/Applications"), home / "Applications")
    for location in locations:
        for name in ("ChatGPT.app", "Codex.app"):
            resources = location / name / "Contents/Resources"
            for relative in ("codex-cli/CodexCLI.app/Contents/MacOS/codex",
                             "codex-cli/bin/codex", "codex", "bin/codex"):
                candidate = resources / relative
                if os.access(candidate, os.X_OK) and candidate.is_file():
                    return candidate
    search = os.pathsep.join(str(p) for p in (
        home / ".local/bin", home / ".cargo/bin", "/opt/homebrew/bin", "/usr/local/bin",
        "/usr/bin", "/bin",
    ))
    codex = shutil.which("codex", path=search + os.pathsep + os.environ.get("PATH", ""))
    if not codex:
        raise ValueError("找不到 Codex。请先安装并登录 Codex 桌面应用，或安装 Codex CLI。")
    return Path(codex)


def service_path(app):
    return app / "Contents/Helpers/CodexAutoResumeService/CodexAutoResumeService"


def setup(app):
    app = app.resolve()
    if "/AppTranslocation/" in str(app):
        raise ValueError("请把应用移到「应用程序」文件夹后重新打开。")
    service = service_path(app)
    if Path(sys.executable).resolve() != service.resolve():
        raise ValueError("后台服务的应用路径不匹配。")
    home = install.HOME_PATH
    for folder in (install.STATE, install.PLIST.parent, install.LOGS):
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    port_file = install.STATE / "dashboard-port"
    if install.loaded():
        port = port_file.read_text().strip() if port_file.exists() else ""
        if port.isdecimal():
            install.await_dashboard(int(port))
            return
        raise ValueError("已有同名后台服务。请稍候重新打开应用。")
    codex = find_codex(home)
    codex_home = Path(os.environ.get("CODEX_HOME", home / ".codex")).resolve()
    port = install.available_port(17765)
    original = install.PLIST.read_bytes() if install.PLIST.exists() else None
    temporary = install.PLIST.with_suffix(".new")
    try:
        install.plist(temporary, {
            "Label": install.LABEL,
            "ProgramArguments": [str(service), "--state", str(install.STATE), "--app", str(app),
                                 "--codex-home", str(codex_home), "--codex", str(codex), "--port", str(port)],
            "WorkingDirectory": str(install.STATE),
            "EnvironmentVariables": {"PATH": f"{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                                     "CODEX_HOME": str(codex_home)},
            "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 15,
            "StandardOutPath": str(install.LOGS / "service.log"),
            "StandardErrorPath": str(install.LOGS / "service-error.log"),
        })
        temporary.replace(install.PLIST)
        install.bootstrap()
        install.await_dashboard(port)
    except (OSError, RuntimeError, SystemExit, subprocess.CalledProcessError) as error:
        install.unload()
        if original is not None:
            install.PLIST.write_bytes(original)
        else:
            install.PLIST.unlink(missing_ok=True)
        raise ValueError("后台服务启动失败。请查看本机 Library/Logs/Codex Auto Resume。") from error
    finally:
        temporary.unlink(missing_ok=True)


def stop():
    install.unload()
    install.PLIST.unlink(missing_ok=True)
