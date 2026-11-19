import AppKit
import SwiftUI
import WebKit
import Darwin
import CryptoKit
import UserNotifications

@MainActor
final class DashboardHost: ObservableObject {
    @Published var dashboardURL: URL?
    @Published var message = "Preparing the local dashboard..."
    @Published var ready = false

    private var dashboardProcess: Process?
    private var starting = false
    private var inboxMonitor: Task<Void, Never>?
    private var dashboardToken = ""
    private var knownHandoffStates: Set<String>?
    private var handoffNotificationKey = "rflow.notified-handoffs"
    private var notificationPermissionRequested = false
    private let defaultPort = 5555
    private var actualPort: Int = 5555
    private let rootKey = "sellbird.project-root"

    var projectRoot: URL? {
        let saved = UserDefaults.standard.string(forKey: rootKey)
        let bundled = Bundle.main.object(forInfoDictionaryKey: "SellbirdProjectRoot") as? String
        guard let value = saved ?? bundled, !value.isEmpty else { return nil }
        return URL(fileURLWithPath: value).standardizedFileURL
    }

    func start() async {
        guard !starting else { return }
        starting = true
        defer { starting = false }
        guard let root = projectRoot, isProject(root) else {
            message = "Select the R Flow project folder with its installed .venv."
            ready = false
            return
        }
        let python = root.appendingPathComponent(".venv/bin/python")
        guard FileManager.default.isExecutableFile(atPath: python.path) else {
            message = "The project .venv is missing. Install the project dependencies before opening the app."
            ready = false
            return
        }
        do {
            if try await reuseExistingDashboard(root: root) {
                return
            }
            try launchDashboard(python: python, root: root)
            for _ in 0..<100 {
                if dashboardProcess?.isRunning == false {
                    let tail = startupLogTail(root: root)
                    throw DesktopError.message(tail.isEmpty
                        ? "The dashboard process exited during startup."
                        : "The dashboard process exited during startup:\n\(tail)")
                }
                if let port = await dashboardIsReady(root: root) {
                    actualPort = port
                    try await openDashboard(root: root, port: port)
                    return
                }
                try await Task.sleep(for: .milliseconds(200))
            }
            throw DesktopError.message("The local dashboard did not become ready within 20 seconds.")
        } catch {
            message = error.localizedDescription
            ready = false
        }
    }

    func restart() {
        stopOwnedDashboard()
        dashboardURL = nil
        ready = false
        Task { await start() }
    }

    func chooseProject() {
        let panel = NSOpenPanel()
        panel.title = "Choose the R Flow project folder"
        panel.prompt = "Use This Folder"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        if panel.runModal() == .OK, let url = panel.url, isProject(url) {
            UserDefaults.standard.set(url.path, forKey: rootKey)
            stopOwnedDashboard()
            dashboardURL = nil
            Task { await start() }
        } else if panel.url != nil {
            message = "That folder is not a project checkout with an installed .venv."
        }
    }

    func stopOwnedDashboard() {
        inboxMonitor?.cancel()
        inboxMonitor = nil
        dashboardToken = ""
        guard let process = dashboardProcess else { return }
        if process.isRunning {
            process.terminate()
            process.waitUntilExit()
        }
        dashboardProcess = nil
    }

    private func isProject(_ root: URL) -> Bool {
        let manager = FileManager.default
        return manager.fileExists(atPath: root.appendingPathComponent("pyproject.toml").path)
            && manager.fileExists(atPath: root.appendingPathComponent("sellbird/__init__.py").path)
            && manager.isExecutableFile(
                atPath: root.appendingPathComponent(".venv/bin/python").path)
    }

    private func launchDashboard(python: URL, root: URL) throws {
        let process = Process()
        process.executableURL = python
        process.arguments = [
            "-m", "sellbird.cli", "dashboard", "--host", "127.0.0.1",
            "--port", String(defaultPort)
        ]
        process.currentDirectoryURL = root
        var environment = ProcessInfo.processInfo.environment
        environment["SELLBIRD_HOME"] = root.path
        environment["PYTHONPATH"] = [root.path, environment["PYTHONPATH"]]
            .compactMap { $0 }.joined(separator: ":")
        process.environment = environment
        let logURL = root.appendingPathComponent("data/dashboard-start.log")
        if !FileManager.default.fileExists(atPath: logURL.path) {
            FileManager.default.createFile(atPath: logURL.path, contents: nil)
        }
        if let logHandle = try? FileHandle(forWritingTo: logURL) {
            logHandle.seekToEndOfFile()
            process.standardOutput = FileHandle.nullDevice
            process.standardError = logHandle
        } else {
            process.standardOutput = FileHandle.nullDevice
            process.standardError = FileHandle.nullDevice
        }
        process.terminationHandler = { [weak self] _ in
            Task { @MainActor in
                guard self?.dashboardProcess === process else { return }
                self?.dashboardProcess = nil
                self?.dashboardURL = nil
                self?.ready = false
                self?.message = "Dashboard stopped. Restart it to reconnect."
            }
        }
        try process.run()
        dashboardProcess = process
        message = "Starting R Flow dashboard..."
    }

