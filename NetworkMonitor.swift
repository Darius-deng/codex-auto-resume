import AppKit
import Foundation
import Network

func emit(_ event: String) {
    FileHandle.standardOutput.write(Data((event + "\n").utf8))
}

let monitor = NWPathMonitor()
let once = CommandLine.arguments.contains("--once")
monitor.pathUpdateHandler = { path in
    emit(path.status == .satisfied ? "online" : "offline")
    if once { exit(0) }
}
let wakeObserver = NSWorkspace.shared.notificationCenter.addObserver(
    forName: NSWorkspace.didWakeNotification, object: nil, queue: .main
) { _ in
    emit("wake")
}
monitor.start(queue: .main)
RunLoop.main.run()
