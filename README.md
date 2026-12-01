# Codex Auto Resume

Codex 订阅额度恢复后，按优先级继续本机已授权的桌面会话。macOS 应用提供中文面板，后台由当前 macOS 用户的 LaunchAgent 托管。

## 下载和安装

1. 到 [GitHub Releases](../../releases/latest) 下载相应 ZIP。Apple 芯片选 `arm64`，Intel 芯片选 `x86_64`。可在 Mac 的「 → 关于本机」确认芯片或处理器。
2. 解压后将 `Codex Auto Resume.app` 拖到 macOS「应用程序」并打开。
3. 选择「启用并打开」，启动当前用户的后台服务。先安装并登录支持 App Server 的 Codex 桌面应用或 Codex CLI。

应用内置 Python 运行时。下载包使用临时签名，Apple 公证状态请看发布说明。macOS 可能提示开发者无法验证。[Apple 的安全打开说明](https://support.apple.com/zh-cn/102445)

可以把发布页的 `SHA256SUMS.txt` 和下载的 ZIP 放在同一目录，再运行 `shasum -a 256 CodexAutoResume-*.zip`，比对所选文件的 SHA256。

更新下载版时，先等正在执行的回合结束，再从菜单栏选择「停用后台服务」。将新版本拖到「应用程序」替换旧版，重新打开并启用服务。此前的任务和设置会从本机数据目录读取。

## 使用

1. 打开 **Codex Auto Resume**。登录 macOS 后，已启用的后台服务会自动启动。
2. 面板的「待授权」会自动列出本机最近因额度或网络中断而未完成的 Codex 会话，后台每分钟检查一次；点「授权续跑」即可加入队列（默认优先级 3）。点「忽略」后该会话不会再次出现在「待授权」；需要时仍可通过「添加会话」手动加入。也可以点「添加会话」，从最近的本机会话中选择任务，或粘贴 Codex 会话 UUID，手动设置优先级并授权。授权范围是该会话的当前回合，以及工具为它启动的续跑回合。从 5 到 1 按优先级调度。
3. 在「订阅额度」查看五小时、每周及订阅返回的其他额度桶、重置时间和下次自动检查时间。任务限额恢复后，工具向同一会话提交续跑指令，并用原上下文继续。
4. 「暂停全部」暂停新启动，已开始的回合继续执行。用「关闭续跑」可以暂停单个任务的调度。「停止任务」会结束此次授权，并尝试中断本工具正在执行的回合。会话有新的桌面回合时，可以点「跟踪新回合」重新授权。
5. 点「查看日志」查看状态变化。首次使用通知时点「测试系统通知」。macOS 要求授权时可允许通知，也可以在「系统设置 → 通知」中查看 Codex Auto Resume 的通知选项。

在「订阅额度」可设置续跑额度保留线（默认 0，关闭）。只要账户或适用的模型额度窗口中有一个剩余额度达到或低于设定比例，任务就会显示「额度保留中」。额度恢复到保留线以上，或调低保留线后，任务会重新检查是否可以启动。保留线在启动新回合前检查，已启动的回合会继续执行。

点红色 × 会隐藏管理面板。点 macOS 菜单栏的圆形箭头图标，选「打开管理面板」即可回来。「退出界面」或 ⌘Q 会退出面板进程，独立的 LaunchAgent 继续调度。

宿舍断网时，因网络中断的已授权回合会进入「等待网络」。Mac 重新联网或从睡眠唤醒后，后台会立即确认 Codex 连通性、可用额度和原回合状态。若 Wi‑Fi 先恢复而互联网还不可用，后台会自动重试连接。Mac 关机后，调度从下次开机并登录时重新开始。

如果桌面客户端还持有会话写入权，任务会进入「等待会话释放」。可先切换到其他 Codex 会话，必要时退出 Codex 桌面客户端，再点「立即检查」。后台通常每分钟复核一次写入权。若原会话已有新回合，旧回合的授权会结束。

「订阅额度 → 重置卡」显示可用张数、已知到期时间和最近一次处理结果。开启「临期自动使用」后，后台每五分钟读取当前授权账号的卡片清单，重新联网或收到额度更新时可提前刷新。新卡有了到期明细便会自动加入调度。每张仍可用的卡进入最后一分钟便提交使用请求，剩余额度和任务队列状态不影响提交。Codex 首次判定暂无可重置额度时，如果卡仍可用，临到期会沿用同一请求编号再试。Mac 在最后一分钟保持清醒和联网时，调度可按时发起请求。实际能否使用由 Codex 按卡和当前额度判定。[Codex 重置说明](https://help.openai.com/en/articles/20001498-how-resets-work-in-codex)

## 兼容与运行行为

- 已验证本机 Codex 桌面客户端 `26.1120.50957`、自带 Codex CLI `0.171.0-alpha.13.2` 和 macOS `27.2.1`。额度和会话状态来自官方 App Server。模型附加额度只显示订阅实际返回的额度桶。服务端没有返回具体窗口时，面板会显示等待确认。[Codex App Server 文档](https://developers.openai.com/codex/app-server/)
- 自动发现只读取本机最近 40 个未归档会话的最后一轮状态和回合生命周期元数据。已登记、已完成或手动停止的回合不会出现在「待授权」。发现结果只在本机内存中，服务重启后会重新扫描。
- 使用现有 ChatGPT 订阅和常规服务档位。模型和推理强度从原回合或 App Server 读取。SQLite 持久化会话 ID、工作目录、模型配置、最后回合 ID、调度和日志。会话原文与上下文由 Codex 保管。
- 可续跑范围为本机持久化、未归档、使用 OpenAI 模型的主会话。远程执行环境、规划模式或非常规服务档位需要回 Codex 处理。后台使用原工作区内写权限或只读沙箱，网络工具受限。全访问会话续跑时收紧为工作区写入，未识别的权限配置收紧为只读。需要批准或输入时，回 Codex 查看。
- 队列一次调度一个续跑回合。App Server 的会话写入锁保护正在使用的会话。恢复前复核最后一轮，已结束、被替换、已取消的回合不会启动；若后台异常退出后无法确认某次启动的结果，状态会变为「需检查」。
- 面板仅监听本机回环地址。LaunchAgent 只在本 macOS 用户下运行。数据目录是 `~/Library/Application Support/Codex Auto Resume`，服务日志位于 `~/Library/Logs/Codex Auto Resume`。

## 停用和卸载

下载版从 macOS 菜单栏的圆形箭头图标选择「停用后台服务」。随后可以将应用移到废纸篓。任务记录和日志保存在当前用户的 Library 中。

从源码安装的版本可用以下命令卸载。默认保留任务和日志，清理这些数据时添加 `--purge`。

```sh
python3 install.py uninstall
```

## 从源码安装或构建

在项目目录运行。源码安装需要 Python 3.11 以上和 Swift 工具链。

```sh
python3 install.py install
```

打包使用 macOS 原生架构的 Python 3.12：

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install pyinstaller==6.22.3
python scripts/build_release.py
```

下载包输出到 `dist/`。GitHub 的 macOS 构建流程分别生成 Apple Silicon 和 Intel 下载包。

## 测试

```sh
python3 -m unittest discover -s tests -v
```

`python3 tests/live_smoke.py` 运行独立的混合测试。默认模拟额度耗尽和恢复，加 `--network` 则模拟断网和重新联网。两种模式都通过真实 App Server 校验同一会话的续跑，校验回合使用 ChatGPT 订阅额度。结束后测试会话自动归档。

`python3 tests/installed_smoke.py` 用临时应用、LaunchAgent 和模拟 App Server 验证安装、授权、额度恢复、更新回滚及卸载。测试使用独立的 SQLite 数据库。


## English quick start

Download the ZIP for your Mac from [Releases](../../releases/latest). Choose arm64
for Apple Silicon or x86_64 for Intel. Extract the app, move it to Applications,
and open it. Select **启用并打开** to start the per-user background service.
You’ll need an installed Codex client signed into your ChatGPT account. The
dashboard runs locally. Select **授权续跑** to authorize a specific interrupted
turn. Use **续跑额度保留线（%）** to hold new automated turns whenever any applicable
quota window has that percentage or less remaining. Set it to 0 to turn it off.
Automatic reset-card use has a separate switch. The app is ad-hoc signed.
If macOS blocks the first launch, follow [Apple's opening instructions](https://support.apple.com/en-us/102445).

[MIT license](LICENSE) · [Third-party notices](THIRD_PARTY.md)
