// Agent Cockpit — a minimal native macOS shell around the dashboard served at
// http://127.0.0.1:8457 (ghostty_dashboard.py, kept alive by launchd).
//
// Why native instead of a browser --app window: the old bundle's executable was
// a shell script that opened a Chrome window and exited, so macOS never saw the
// app as running (no Dock dot) and every Dock click re-ran the script. This is
// a real, long-lived NSApplication: one process, one main window, a Dock
// running indicator, reopen-on-click, Cmd-Q to quit.
//
// Built by make-cockpit-app.sh with `swiftc`; no Xcode project needed.

import Cocoa
import WebKit

let dashboardURL = URL(string: "http://127.0.0.1:8457/")!
let retryInterval: TimeInterval = 2.0

/// Hosts that stay inside the app. Everything else goes to the default browser.
func isLocal(_ url: URL?) -> Bool {
    guard let url = url else { return false }
    if let scheme = url.scheme?.lowercased(), !["http", "https"].contains(scheme) {
        // about:blank, blob:, data: etc. stay in-app; mailto:, tel:… go out.
        return ["about", "blob", "data", "javascript"].contains(scheme)
    }
    let host = (url.host ?? "").lowercased()
    return host == "127.0.0.1" || host == "localhost" || host == "::1" || host == "[::1]"
}

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate,
                         WKNavigationDelegate, WKUIDelegate {
    var window: NSWindow!
    var webView: WKWebView!
    /// Secondary in-app windows (e.g. the /project info page via window.open).
    var popups: [NSWindow] = []
    var retryTimer: Timer?
    var showingOfflinePage = false

    // MARK: Lifecycle

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()          // persistent localStorage
        config.preferences.javaScriptCanOpenWindowsAutomatically = true

        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = true
        webView.setValue(false, forKey: "drawsBackground")  // no white flash

        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Agent Cockpit"
        window.contentView = webView
        window.isReleasedWhenClosed = false   // keep it so reopen can show it again
        window.delegate = self
        window.backgroundColor = NSColor(calibratedWhite: 0.08, alpha: 1)
        window.center()
        window.setFrameAutosaveName("AgentCockpitMainWindow")
        window.tabbingMode = .disallowed

        loadDashboard()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    /// Dock click / `open` / Spotlight relaunch while running: surface the window.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showMainWindow()
        return true
    }

    /// Closing the window keeps the app (and Dock dot) alive, like Safari/Mail.
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationSupportsSecureRestorableState(_ app: NSApplication) -> Bool { true }

    @objc func showMainWindow() {
        if window.isMiniaturized { window.deminiaturize(nil) }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        if showingOfflinePage { loadDashboard() }
    }

    func windowWillClose(_ note: Notification) {
        if let w = note.object as? NSWindow, w !== window {
            popups.removeAll { $0 === w }
        }
    }

    // MARK: Loading + retry

    func loadDashboard() {
        retryTimer?.invalidate()
        webView.load(URLRequest(url: dashboardURL, cachePolicy: .reloadIgnoringLocalCacheData,
                                timeoutInterval: 10))
    }

    @objc func reload(_ sender: Any?) {
        // Reload whichever web view is in the key window.
        if let wv = NSApp.keyWindow?.contentView as? WKWebView, wv !== webView {
            wv.reload()
        } else if showingOfflinePage || webView.url == nil {
            loadDashboard()
        } else {
            webView.reload()
        }
    }

    func showOffline(_ error: Error) {
        showingOfflinePage = true
        let msg = (error as NSError).localizedDescription
            .replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
        let html = """
        <!doctype html><meta charset="utf-8">
        <style>
          html,body{height:100%;margin:0;background:#141414;color:#ddd;
            font:15px -apple-system,BlinkMacSystemFont,sans-serif}
          body{display:flex;align-items:center;justify-content:center;text-align:center}
          h1{font-size:20px;font-weight:600;margin:0 0 10px}
          p{margin:6px 0;color:#999} code{color:#bbb}
        </style>
        <div><h1>Waiting for the dashboard…</h1>
        <p>Couldn't reach <code>\(dashboardURL.absoluteString)</code> (\(msg)).</p>
        <p>Retrying every \(Int(retryInterval)) s. The launchd agent
        <code>com.rhmiyakawa.ghostty-launcher</code> should bring it back.</p></div>
        """
        webView.loadHTMLString(html, baseURL: nil)
        retryTimer?.invalidate()
        retryTimer = Timer.scheduledTimer(withTimeInterval: retryInterval, repeats: false) { [weak self] _ in
            self?.loadDashboard()
        }
    }

    // MARK: WKNavigationDelegate

    func webView(_ wv: WKWebView, didFinish nav: WKNavigation!) {
        if wv === webView, let url = wv.url, url.scheme?.hasPrefix("http") == true {
            showingOfflinePage = false
        }
        if wv !== webView, let t = wv.title, !t.isEmpty { wv.window?.title = t }
    }

    func webView(_ wv: WKWebView, didFailProvisionalNavigation nav: WKNavigation!, withError error: Error) {
        let e = error as NSError
        if e.domain == NSURLErrorDomain && e.code == NSURLErrorCancelled { return }
        if wv === webView { showOffline(error) }
    }

    func webView(_ wv: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let url = action.request.url
        // Subframes (iframes) load whatever they need.
        let isMainFrame = action.targetFrame?.isMainFrame ?? true
        if !isMainFrame || isLocal(url) {
            decisionHandler(.allow)
            return
        }
        if let url = url { NSWorkspace.shared.open(url) }
        decisionHandler(.cancel)
    }

    // If the dashboard process dies while open, WebKit's content process can
    // go blank; reload it.
    func webViewWebContentProcessDidTerminate(_ wv: WKWebView) {
        if wv === webView { loadDashboard() } else { wv.reload() }
    }

    // MARK: WKUIDelegate

    /// window.open / target=_blank. External URLs open in the default browser;
    /// localhost pages (e.g. /project?name=…) get a second in-app window.
    func webView(_ wv: WKWebView, createWebViewWith config: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        let url = action.request.url
        if let url = url, !isLocal(url) || url.scheme == nil {
            NSWorkspace.shared.open(url)
            return nil
        }
        if url == nil { return nil }

        let w = CGFloat(windowFeatures.width?.doubleValue ?? 920)
        let h = CGFloat(windowFeatures.height?.doubleValue ?? 1040)
        let child = WKWebView(frame: NSRect(x: 0, y: 0, width: w, height: h), configuration: config)
        child.navigationDelegate = self
        child.uiDelegate = self
        child.setValue(false, forKey: "drawsBackground")

        let win = NSWindow(contentRect: NSRect(x: 0, y: 0, width: w, height: h),
                           styleMask: [.titled, .closable, .miniaturizable, .resizable],
                           backing: .buffered, defer: false)
        win.title = "Agent Cockpit"
        win.contentView = child
        win.isReleasedWhenClosed = false
        win.delegate = self
        win.backgroundColor = window.backgroundColor
        win.tabbingMode = .disallowed
        win.cascadeTopLeft(from: NSPoint(x: window.frame.minX + 40, y: window.frame.maxY - 40))
        win.makeKeyAndOrderFront(nil)
        popups.append(win)
        return child
    }

    /// window.close() from a popup.
    func webViewDidClose(_ wv: WKWebView) {
        if wv === webView { window.orderOut(nil) } else { wv.window?.close() }
    }

    func webView(_ wv: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = NSAlert()
        a.messageText = message
        a.addButton(withTitle: "OK")
        present(a, in: wv) { _ in completionHandler() }
    }

    func webView(_ wv: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = NSAlert()
        a.messageText = message
        a.addButton(withTitle: "OK")
        a.addButton(withTitle: "Cancel")
        present(a, in: wv) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    func webView(_ wv: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String,
                 defaultText: String?, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping (String?) -> Void) {
        let a = NSAlert()
        a.messageText = prompt
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        field.stringValue = defaultText ?? ""
        a.accessoryView = field
        a.addButton(withTitle: "OK")
        a.addButton(withTitle: "Cancel")
        a.window.initialFirstResponder = field
        present(a, in: wv) { completionHandler($0 == .alertFirstButtonReturn ? field.stringValue : nil) }
    }

    func webView(_ wv: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping ([URL]?) -> Void) {
        let p = NSOpenPanel()
        p.allowsMultipleSelection = parameters.allowsMultipleSelection
        p.canChooseDirectories = parameters.allowsDirectories
        p.canChooseFiles = true
        p.begin { completionHandler($0 == .OK ? p.urls : nil) }
    }

    private func present(_ alert: NSAlert, in wv: WKWebView,
                         _ done: @escaping (NSApplication.ModalResponse) -> Void) {
        if let w = wv.window, w.isVisible {
            alert.beginSheetModal(for: w, completionHandler: done)
        } else {
            done(alert.runModal())
        }
    }

    // MARK: Menu

    func buildMenu() {
        let main = NSMenu()

        let appItem = NSMenuItem(); main.addItem(appItem)
        let app = NSMenu()
        app.addItem(withTitle: "About Agent Cockpit",
                    action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        app.addItem(.separator())
        app.addItem(withTitle: "Hide Agent Cockpit", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let hideOthers = app.addItem(withTitle: "Hide Others",
                                     action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        hideOthers.keyEquivalentModifierMask = [.command, .option]
        app.addItem(withTitle: "Show All", action: #selector(NSApplication.unhideAllApplications(_:)), keyEquivalent: "")
        app.addItem(.separator())
        app.addItem(withTitle: "Quit Agent Cockpit", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = app

        let editItem = NSMenuItem(); main.addItem(editItem)
        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = edit.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        edit.addItem(.separator())
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = edit

        let viewItem = NSMenuItem(); main.addItem(viewItem)
        let view = NSMenu(title: "View")
        view.addItem(withTitle: "Reload", action: #selector(reload(_:)), keyEquivalent: "r")
        let fs = view.addItem(withTitle: "Enter Full Screen",
                              action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        fs.keyEquivalentModifierMask = [.command, .control]
        viewItem.submenu = view

        let winItem = NSMenuItem(); main.addItem(winItem)
        let win = NSMenu(title: "Window")
        win.addItem(withTitle: "Agent Cockpit", action: #selector(showMainWindow), keyEquivalent: "0")
        win.addItem(.separator())
        win.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        win.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        win.addItem(withTitle: "Zoom", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "")
        winItem.submenu = win
        NSApp.windowsMenu = win

        NSApp.mainMenu = main
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
