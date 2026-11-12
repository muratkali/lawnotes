// The window's frame: a title strip that holds the traffic lights, the sidebar button, the note tabs and a few
// icons; a darker surround; and the editor in a rounded card with a thin border. System controls and SF Symbols only.
import AppKit
import Foundation

extension NSColor {
    convenience init(rgb: UInt32, alpha: CGFloat = 1) {
        self.init(srgbRed: CGFloat((rgb >> 16) & 0xff) / 255, green: CGFloat((rgb >> 8) & 0xff) / 255,
                  blue: CGFloat(rgb & 0xff) / 255, alpha: alpha)
    }
}

/// The first symbol this macOS has (names differ between SF Symbols releases), or nil.
func symbolImage(_ names: [String], _ description: String) -> NSImage? {
    for name in names {
        if let image = NSImage(systemSymbolName: name, accessibilityDescription: description) { return image }
    }
    return nil
}

// MARK: - Icon button

@MainActor
final class StripButton: NSButton {
    override var acceptsFirstResponder: Bool { false }
    override var mouseDownCanMoveWindow: Bool { false }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    convenience init(symbols: [String], fallback: String, tip: String) {
        self.init(frame: NSRect(x: 0, y: 0, width: 28, height: 24))
        isBordered = false
        bezelStyle = .regularSquare
        toolTip = tip
        setAccessibilityLabel(tip)
        refusesFirstResponder = true
        if let image = symbolImage(symbols, tip)?.withSymbolConfiguration(.init(pointSize: 13, weight: .regular)) {
            self.image = image
            imagePosition = .imageOnly
        } else {
            title = fallback
        }
        contentTintColor = .secondaryLabelColor
    }

    /// An icon that shows a state (the transparent window) is tinted when on.
    func setOn(_ on: Bool) { contentTintColor = on ? .controlAccentColor : .secondaryLabelColor }
}

// MARK: - Tabs

@MainActor
final class TabPill: NSView {
    private(set) var item: TabBook.Item
    var onSelect: (String) -> Void = { _ in }
    var onClose: (String) -> Void = { _ in }
    private let label = NSTextField(labelWithString: "")
    private let close = StripButton(symbols: ["xmark"], fallback: "×", tip: "Close Tab")
    private var hovering = false { didSet { restyle() } }
    private var dark = true

    init(item: TabBook.Item) {
        self.item = item
        super.init(frame: .zero)
        wantsLayer = true
        label.font = .systemFont(ofSize: 12, weight: .medium)
        label.lineBreakMode = .byTruncatingMiddle
        label.stringValue = item.title
        label.toolTip = item.path
        close.image = symbolImage(["xmark"], "Close Tab")?.withSymbolConfiguration(.init(pointSize: 9, weight: .semibold))
        close.target = self
        close.action = #selector(closeClicked)
        close.isHidden = true
        addSubview(label)
        addSubview(close)
        setAccessibilityRole(.button)
        setAccessibilityLabel(item.title)
        restyle()
    }
    required init?(coder: NSCoder) { fatalError("not used") }

    override var acceptsFirstResponder: Bool { false }
    override var mouseDownCanMoveWindow: Bool { false }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    func style(dark: Bool) { self.dark = dark; restyle() }

    private func restyle() {
        let base: NSColor = dark ? .white : .black
        let fill: CGFloat = item.active ? (dark ? 0.16 : 0.10) : (hovering ? (dark ? 0.08 : 0.05) : 0)
        layer?.backgroundColor = base.withAlphaComponent(fill).cgColor
        label.textColor = base.withAlphaComponent(item.active ? 0.95 : 0.6)
        close.contentTintColor = base.withAlphaComponent(0.7)
        close.isHidden = !hovering
    }

    override func layout() {
        super.layout()
        layer?.cornerRadius = bounds.height / 2
        let h = bounds.height
        label.frame = NSRect(x: 12, y: (h - 16) / 2, width: max(0, bounds.width - 12 - 24), height: 16)
        close.frame = NSRect(x: bounds.width - 24, y: (h - 18) / 2, width: 18, height: 18)
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        for a in trackingAreas { removeTrackingArea(a) }
        addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect], owner: self))
    }
    override func mouseEntered(with event: NSEvent) { hovering = true }
    override func mouseExited(with event: NSEvent) { hovering = false }
    override func mouseDown(with event: NSEvent) { onSelect(item.path) }
    @objc private func closeClicked() { onClose(item.path) }
}

