// In-app updates via Sparkle 2 (when linked into the Mac app bundle); compiles cleanly without Sparkle too.
import AppKit
import Foundation
#if canImport(Sparkle)
import Sparkle
#endif

enum UpdateSite {
    static let feedURL = "https://raw.githubusercontent.com/muratkali/lawnotes/main/mac/appcast.xml"
    static let downloadPage = URL(string: "https://tryversal.com/lawnotes")!
}

struct UpdateConfig: Encodable, Equatable {
    let sparkleLinked: Bool
    let bundled: Bool
    let feedURL: String?
    let hasPublicKey: Bool
    let environmentOff: Bool
    let canStart: Bool
}

func inspectUpdateConfig(bundle: Bundle, environment: [String: String]) -> UpdateConfig {
    #if canImport(Sparkle)
    let sparkleLinked = true
    #else
    let sparkleLinked = false
    #endif
    let bundled = bundle.bundleURL.pathExtension == "app"
    let rawFeed = bundle.object(forInfoDictionaryKey: "SUFeedURL") as? String
    let feedURL = rawFeed.flatMap {
        let trimmed = $0.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }
    let rawKey = (bundle.object(forInfoDictionaryKey: "SUPublicEDKey") as? String)?
        .trimmingCharacters(in: .whitespacesAndNewlines)
    let hasPublicKey = !(rawKey ?? "").isEmpty
    let rawOff = environment["LAWNOTES_NO_UPDATE"]
    let environmentOff = rawOff.map { !$0.isEmpty && $0 != "0" } ?? false
    let canStart = sparkleLinked && bundled && hasPublicKey && feedURL != nil && !environmentOff
    return UpdateConfig(
        sparkleLinked: sparkleLinked,
        bundled: bundled,
        feedURL: feedURL,
        hasPublicKey: hasPublicKey,
        environmentOff: environmentOff,
        canStart: canStart
    )
}

@MainActor
final class UpdateController: NSObject, NSMenuItemValidation {
    private let config: UpdateConfig
    private(set) var available: String?
    var onChange: (String?) -> Void = { _ in }

    #if canImport(Sparkle)
    private var updaterController: SPUStandardUpdaterController?
    #endif

    private let checkItem = NSMenuItem(title: "Check for Updates…", action: nil, keyEquivalent: "")
    private let installItem = NSMenuItem(title: "Install Update…", action: nil, keyEquivalent: "")
    private let autoItem = NSMenuItem(title: "Check for Updates Automatically", action: nil, keyEquivalent: "")

    init(environment: [String: String]) {
        self.config = inspectUpdateConfig(bundle: .main, environment: environment)
        super.init()
        for (item, action) in [(checkItem, #selector(checkForUpdates(_:))),
                               (installItem, #selector(checkForUpdates(_:))),
                               (autoItem, #selector(toggleAutomatic(_:)))] {
            item.action = action
            item.target = self
        }
        refreshItems()
    }

    func addMenuItems(to menu: NSMenu) {
        for item in [checkItem, installItem, autoItem] { menu.addItem(item) }
    }

    /// Start Sparkle only when running inside the signed .app bundle with feed and key configured.
    func start() {
        #if canImport(Sparkle)
        guard updaterController == nil,
              config.sparkleLinked, config.bundled, config.hasPublicKey, config.feedURL != nil else { return }
        updaterController = SPUStandardUpdaterController(
            startingUpdater: !config.environmentOff,
            updaterDelegate: self,
            userDriverDelegate: nil
        )
        #endif
    }

    private func setAvailable(_ version: String?) {
        available = version
        refreshItems()
        onChange(version)
    }

    private func refreshItems() {
        installItem.title = available.map { "Install Law Notes \($0)…" } ?? "Install Update…"
        installItem.isHidden = available == nil
    }

    @objc func checkForUpdates(_ sender: Any?) {
        #if canImport(Sparkle)
        updaterController?.checkForUpdates(sender)
        #endif
    }

    @objc func toggleAutomatic(_ sender: Any?) {
        #if canImport(Sparkle)
        guard let updater = updaterController?.updater else { return }
        updater.automaticallyChecksForUpdates.toggle()
        #endif
    }

    /// The pill's right-click menu.
    func pillMenu() -> NSMenu {
        let menu = NSMenu()
        let installTitle = available.map { "Install Law Notes \($0)…" } ?? "Install Update…"
        for (title, action) in [(installTitle, #selector(checkForUpdates(_:))),
                               ("Check for Updates…", #selector(checkForUpdates(_:)))] {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: "")
            item.target = self
            menu.addItem(item)
        }
        return menu
    }

    func validateMenuItem(_ item: NSMenuItem) -> Bool {
        #if canImport(Sparkle)
        guard let updater = updaterController?.updater, !config.environmentOff else {
            if item.action == #selector(toggleAutomatic(_:)) { item.state = .off }
            return false
        }
        switch item.action {
        case #selector(checkForUpdates(_:)):
            return updater.canCheckForUpdates
        case #selector(toggleAutomatic(_:)):
            item.state = updater.automaticallyChecksForUpdates ? .on : .off
            return true
        default:
            return true
        }
        #else
        if item.action == #selector(toggleAutomatic(_:)) { item.state = .off }
        return false
        #endif
    }
}

#if canImport(Sparkle)
extension UpdateController: SPUUpdaterDelegate {
    func updater(_ updater: SPUUpdater, mayPerform updateCheck: SPUUpdateCheck) throws {
        if config.environmentOff {
            throw NSError(
                domain: "li.muratka.lawnotes.mac",
                code: 1,
                userInfo: [NSLocalizedDescriptionKey: "Updates are disabled by LAWNOTES_NO_UPDATE."]
            )
        }
    }

    func updater(_ updater: SPUUpdater, didFindValidUpdate item: SUAppcastItem) {
        setAvailable(item.displayVersionString)
    }

    func updaterDidNotFindUpdate(_ updater: SPUUpdater) {
        setAvailable(nil)
    }
}
#endif

/// The small "1.8.0 available" pill. Clicking opens Sparkle's update sheet; right-click offers the update menu.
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
        toolTip = "Law Notes \(version) is available. Click to install the update."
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

// MARK: - Headless command (never touches the network or the window server)

func updateConfigCommand() {
    let config = inspectUpdateConfig(bundle: .main, environment: ProcessInfo.processInfo.environment)
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    let data = (try? encoder.encode(config)) ?? Data("null".utf8)
    print(String(decoding: data, as: UTF8.self))
}