    private func startupLogTail(root: URL) -> String {
        let logURL = root.appendingPathComponent("data/dashboard-start.log")
        guard let raw = try? Data(contentsOf: logURL),
              let text = String(data: raw, encoding: .utf8) else { return "" }
        let lines = text.components(separatedBy: .newlines)
        return lines.suffix(10).joined(separator: "\n")
    }

    private func reuseExistingDashboard(root: URL) async throws -> Bool {
        let instanceFile = root.appendingPathComponent("data/dashboard.json")
        guard let raw = try? Data(contentsOf: instanceFile),
              let info = try? JSONSerialization.jsonObject(with: raw) as? [String: Any],
              let instance = info["instance"] as? String,
              let existingPort = info["port"] as? Int,
              (1...65535).contains(existingPort) else {
            return false
        }
        guard let running = await dashboardInstance(port: existingPort),
              running["instance"] as? String == instance else {
            return false
        }
        // A backend keeps the Python it started with. If the code on disk is
        // newer (stale) we do not stop it ourselves here: the backend being
        // launched shuts a stale instance down gracefully and takes the port.
        let current = running["code_version"] as? String
        if current == nil || (running["stale"] as? Bool) == true {
            return false
        }
        try await openDashboard(root: root, port: existingPort)
        return true
    }

    private func dashboardInstance(port: Int) async -> [String: Any]? {
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/instance") else { return nil }
        var request = URLRequest(url: url)
        request.timeoutInterval = 1
        guard let (data, response) = try? await URLSession.shared.data(for: request),
              (response as? HTTPURLResponse)?.statusCode == 200,
              let result = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              result["instance"] is String else { return nil }
        return result
    }

    /// Read the published dashboard.json and confirm a live backend on that
    /// port is our instance and not stale. Returns the actual port, or nil.
    private func dashboardIsReady(root: URL) async -> Int? {
        let instanceFile = root.appendingPathComponent("data/dashboard.json")
        guard let raw = try? Data(contentsOf: instanceFile),
              let info = try? JSONSerialization.jsonObject(with: raw) as? [String: Any],
              let publishedInstance = info["instance"] as? String,
              let port = info["port"] as? Int,
              (1...65535).contains(port) else { return nil }
        guard let running = await dashboardInstance(port: port),
              running["instance"] as? String == publishedInstance,
              let _ = running["code_version"] as? String,
              (running["stale"] as? Bool) != true else { return nil }
        return port
    }

    private func openDashboard(root: URL, port: Int) async throws {
        let tokenURL = root.appendingPathComponent("data/dashboard-token")
        let attributes = try FileManager.default.attributesOfItem(atPath: tokenURL.path)
        guard (attributes[.type] as? FileAttributeType) == .typeRegular,
              let mode = (attributes[.posixPermissions] as? NSNumber)?.intValue,
              mode & 0o077 == 0,
              let owner = (attributes[.ownerAccountID] as? NSNumber)?.uint32Value,
              owner == getuid() else {
            throw DesktopError.message("The dashboard token file is missing or not safely readable.")
        }
        let token = try String(contentsOf: tokenURL, encoding: .ascii)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard token.range(of: "^[A-Za-z0-9_-]{43,128}$", options: .regularExpression) != nil,
              let url = URL(string: "http://127.0.0.1:\(port)/#token=\(token)") else {
            throw DesktopError.message("The dashboard token file is missing or not safely readable.")
        }
        dashboardURL = url
        dashboardToken = token
        message = "Connected to the local R Flow dashboard on port \(port)."
        ready = true
        let projectKey = SHA256.hash(data: Data(root.path.utf8))
            .map { String(format: "%02x", $0) }.joined()
        handoffNotificationKey = "rflow.notified-handoffs.\(projectKey)"
        knownHandoffStates = nil
        startHandoffMonitor(port: port)
    }

