import Cocoa
import WebKit

// Native window for SlickHub: starts the bundled server using a self-contained Python,
// stores all writable config/db/logs under ~/Library/Application Support/SlickHub,
// and stops the server when the app quits. Built by build_app.sh.
let port = ProcessInfo.processInfo.environment["HUB_PORT"] ?? "8765"
let host = ProcessInfo.processInfo.environment["HUB_HOST"] ?? "127.0.0.1"
let url = URL(string: "http://\(host == "0.0.0.0" ? "127.0.0.1" : host):\(port)/")!

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate {
    let server = Process()
    var startedServer = false
    let web = WKWebView(frame: .zero)
    var window: NSWindow!
    var page = url

    func applicationDidFinishLaunching(_ note: Notification) {
        let dataDir = ProcessInfo.processInfo.environment["HUB_DATA_DIR"]
            ?? (NSHomeDirectory() + "/Library/Application Support/SlickHub")
        let fm = FileManager.default
        let logDir = dataDir + "/db"
        try? fm.createDirectory(atPath: logDir, withIntermediateDirectories: true)
        try? fm.createDirectory(atPath: dataDir + "/config", withIntermediateDirectories: true)

        server.executableURL = URL(fileURLWithPath: "/bin/sh")
        server.currentDirectoryURL = Bundle.main.resourceURL
        // Isolated mode (-I) ignores PYTHONDONTWRITEBYTECODE, so pass -B explicitly
        // to keep the signed app bundle free of __pycache__ files.
        server.arguments = ["-c", """
            export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
            export HUB_DATA_DIR="$1"
            export HUB_HOST="$2"
            export HUB_PORT="$3"
            if [ ! -f "$HUB_DATA_DIR/config/config.json" ] && [ -f "$PWD/config.example.json" ]; then
                cp "$PWD/config.example.json" "$HUB_DATA_DIR/config/config.json"
            fi
            PY="$PWD/python/bin/python3"
            if ! "$PY" -I -B -c "import fastapi, uvicorn, psutil, httpx" 2>/dev/null; then
                echo "Bundled Python missing or incompatible" >&2
                exit 2
            fi
            # If something is already listening on the port, just connect the window to it.
            if "$PY" -I -B -c "import socket, sys; s=socket.socket(); sys.exit(0 if s.connect_ex(('127.0.0.1', int(sys.argv[1])))==0 else 1)" "$HUB_PORT"; then
                exit 3
            fi
            exec "$PY" -I -B -c "import os, sys, uvicorn; sys.path.insert(0, os.getcwd()); uvicorn.run('server:app', host=os.environ['HUB_HOST'], port=int(os.environ['HUB_PORT']), log_level='warning')"
            """, "--", dataDir, host, port]

        let logPath = logDir + "/hub.log"
        if !fm.fileExists(atPath: logPath) {
            fm.createFile(atPath: logPath, contents: nil)
        }
        if let logHandle = FileHandle(forWritingAtPath: logPath) {
            logHandle.seekToEndOfFile()
            server.standardOutput = logHandle
            server.standardError = logHandle
        }

        server.terminationHandler = { p in
            DispatchQueue.main.async {
                // 3 = another instance already serves on this port; keep window open.
                if p.terminationStatus == 3 {
                    self.startedServer = false
                    self.web.load(URLRequest(url: self.page))
                    return
                }
                if p.terminationReason == .exit && p.terminationStatus != 0 {
                    let a = NSAlert()
                    a.messageText = "SlickHub couldn't start"
                    a.informativeText = "Check \(logPath) for details."
                    a.runModal()
                }
                NSApp.terminate(nil)
            }
        }

        do {
            try server.run()
            startedServer = true
        } catch {
            let a = NSAlert()
            a.messageText = "SlickHub couldn't start"
            a.informativeText = error.localizedDescription
            a.runModal()
            NSApp.terminate(nil)
            return
        }

        web.navigationDelegate = self
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1360, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "SlickHub"
        window.minSize = NSSize(width: 960, height: 640)
        window.contentView = web
        window.center()
        window.setFrameAutosaveName("SlickHubMainWindow")
        window.makeKeyAndOrderFront(nil)
        web.load(URLRequest(url: page))
        NSApp.activate(ignoringOtherApps: true)
    }

    func webView(_ w: WKWebView, didFailProvisionalNavigation n: WKNavigation!, withError e: Error) {
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35) {
            w.load(URLRequest(url: self.page))
        }
    }

    func webView(_ w: WKWebView,
                 decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        // Open external links in the user's default browser instead of trapping them inside the app window.
        if navigationAction.navigationType == .linkActivated,
           let target = navigationAction.request.url,
           let scheme = target.scheme, (scheme == "http" || scheme == "https"),
           target.host != "127.0.0.1" && target.host != "localhost" {
            NSWorkspace.shared.open(target)
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ s: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ n: Notification) {
        if startedServer && server.isRunning {
            server.terminate()
        }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)

let menu = NSMenu()
let appMenu = NSMenu()
appMenu.addItem(withTitle: "Hide SlickHub", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
appMenu.addItem(withTitle: "Quit SlickHub", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

let edit = NSMenu(title: "Edit")
edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")

let win = NSMenu(title: "Window")
win.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
win.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")

let viewMenu = NSMenu(title: "View")
let reloadItem = NSMenuItem(title: "Reload", action: #selector(WKWebView.reload(_:)), keyEquivalent: "r")
reloadItem.target = delegate.web
viewMenu.addItem(reloadItem)

for m in [appMenu, edit, viewMenu, win] {
    let item = NSMenuItem()
    item.submenu = m
    menu.addItem(item)
}
app.mainMenu = menu
app.run()