/// A horizontal scroll view that also scrolls sideways for an ordinary mouse wheel.
@MainActor
final class SidewaysScrollView: NSScrollView {
    override var acceptsFirstResponder: Bool { false }
    override func scrollWheel(with event: NSEvent) {
        var dx = event.scrollingDeltaX
        if dx == 0 { dx = event.scrollingDeltaY * (event.hasPreciseScrollingDeltas ? 1 : 8) }
        let clip = contentView
        let maxX = max(0, (documentView?.frame.width ?? 0) - clip.bounds.width)
        clip.scroll(to: NSPoint(x: min(max(0, clip.bounds.origin.x - dx), maxX), y: 0))
        reflectScrolledClipView(clip)
    }
}

/// The pills in one rounded container: equal widths that shrink to a minimum, then the strip scrolls sideways.
@MainActor
final class TabsBar: NSView {
    static let minWidth: CGFloat = 84, maxWidth: CGFloat = 180
    private let gap: CGFloat = 2, inset: CGFloat = 3
    private let scroll = SidewaysScrollView()
    private let document = NSView()
    private var pills: [TabPill] = []
    private var items: [TabBook.Item] = []
    private var dark = true
    var onSelect: (String) -> Void = { _ in }
    var onClose: (String) -> Void = { _ in }

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        scroll.drawsBackground = false
        scroll.hasHorizontalScroller = false
        scroll.hasVerticalScroller = false
        scroll.horizontalScrollElasticity = .none
        scroll.verticalScrollElasticity = .none
        scroll.documentView = document
        addSubview(scroll)
        restyle()
    }
    required init?(coder: NSCoder) { fatalError("not used") }

    override var acceptsFirstResponder: Bool { false }
    override var mouseDownCanMoveWindow: Bool { false }

    /// The width this many tabs want when there is room.
    static func desiredWidth(count: Int) -> CGFloat {
        count == 0 ? 0 : CGFloat(count) * maxWidth + CGFloat(count - 1) * 2 + 6
    }

    func style(dark: Bool) {
        self.dark = dark
        restyle()
        pills.forEach { $0.style(dark: dark) }
    }

    private func restyle() {
        layer?.backgroundColor = (dark ? NSColor.white : NSColor.black).withAlphaComponent(dark ? 0.07 : 0.06).cgColor
    }

    func set(items new: [TabBook.Item]) {
        guard new != items else { return }
        items = new
        pills.forEach { $0.removeFromSuperview() }
        pills = new.map { item in
            let p = TabPill(item: item)
            p.style(dark: dark)
            p.onSelect = { [weak self] in self?.onSelect($0) }
            p.onClose = { [weak self] in self?.onClose($0) }
            document.addSubview(p)
            return p
        }
        needsLayout = true
    }

    override func layout() {
        super.layout()
        layer?.cornerRadius = bounds.height / 2
        scroll.frame = bounds
        let n = pills.count
        guard n > 0 else { return }
        let room = bounds.width - 2 * inset - CGFloat(n - 1) * gap
        let width = min(Self.maxWidth, max(Self.minWidth, room / CGFloat(n)))
        let total = CGFloat(n) * width + CGFloat(n - 1) * gap + 2 * inset
        document.frame = NSRect(x: 0, y: 0, width: max(bounds.width, total), height: bounds.height)
        let pillHeight = max(0, bounds.height - 2 * inset)
        for (i, p) in pills.enumerated() {
            p.frame = NSRect(x: inset + CGFloat(i) * (width + gap), y: inset, width: width, height: pillHeight)
        }
        if let active = pills.first(where: { $0.item.active }) { document.scrollToVisible(active.frame.insetBy(dx: -inset, dy: 0)) }
    }
}

// MARK: - The strip

