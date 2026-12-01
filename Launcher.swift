import AppKit
import UserNotifications
import WebKit

final class Launcher: NSObject, NSApplicationDelegate, NSWindowDelegate, UNUserNotificationCenterDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    private var window: NSWindow?
    private var webView: WKWebView?
    private var statusItem: NSStatusItem?
    private var starting = false
    private var backgroundReady = false
    private let agent = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/LaunchAgents/local.codex-auto-resume.plist")
    private let state = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/Codex Auto Resume", isDirectory: true)

    private var packagedService: URL? {
        let path = Bundle.main.bundleURL
            .appendingPathComponent("Contents/Helpers/CodexAutoResumeService/CodexAutoResumeService")
        return FileManager.default.isExecutableFile(atPath: path.path) ? path : nil
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let center = UNUserNotificationCenter.current()
        center.delegate = self
        let args = CommandLine.arguments
        if let notify = args.firstIndex(of: "--notify"), args.indices.contains(notify + 1) {
            sendNotification(String(args[notify + 1].prefix(180)), ask: false) { _ in
                NSApp.terminate(nil)
            }
            return
        }
        installStatusItem()
        showDashboard()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showDashboard()
        return true
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func windowWillClose(_ notification: Notification) {
        guard let closing = notification.object as? NSWindow, closing === window else { return }
        webView?.configuration.userContentController.removeScriptMessageHandler(forName: "testNotification")
        webView = nil
        window = nil
        DispatchQueue.main.async {
            if self.window == nil {
                NSApp.setActivationPolicy(.accessory)
            }
        }
    }

    private func installStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.button?.image = NSImage(systemSymbolName: "arrow.clockwise.circle", accessibilityDescription: "Codex Auto Resume")
        item.button?.toolTip = "Codex Auto Resume"
        item.button?.setAccessibilityLabel("Codex Auto Resume")

        let menu = NSMenu()
        let open = NSMenuItem(title: "打开管理面板", action: #selector(showDashboard), keyEquivalent: "")
        open.target = self
        menu.addItem(open)
        if packagedService != nil {
            let stop = NSMenuItem(title: "停用后台服务", action: #selector(stopBackground), keyEquivalent: "")
            stop.target = self
            menu.addItem(stop)
        }
        menu.addItem(.separator())
        let quit = NSMenuItem(title: "退出界面", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        quit.target = NSApp
        menu.addItem(quit)
        item.menu = menu
        statusItem = item
    }

    @objc private func showDashboard() {
        NSApp.setActivationPolicy(.regular)
        if let service = packagedService, !backgroundReady {
            guard !starting else { return }
            startBackground(service)
            return
        }
        if window == nil, !loadWindow() {
            let alert = NSAlert()
            alert.messageText = "Codex Auto Resume 后台服务尚未就绪"
            alert.informativeText = "请稍候重新打开应用。"
            alert.runModal()
            NSApp.terminate(nil)
            return
        }
        window?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func startBackground(_ service: URL) {
        NSApp.activate(ignoringOtherApps: true)
        if !FileManager.default.fileExists(atPath: agent.path) {
            let prompt = NSAlert()
            prompt.messageText = "启用 Codex Auto Resume 后台服务"
            prompt.informativeText = "后台服务在登录时启动。它使用本机 Codex 登录，按你授权的设置恢复回合。可以在菜单栏停用。"
            prompt.addButton(withTitle: "启用并打开")
            prompt.addButton(withTitle: "暂不启用")
            guard prompt.runModal() == .alertFirstButtonReturn else {
                NSApp.terminate(nil)
                return
            }
        }
        starting = true
        let progress = NSPanel(contentRect: CGRect(x: 0, y: 0, width: 350, height: 112),
                               styleMask: [.titled], backing: .buffered, defer: false)
        progress.title = "Codex Auto Resume"
        let indicator = NSProgressIndicator(frame: CGRect(x: 26, y: 41, width: 23, height: 23))
        indicator.style = .spinning
        indicator.startAnimation(nil)
        let caption = NSTextField(labelWithString: "正在启动本机后台服务…")
        caption.frame = CGRect(x: 62, y: 41, width: 260, height: 24)
        progress.contentView?.addSubview(indicator)
        progress.contentView?.addSubview(caption)
        progress.center()
        progress.makeKeyAndOrderFront(nil)
        runHelper(service, ["--install-agent", Bundle.main.bundleURL.path]) { problem in
            progress.orderOut(nil)
            self.starting = false
            if let problem {
                self.showError("后台服务未能启动", problem)
            } else {
                self.backgroundReady = true
                self.showDashboard()
            }
        }
    }

    @objc private func stopBackground() {
        guard let service = packagedService, !starting else { return }
        let prompt = NSAlert()
        prompt.messageText = "停用后台服务？"
        prompt.informativeText = "后台调度将停止。在下次启动应用并启用服务后恢复。"
        prompt.addButton(withTitle: "停用")
        prompt.addButton(withTitle: "取消")
        guard prompt.runModal() == .alertFirstButtonReturn else { return }
        runHelper(service, ["--stop-agent"]) { problem in
            if let problem {
                self.showError("后台服务未能停用", problem)
            } else {
                NSApp.terminate(nil)
            }
        }
    }

    private func runHelper(_ service: URL, _ args: [String], completion: @escaping (String?) -> Void) {
        let process = Process()
        let errors = Pipe()
        process.executableURL = service
        process.arguments = args
        process.standardOutput = FileHandle.nullDevice
        process.standardError = errors
        process.terminationHandler = { process in
            let data = errors.fileHandleForReading.readDataToEndOfFile()
            let detail = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
            let result = process.terminationStatus == 0 ? nil : (detail.isEmpty ? "请查看应用日志。" : detail)
            DispatchQueue.main.async { completion(result) }
        }
        do {
            try process.run()
        } catch {
            completion("无法运行应用内的后台组件。")
        }
    }

    private func showError(_ title: String, _ detail: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = detail
        alert.runModal()
    }

    private func loadWindow() -> Bool {
        guard let token = try? String(contentsOf: state.appendingPathComponent("access-token"), encoding: .utf8),
              let portText = try? String(contentsOf: state.appendingPathComponent("dashboard-port"), encoding: .utf8),
              let port = Int(portText.trimmingCharacters(in: .whitespacesAndNewlines)) else { return false }
        var address = URLComponents()
        address.scheme = "http"
        address.host = "127.0.0.1"
        address.port = port
        address.path = "/"
        address.fragment = "key=" + token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let url = address.url else { return false }

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()
        config.userContentController.add(self, name: "testNotification")
        let view = WKWebView(frame: .zero, configuration: config)
        view.navigationDelegate = self
        webView = view
        view.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
        let dashboard = NSWindow(
            contentRect: CGRect(x: 0, y: 0, width: 1080, height: 750),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false
        )
        dashboard.title = "Codex Auto Resume"
        dashboard.delegate = self
        dashboard.isReleasedWhenClosed = false
        dashboard.minSize = NSSize(width: 380, height: 425)
        dashboard.contentView = view
        dashboard.center()
        dashboard.setFrameAutosaveName("CodexAutoResumeDashboard")
        window = dashboard
        let menu = NSMenu()
        let item = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "退出 Codex Auto Resume", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item.submenu = appMenu
        menu.addItem(item)
        NSApp.mainMenu = menu
        return true
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let alert = NSAlert()
        alert.messageText = "无法连接 Codex Auto Resume"
        alert.informativeText = "关闭后重新打开应用，以重连本机后台服务。"
        if let dashboard = window {
            alert.beginSheetModal(for: dashboard) { _ in NSApp.terminate(nil) }
        }
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        let origin = message.frameInfo.securityOrigin
        guard message.name == "testNotification", message.frameInfo.isMainFrame,
              origin.protocol == "http", origin.host == "127.0.0.1" else { return }
        sendNotification("Codex Auto Resume 测试通知", ask: true) { status in
            self.webView?.evaluateJavaScript("window.dispatchEvent(new CustomEvent('resume-notification', {detail:'\(status)'}))")
        }
    }

    private func sendNotification(_ message: String, ask: Bool, completion: @escaping (String) -> Void) {
        let center = UNUserNotificationCenter.current()
        func finish(_ status: String) {
            let path = state.appendingPathComponent("notification-status")
            try? status.write(to: path, atomically: true, encoding: .utf8)
            DispatchQueue.main.async { completion(status) }
        }
        func submit() {
            let content = UNMutableNotificationContent()
            content.title = "Codex Auto Resume"
            content.body = message
            content.sound = .default
            let request = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
            center.add(request) { error in
                finish(error == nil ? "delivered-to-system" : "error")
            }
        }
        center.getNotificationSettings { settings in
            switch settings.authorizationStatus {
            case .authorized, .provisional, .ephemeral:
                submit()
            case .notDetermined where ask:
                center.requestAuthorization(options: [.alert, .sound]) { granted, error in
                    if granted { submit() }
                    else { finish(error == nil ? "denied" : "permission-error") }
                }
            case .notDetermined:
                finish("pending")
            default:
                finish("denied")
            }
        }
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound, .list])
    }
}

let app = NSApplication.shared
let launcher = Launcher()
app.delegate = launcher
app.run()