    private func startHandoffMonitor(port: Int) {
        inboxMonitor?.cancel()
        requestNotificationPermission()
        let token = dashboardToken
        inboxMonitor = Task { [weak self] in
            while !Task.isCancelled {
                guard let self else { return }
                await self.refreshInboxAndNotify(port: port, token: token)
                try? await Task.sleep(for: .seconds(120))
            }
        }
    }

    private func requestNotificationPermission() {
        guard !notificationPermissionRequested else { return }
        notificationPermissionRequested = true
        UNUserNotificationCenter.current().delegate = RFlowNotificationDelegate.shared
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) {
            _, error in
            if let error {
                NSLog("R Flow could not request notification permission: %@", error.localizedDescription)
            }
        }
    }

    private func refreshInboxAndNotify(port: Int, token: String) async {
        guard let before = await handoffs(port: port, token: token) else { return }
        if knownHandoffStates == nil {
            let saved = UserDefaults.standard.stringArray(forKey: handoffNotificationKey)
            knownHandoffStates = saved.map { Set($0) }
                ?? Set(before.compactMap(handoffStateKey))
        }
        guard await syncInbox(port: port, token: token),
              let current = await handoffs(port: port, token: token) else { return }
        let existing = knownHandoffStates ?? []
        let fresh = current.filter { row in
            guard let key = handoffStateKey(row) else { return false }
            return !existing.contains(key)
        }
        let currentStates = Set(current.compactMap(handoffStateKey))
        knownHandoffStates = currentStates
        UserDefaults.standard.set(Array(currentStates).sorted(), forKey: handoffNotificationKey)
        for row in fresh {
            notifyForHandoff(row)
        }
    }

    private func handoffStateKey(_ row: [String: Any]) -> String? {
        guard let id = row["id"] as? String else { return nil }
        return id + "|" + (row["updated_at"] as? String ?? "")
    }

    private func handoffs(port: Int, token: String) async -> [[String: Any]]? {
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/conversations") else {
            return nil
        }
        var request = URLRequest(url: url)
        request.timeoutInterval = 10
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        guard let (data, response) = try? await URLSession.shared.data(for: request),
              let http = response as? HTTPURLResponse,
              http.statusCode == 200,
              let rows = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]] else {
            return nil
        }
        return rows.filter { ($0["status"] as? String) == "needs_human" }
    }

    private func syncInbox(port: Int, token: String) async -> Bool {
        guard let url = URL(string: "http://127.0.0.1:\(port)/api/inbox/sync?safety_only=true") else {
            return false
        }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = 30
        request.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        guard let (data, response) = try? await URLSession.shared.data(for: request),
              let http = response as? HTTPURLResponse,
              http.statusCode == 200,
              let result = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return false
        }
        return result["success"] as? Bool == true
    }

    private func notifyForHandoff(_ row: [String: Any]) {
        let content = UNMutableNotificationContent()
        content.title = "R Flow needs you"
        content.subtitle = (row["company"] as? String).flatMap { $0.isEmpty ? nil : $0 }
            ?? "New handoff"
        let handoff = row["handoff"] as? [String: Any] ?? [:]
        content.body = (handoff["reason"] as? String)
            ?? (handoff["summary"] as? String)
            ?? "A conversation needs your attention."
        content.sound = .default
        let id = row["id"] as? String ?? UUID().uuidString
        let request = UNNotificationRequest(
            identifier: "rflow-handoff-\(id)", content: content, trigger: nil)
        UNUserNotificationCenter.current().add(request) { error in
            if let error {
                NSLog("R Flow could not deliver a handoff notification: %@", error.localizedDescription)
            }
        }
    }
}

final class RFlowNotificationDelegate: NSObject, UNUserNotificationCenterDelegate {
    static let shared = RFlowNotificationDelegate()

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        completionHandler([.banner, .sound])
    }
}

private enum DesktopError: LocalizedError {
    case message(String)
    var errorDescription: String? {
        if case let .message(text) = self { return text }
        return "R Flow could not start."
    }
}

@main
struct SellbirdDesktopApp: App {
    @NSApplicationDelegateAdaptor(SellbirdAppDelegate.self) private var appDelegate
    @StateObject private var host = DashboardHost()