@MainActor
final class TitleStrip: NSView {
    private let sidebarButton = StripButton(symbols: ["sidebar.left"], fallback: "▌", tip: "Show or Hide Sidebar")
    private let newButton = StripButton(symbols: ["square.and.pencil"], fallback: "+", tip: "New Note")
    private let splitButton = StripButton(symbols: ["rectangle.split.2x1", "square.split.2x1"], fallback: "◫", tip: "Split Side by Side")
    private let glassButton = StripButton(symbols: ["circle.lefthalf.filled", "circle.lefthalf.fill", "drop"], fallback: "◐", tip: "Transparent Window")
    private let beta = NSTextField(labelWithString: "beta")
    let tabs = TabsBar(frame: .zero)
    let updatePill = UpdatePill()

    /// Space kept clear for the traffic lights.
    var leftInset: CGFloat = 78 { didSet { needsLayout = true } }
    var returnFocus: () -> Void = {}
    var onToggleSidebar: () -> Void = {}
    var onNewNote: () -> Void = {}
    var onSplit: () -> Void = {}
    var onTransparent: () -> Void = {}
    var onSelectTab: (String) -> Void = { _ in }
    var onCloseTab: (String) -> Void = { _ in }
    var onUpdate: () -> Void = {}
    private var tabCount = 0

    override init(frame: NSRect) {
        super.init(frame: frame)
        beta.font = .systemFont(ofSize: 10, weight: .medium)
        beta.textColor = .tertiaryLabelColor
        beta.toolTip = "Law Notes is in beta"
        for (button, action) in [(sidebarButton, #selector(sidebarClicked)), (newButton, #selector(newClicked)),
                                 (splitButton, #selector(splitClicked)), (glassButton, #selector(glassClicked))] {
            button.target = self
            button.action = action
            addSubview(button)
        }
        addSubview(tabs)
        addSubview(beta)
        addSubview(updatePill)
        updatePill.target = self
        updatePill.action = #selector(updateClicked)
        tabs.onSelect = { [weak self] path in self?.onSelectTab(path); self?.returnFocus() }
        tabs.onClose = { [weak self] path in self?.onCloseTab(path); self?.returnFocus() }
    }
    required init?(coder: NSCoder) { fatalError("not used") }

    override var acceptsFirstResponder: Bool { false }

    func setTabs(_ items: [TabBook.Item]) {
        tabCount = items.count
        tabs.set(items: items)
        tabs.isHidden = items.isEmpty
        needsLayout = true
    }

    func style(dark: Bool) {
        appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
        tabs.style(dark: dark)
    }

    func setTransparent(on: Bool, available: Bool) {
        glassButton.setOn(on)
        glassButton.isEnabled = available
        glassButton.toolTip = on ? "Transparent Window: on" : "Transparent Window"
    }

    override func layout() {
        super.layout()
        let h = bounds.height, w = bounds.width
        func centred(_ v: NSView, x: CGFloat, width: CGFloat, height: CGFloat) {
            v.frame = NSRect(x: x, y: ((h - height) / 2).rounded(), width: width, height: height)
        }
        var x = leftInset
        centred(sidebarButton, x: x, width: 28, height: 24)
        x += 28 + 8
        var right = w - 10
        for b in [glassButton, splitButton, newButton] {
            right -= 28
            centred(b, x: right, width: 28, height: 24)
        }
        beta.sizeToFit()
        right -= 8 + beta.frame.width
        centred(beta, x: right, width: beta.frame.width, height: beta.frame.height)
        right -= 10
        if !updatePill.isHidden {
            let pillWidth = updatePill.intrinsicContentSize.width
            right -= pillWidth
            centred(updatePill, x: right, width: pillWidth, height: 20)
            right -= 10
        }
        let room = max(0, right - x)
        let width = min(room, TabsBar.desiredWidth(count: tabCount))
        centred(tabs, x: x, width: width, height: min(h - 6, 26))
    }

    // Empty parts of the strip move the window, and a double-click does what the system's title bar does.
    override var mouseDownCanMoveWindow: Bool { false }
    override func mouseDown(with event: NSEvent) {
        guard let window else { return }
        if event.clickCount == 2 {
            switch UserDefaults.standard.string(forKey: "AppleActionOnDoubleClick") {
            case "Minimize": window.miniaturize(nil)
            case "None": break
            default: window.zoom(nil)
            }
            return
        }
        window.performDrag(with: event)
    }

    @objc private func sidebarClicked() { onToggleSidebar(); returnFocus() }
    @objc private func newClicked() { onNewNote(); returnFocus() }
    @objc private func splitClicked() { onSplit(); returnFocus() }
    @objc private func glassClicked() { onTransparent(); returnFocus() }
    @objc private func updateClicked() { onUpdate(); returnFocus() }

    func setUpdate(version: String?) {
        updatePill.show(version: version)
        needsLayout = true
    }
}

// MARK: - Surround and card

/// The surround's colour over the whole window, with a hole where the card is, so a see-through window shows the
/// blur through the card once (not under the surround's tint as well).
@MainActor
final class SurroundView: NSView {
    private let mask = CAShapeLayer()
    var radius: CGFloat = 10
    var hole: NSRect? { didSet { if hole != oldValue { updateMask() } } }

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        mask.fillRule = .evenOdd
        layer?.mask = mask
    }
    required init?(coder: NSCoder) { fatalError("not used") }

    override var acceptsFirstResponder: Bool { false }
    override func hitTest(_ point: NSPoint) -> NSView? { nil }

    func setColour(rgb: UInt32, opacity: Double) {
        layer?.backgroundColor = NSColor(rgb: rgb, alpha: CGFloat(opacity)).cgColor
    }

    override func layout() {
        super.layout()
        updateMask()
    }

    private func updateMask() {
        mask.frame = bounds
        let path = CGMutablePath()
        path.addRect(bounds)
        if let hole { path.addRoundedRect(in: hole, cornerWidth: radius, cornerHeight: radius) }
        mask.path = path
    }
}

/// Holds the rounded card; the card holds the terminal.
@MainActor
final class CardHost: NSView {
    static let radius: CGFloat = 10
    let card = NSView()
    /// Told whenever the card moves or resizes, so the surround can cut its hole.
    var onMove: () -> Void = {}

