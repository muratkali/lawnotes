// The notice about a newer Mac app: a menu, a small pill in the title strip, and nothing else. It never downloads,
// replaces or runs anything, never opens a window by itself and never takes focus from the editor.
import AppKit
import Foundation

@MainActor
final class UpdateController: NSObject, NSMenuItemValidation {
    private let defaults = UserDefaults.standard
    private let current: String?                  // nil outside a bundle (--repo runs): nothing to compare with
    private let environmentOff: Bool
    private var checking = false
    private(set) var available: String?
    var onChange: (String?) -> Void = { _ in }

    private let checkItem = NSMenuItem(title: "Check for Updates…", action: nil, keyEquivalent: "")
    private let autoItem = NSMenuItem(title: "Check for Updates Automatically", action: nil, keyEquivalent: "")
    private let downloadItem = NSMenuItem(title: "Download Law Notes…", action: nil, keyEquivalent: "")
    private let skipItem = NSMenuItem(title: "Skip This Version", action: nil, keyEquivalent: "")

    init(environment: [String: String]) {
        let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String
        current = version.flatMap { parseNumericVersion($0, parts: 3...3) == nil ? nil : $0 }
        environmentOff = environment["LAWNOTES_NO_UPDATE"] != nil
        super.init()
        for (item, action) in [(checkItem, #selector(checkNow(_:))), (autoItem, #selector(toggleAutomatic(_:))),
                               (downloadItem, #selector(download(_:))), (skipItem, #selector(skip(_:)))] {
            item.action = action
            item.target = self
        }
        refreshItems()
    }

    func addMenuItems(to menu: NSMenu) {
        for item in [checkItem, autoItem, downloadItem, skipItem] { menu.addItem(item) }
    }

    // MARK: automatic

    /// A few seconds after launch, and only if a day has passed; the result only moves the pill.
    func start() {
        guard current != nil else { return }
        Task {
            try? await Task.sleep(nanoseconds: 6_000_000_000)
            await automaticCheck()
        }
    }

    private var preference: Bool? { defaults.object(forKey: "checkForUpdates") as? Bool }

    private func automaticCheck() async {
        let last = defaults.object(forKey: "lastUpdateCheck") as? Double
        guard automaticCheckDue(preference: preference, environmentOff: environmentOff,
                                lastCheck: last.map { Date(timeIntervalSince1970: $0) }, now: Date()) else { return }
        defaults.set(Date().timeIntervalSince1970, forKey: "lastUpdateCheck")   // an attempt counts, so offline Macs do not retry at every launch
        let decision = await decide(skipped: defaults.string(forKey: "skippedUpdateVersion"))
        if case .newer(let version) = decision { setAvailable(version) }
    }

    private func decide(skipped: String?) async -> UpdateDecision {
        guard let current, let data = await fetchManifest() else { return .unusable }
        let v = ProcessInfo.processInfo.operatingSystemVersion
        return decideUpdate(manifest: data, current: current, macOS: "\(v.majorVersion).\(v.minorVersion).\(v.patchVersion)", skipped: skipped)
    }

    // MARK: state

    private func setAvailable(_ version: String?) {
        available = version
        refreshItems()
        onChange(version)
    }

    private func refreshItems() {
        downloadItem.title = available.map { "Download Law Notes \($0)…" } ?? "Download Law Notes…"
        downloadItem.isHidden = available == nil
        skipItem.isHidden = available == nil
    }

    // MARK: actions

    @objc func toggleAutomatic(_ sender: Any?) { defaults.set(!(preference ?? true), forKey: "checkForUpdates") }

    @objc func download(_ sender: Any?) { NSWorkspace.shared.open(UpdateSite.downloadPage) }

    @objc func skip(_ sender: Any?) {
        guard let version = available else { return }
        defaults.set(version, forKey: "skippedUpdateVersion")
        setAvailable(nil)
    }

    /// The pill's right-click menu.
    func pillMenu() -> NSMenu {
        let menu = NSMenu()
        for (title, action) in [("Download Law Notes \(available ?? "")…", #selector(download(_:))), ("Skip This Version", #selector(skip(_:)))] {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: "")
            item.target = self
            menu.addItem(item)
        }
        return menu
    }

    @objc func checkNow(_ sender: Any?) {
        guard !checking else { return }
        checking = true
        defaults.set(Date().timeIntervalSince1970, forKey: "lastUpdateCheck")
        Task {
            let decision = await decide(skipped: nil)       // asking by hand ignores "skip"
            checking = false
            switch decision {
            case .newer(let version):
                setAvailable(version)
                let a = NSAlert()
                a.messageText = "Law Notes \(version) is available"
                a.informativeText = "Open the download page to get it. Law Notes does not download or install anything by itself."
                a.addButton(withTitle: "Open Download Page")
                a.addButton(withTitle: "Not Now")
                a.addButton(withTitle: "Skip This Version")
                switch a.runModal() {
                case .alertFirstButtonReturn: download(nil)
                case .alertThirdButtonReturn: skip(nil)
                default: break
                }
            case .notNewer:
                let a = NSAlert()
                a.messageText = "You have the newest version"
                a.informativeText = "Law Notes \(current ?? "") is the newest version for this Mac."
                a.runModal()
            case .unusable:
                let a = NSAlert()
                a.messageText = "Couldn't check"
                a.informativeText = "Law Notes could not find out whether there is a newer version. Check your internet connection and try again later."
                a.runModal()
            }
        }
    }

    func validateMenuItem(_ item: NSMenuItem) -> Bool {
        let usable = current != nil && !environmentOff
        switch item.action {
        case #selector(toggleAutomatic(_:)):
            item.state = (preference ?? true) && usable ? .on : .off
            return usable
        case #selector(checkNow(_:)): return usable && !checking
        default: return true
        }
    }
}

/// The small "1.8.0 available" pill. A click opens the download page (the controller decides); right-click offers to skip.
@MainActor
final class UpdatePill: NSButton {
    var menuProvider: () -> NSMenu? = { nil }
    override var acceptsFirstResponder: Bool { false }
    override var mouseDownCanMoveWindow: Bool { false }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override func menu(for event: NSEvent) -> NSMenu? { menuProvider() }

    convenience init() {
        self.init(frame: .zero)
        isBordered = false
        bezelStyle = .regularSquare
        refusesFirstResponder = true
        wantsLayer = true
        isHidden = true
        font = .systemFont(ofSize: 11, weight: .medium)
        setAccessibilityLabel("Newer version available")
    }

    func show(version: String?) {
        guard let version else { isHidden = true; return }
        let text = "\(version) available"
        attributedTitle = NSAttributedString(string: text, attributes: [
            .font: NSFont.systemFont(ofSize: 11, weight: .medium), .foregroundColor: NSColor.controlAccentColor])
        toolTip = "Law Notes \(version) is available. Click to open the download page."
        layer?.backgroundColor = NSColor.controlAccentColor.withAlphaComponent(0.16).cgColor
        isHidden = false
        sizeToFit()
    }

    override var intrinsicContentSize: NSSize {
        let base = super.intrinsicContentSize
        return NSSize(width: base.width + 14, height: 20)
    }

    override func layout() {
        super.layout()
        layer?.cornerRadius = bounds.height / 2
    }
}