    var body: some Scene {
        WindowGroup {
            DesktopWindow(host: host)
                .frame(minWidth: 1050, minHeight: 700)
                .onAppear { appDelegate.host = host }
                .task { await host.start() }
        }
        .commands {
            CommandGroup(replacing: .newItem) {}
        }
    }
}

@MainActor
final class SellbirdAppDelegate: NSObject, NSApplicationDelegate {
    weak var host: DashboardHost?

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    func applicationWillTerminate(_ notification: Notification) {
        host?.stopOwnedDashboard()
    }
}

struct DesktopWindow: View {
    @ObservedObject var host: DashboardHost

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                Image(systemName: "bird.fill")
                    .font(.system(size: 18, weight: .semibold))
                    .foregroundStyle(Color(red: 0.18, green: 0.35, blue: 0.88))
                Text("R Flow")
                    .font(.system(size: 16, weight: .semibold))
                Circle()
                    .fill(host.ready ? Color.green : Color.secondary)
                    .frame(width: 8, height: 8)
                Text(host.message)
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                Spacer()
                Button("Project folder", action: host.chooseProject)
                    .help("Choose the project source checkout")
                Button("Restart", action: host.restart)
                    .disabled(host.projectRoot == nil)
            }
            .padding(.horizontal, 18)
            .padding(.vertical, 12)
            Divider()
            if let url = host.dashboardURL {
                SellbirdWebView(url: url)
            } else {
                VStack(spacing: 14) {
                    Image(systemName: "bird.fill")
                        .font(.system(size: 44))
                        .foregroundStyle(Color(red: 0.18, green: 0.35, blue: 0.88))
                    Text("R Flow")
                        .font(.system(size: 28, weight: .semibold))
                    Text(host.message)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                        .frame(maxWidth: 520)
                    Button("Choose R Flow project folder", action: host.chooseProject)
                        .buttonStyle(.borderedProminent)
                    Button("Try again") { Task { await host.start() } }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .background(Color(nsColor: .windowBackgroundColor))
    }
}

struct SellbirdWebView: NSViewRepresentable {
    let url: URL

    func makeCoordinator() -> Coordinator { Coordinator(port: url.port ?? 5555) }

    func makeNSView(context: Context) -> WKWebView {
        let view = WKWebView(frame: .zero)
        view.navigationDelegate = context.coordinator
        view.uiDelegate = context.coordinator
        view.load(URLRequest(url: url))
        return view
    }

    func updateNSView(_ view: WKWebView, context: Context) {
        guard view.url?.absoluteString != url.absoluteString else { return }
        view.load(URLRequest(url: url))
    }

    final class Coordinator: NSObject, WKNavigationDelegate, WKUIDelegate {
        private let localHost = "127.0.0.1"
        private let localPort: Int

        init(port: Int = 5555) {
            localPort = port
        }

        func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                     decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
            guard let url = navigationAction.request.url else {
                decisionHandler(.cancel)
                return
            }
            if url.scheme == "http", url.host == localHost, url.port == localPort {
                decisionHandler(.allow)
            } else if navigationAction.navigationType == .linkActivated,
                      ["https", "mailto"].contains(url.scheme?.lowercased() ?? "") {
                NSWorkspace.shared.open(url)
                decisionHandler(.cancel)
            } else {
                decisionHandler(.cancel)
            }
        }

        func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                     for navigationAction: WKNavigationAction,
                     windowFeatures: WKWindowFeatures) -> WKWebView? {
            if let url = navigationAction.request.url,
               ["https", "mailto"].contains(url.scheme?.lowercased() ?? "") {
                NSWorkspace.shared.open(url)
            }
            return nil
        }

        func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                     initiatedByFrame frame: WKFrameInfo,
                     completionHandler: @escaping (Bool) -> Void) {
            let alert = NSAlert()
            alert.messageText = "R Flow"
            alert.informativeText = message
            alert.alertStyle = .warning
            alert.addButton(withTitle: "Continue")
            alert.addButton(withTitle: "Cancel")
            completionHandler(alert.runModal() == .alertFirstButtonReturn)
        }

        func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                     initiatedByFrame frame: WKFrameInfo,
                     completionHandler: @escaping () -> Void) {
            let alert = NSAlert()
            alert.messageText = "R Flow"
            alert.informativeText = message
            alert.addButton(withTitle: "OK")
            alert.runModal()
            completionHandler()
        }
    }
}