    override init(frame: NSRect) {
        super.init(frame: frame)
        card.wantsLayer = true
        card.layer?.cornerRadius = Self.radius
        card.layer?.cornerCurve = .continuous
        card.layer?.masksToBounds = true
        card.layer?.borderWidth = 0.5
        addSubview(card)
    }
    required init?(coder: NSCoder) { fatalError("not used") }

    override var isFlipped: Bool { true }
    override var acceptsFirstResponder: Bool { false }

    func setBorder(rgb: UInt32) { card.layer?.borderColor = NSColor(rgb: rgb).cgColor }

    private func placeCard() {
        card.frame = NSRect(x: 6, y: 2, width: max(0, bounds.width - 6 - 10), height: max(0, bounds.height - 2 - 10))
        onMove()
    }
    override func layout() { super.layout(); placeCard() }
    override func setFrameOrigin(_ newOrigin: NSPoint) { super.setFrameOrigin(newOrigin); onMove() }
    override func setFrameSize(_ newSize: NSSize) { super.setFrameSize(newSize); placeCard() }
}

/// The split view without its divider line: sidebar and card sit on one surround.
@MainActor
final class QuietSplitView: NSSplitView {
    override var dividerColor: NSColor { .clear }
    override var acceptsFirstResponder: Bool { false }
}

/// Everything in the window: the blur, the surround, the strip across the top and the body (sidebar and card) under it.
@MainActor
final class ChromeView: NSView {
    let effect = NSVisualEffectView()
    let surround = SurroundView(frame: .zero)
    let strip = TitleStrip(frame: .zero)
    let body: NSView
    /// The height of the system title bar, which the strip fills, so the traffic lights sit in it.
    var stripHeight: CGFloat = 28 { didSet { if stripHeight != oldValue { needsLayout = true } } }

    init(body: NSView) {
        self.body = body
        super.init(frame: .zero)
        effect.material = .underWindowBackground
        effect.blendingMode = .behindWindow
        effect.state = .active
        addSubview(effect)
        addSubview(surround)
        addSubview(body)
        addSubview(strip)
    }
    required init?(coder: NSCoder) { fatalError("not used") }

    override var isFlipped: Bool { true }
    override var acceptsFirstResponder: Bool { false }

    override func layout() {
        super.layout()
        effect.frame = bounds
        surround.frame = bounds
        strip.frame = NSRect(x: 0, y: 0, width: bounds.width, height: stripHeight)
        body.frame = NSRect(x: 0, y: stripHeight, width: bounds.width, height: max(0, bounds.height - stripHeight))
    }
}
