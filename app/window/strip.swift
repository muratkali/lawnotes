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
    var onPin: (String) -> Void = { _ in }
    var onDuplicate: (String) -> Void = { _ in }
    var onCloseOthers: (String) -> Void = { _ in }
    var onCopyWikilink: (String) -> Void = { _ in }
    var onReveal: (String) -> Void = { _ in }
    var onDragFinish: (String, CGFloat) -> Void = { _, _ in }

    private let pinIcon = NSImageView()
    private let dirtyDot = NSTextField(labelWithString: "●")
    private let label = NSTextField(labelWithString: "")
    private let splitBadge = NSTextField(labelWithString: "")
    private let examBadge = NSTextField(labelWithString: "")
    private let oscolaDot = NSView()
    private let close = StripButton(symbols: ["xmark"], fallback: "×", tip: "Close Tab")
    private var hovering = false { didSet { if oldValue != hovering { restyle(); needsLayout = true; scheduleHoverPreview() } } }
    private var dark = true
    private var hoverTask: Task<Void, Never>?
    private var popover: NSPopover?
    private var dragStart: NSPoint?
    private var dragging = false

    private var actionTarget: String { item.id.isEmpty ? item.path : item.id }

    init(item: TabBook.Item) {
        self.item = item
        super.init(frame: .zero)
        wantsLayer = true
        pinIcon.image = symbolImage(["pin.fill"], "Pinned")?.withSymbolConfiguration(.init(pointSize: 9, weight: .semibold))
        pinIcon.imageScaling = .scaleProportionallyDown
        dirtyDot.font = .systemFont(ofSize: 8, weight: .bold)
        label.font = .systemFont(ofSize: 12, weight: .medium)
        label.lineBreakMode = .byTruncatingMiddle
        splitBadge.font = .monospacedDigitSystemFont(ofSize: 9.5, weight: .medium)
        examBadge.font = .monospacedDigitSystemFont(ofSize: 9.5, weight: .semibold)
        examBadge.alignment = .center
        examBadge.wantsLayer = true
        oscolaDot.wantsLayer = true
        oscolaDot.layer?.backgroundColor = NSColor.systemOrange.cgColor
        close.image = symbolImage(["xmark"], "Close Tab")?.withSymbolConfiguration(.init(pointSize: 9, weight: .semibold))
        close.target = self
        close.action = #selector(closeClicked)
        for v: NSView in [pinIcon, dirtyDot, label, splitBadge, examBadge, oscolaDot, close] { addSubview(v) }
        setAccessibilityRole(.button)
        update(item: item)
    }
    required init?(coder: NSCoder) { fatalError("not used") }

    override var acceptsFirstResponder: Bool { false }
    override var mouseDownCanMoveWindow: Bool { false }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    func update(item new: TabBook.Item) {
        item = new
        label.stringValue = item.title
        label.toolTip = item.path
        setAccessibilityLabel(item.title)
        pinIcon.isHidden = !item.pinned
        dirtyDot.isHidden = !item.dirty
        splitBadge.stringValue = "\(item.paneCount)⊞"
        splitBadge.isHidden = item.paneCount <= 1
        examBadge.stringValue = item.examLeft
        examBadge.isHidden = item.examLeft.isEmpty
        oscolaDot.isHidden = item.oscolaCount <= 0
        restyle()
        needsLayout = true
    }

    func style(dark: Bool) { self.dark = dark; restyle() }

    private func restyle() {
        let base: NSColor = dark ? .white : .black
        let fill: CGFloat = item.active ? (dark ? 0.16 : 0.10) : (hovering ? (dark ? 0.08 : 0.05) : 0)
        layer?.backgroundColor = base.withAlphaComponent(fill).cgColor
        alphaValue = dragging ? 0.72 : (item.id.isEmpty && !item.active ? 0.78 : 1.0)
        let fgAlpha: CGFloat = item.active ? 0.95 : 0.62
        label.textColor = base.withAlphaComponent(fgAlpha)
        pinIcon.contentTintColor = base.withAlphaComponent(item.active ? 0.8 : 0.55)
        dirtyDot.textColor = NSColor.systemOrange
        splitBadge.textColor = base.withAlphaComponent(0.65)
        examBadge.textColor = dark ? NSColor.systemYellow : NSColor.systemOrange
        examBadge.layer?.backgroundColor = (dark ? NSColor.systemYellow : NSColor.systemOrange).withAlphaComponent(0.16).cgColor
        close.contentTintColor = base.withAlphaComponent(0.7)
        close.isHidden = !hovering
    }

    override func layout() {
        super.layout()
        let h = bounds.height
        layer?.cornerRadius = h / 2
        examBadge.layer?.cornerRadius = 6
        oscolaDot.layer?.cornerRadius = 2.5

        var lx: CGFloat = 9
        if !pinIcon.isHidden {
            pinIcon.frame = NSRect(x: lx, y: (h - 11) / 2, width: 11, height: 11)
            lx += 13
        }
        if !dirtyDot.isHidden {
            dirtyDot.frame = NSRect(x: lx, y: (h - 11) / 2, width: 9, height: 11)
            lx += 10
        }

        var rx = bounds.width - 8
        close.frame = NSRect(x: bounds.width - 23, y: (h - 18) / 2, width: 18, height: 18)
        if !close.isHidden {
            rx = bounds.width - 24
        }
        // Badges never reach into the pin and dirty dot: when space runs out, drop split, then OSCOLA, then exam.
        let ew = min(38, max(24, examBadge.intrinsicContentSize.width + 8))
        let sw = max(16, splitBadge.intrinsicContentSize.width)
        var showOscola = item.oscolaCount > 0
        var showExam = !item.examLeft.isEmpty
        var showSplit = item.paneCount > 1
        var need: CGFloat { (showOscola ? 9 : 0) + (showExam ? ew + 4 : 0) + (showSplit ? sw + 4 : 0) }
        if showSplit && rx - need < lx { showSplit = false }
        if showOscola && rx - need < lx { showOscola = false }
        if showExam && rx - need < lx { showExam = false }
        if oscolaDot.isHidden == showOscola { oscolaDot.isHidden = !showOscola }
        if examBadge.isHidden == showExam { examBadge.isHidden = !showExam }
        if splitBadge.isHidden == showSplit { splitBadge.isHidden = !showSplit }
        if showOscola {
            oscolaDot.frame = NSRect(x: rx - 6, y: (h - 5) / 2, width: 5, height: 5)
            rx -= 9
        }
        if showExam {
            examBadge.frame = NSRect(x: rx - ew, y: (h - 14) / 2, width: ew, height: 14)
            rx -= ew + 4
        }
        if showSplit {
            splitBadge.frame = NSRect(x: rx - sw, y: (h - 14) / 2, width: sw, height: 14)
            rx -= sw + 4
        }
        label.frame = NSRect(x: lx, y: (h - 16) / 2, width: max(0, rx - lx), height: 16)
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        for a in trackingAreas { removeTrackingArea(a) }
        addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect], owner: self))
    }

    private func scheduleHoverPreview() {
        hoverTask?.cancel()
        hoverTask = nil
        if !hovering {
            closePopover()
            return
        }
        guard !item.preview.isEmpty else { return }
        hoverTask = Task { @MainActor [weak self] in
            await pause(milliseconds: 350)
            guard !Task.isCancelled, let self, self.hovering, !self.dragging else { return }
            self.showPreviewPopover()
        }
    }

    private func showPreviewPopover() {
        guard popover == nil, window != nil, !item.preview.isEmpty else { return }
        let vc = NSViewController()
        let root = NSView(frame: NSRect(x: 0, y: 0, width: 280, height: 10))
        let head = NSTextField(labelWithString: item.title)
        head.font = .systemFont(ofSize: 11.5, weight: .semibold)
        head.lineBreakMode = .byTruncatingMiddle
        let body = NSTextField(wrappingLabelWithString: item.preview)
        body.font = .systemFont(ofSize: 11)
        body.textColor = .secondaryLabelColor
        body.maximumNumberOfLines = 4
        head.translatesAutoresizingMaskIntoConstraints = false
        body.translatesAutoresizingMaskIntoConstraints = false
        root.addSubview(head)
        root.addSubview(body)
        NSLayoutConstraint.activate([
            root.widthAnchor.constraint(equalToConstant: 280),
            head.topAnchor.constraint(equalTo: root.topAnchor, constant: 10),
            head.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 12),
            head.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -12),
            body.topAnchor.constraint(equalTo: head.bottomAnchor, constant: 4),
            body.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 12),
            body.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -12),
            body.bottomAnchor.constraint(equalTo: root.bottomAnchor, constant: -10),
        ])
        vc.view = root
        let p = NSPopover()
        p.contentViewController = vc
        p.behavior = .transient
        p.show(relativeTo: bounds, of: self, preferredEdge: .minY)
        popover = p
    }

    private func closePopover() {
        popover?.performClose(nil)
        popover = nil
    }

    override func mouseEntered(with event: NSEvent) { hovering = true }
    override func mouseExited(with event: NSEvent) { hovering = false }

    override func mouseDown(with event: NSEvent) {
        closePopover()
        dragStart = convert(event.locationInWindow, from: nil)
        dragging = false
    }

    override func mouseDragged(with event: NSEvent) {
        guard let start = dragStart else { return }
        let cur = convert(event.locationInWindow, from: nil)
        if !dragging && abs(cur.x - start.x) >= 8 {
            dragging = true
            restyle()
        }
    }

    override func mouseUp(with event: NSEvent) {
        let wasDragging = dragging
        dragStart = nil
        dragging = false
        restyle()
        if wasDragging {
            onDragFinish(item.pillKey, event.locationInWindow.x)
        } else if bounds.contains(convert(event.locationInWindow, from: nil)) {
            onSelect(actionTarget)
        }
    }

    override func menu(for event: NSEvent) -> NSMenu? {
        closePopover()
        let m = NSMenu()
        let entries: [(String, Selector)] = [
            (item.pinned ? "Unpin Tab" : "Pin Tab", #selector(pinClicked)),
            ("Duplicate Tab", #selector(duplicateClicked)),
            ("-", #selector(pinClicked)),
            ("Close Tab", #selector(closeClicked)),
            ("Close Other Tabs", #selector(closeOthersClicked)),
            ("-", #selector(pinClicked)),
            ("Copy [[Wikilink]]", #selector(copyWikilinkClicked)),
            ("Show in Finder", #selector(revealClicked)),
        ]
        for (title, sel) in entries {
            if title == "-" { m.addItem(.separator()); continue }
            let mi = NSMenuItem(title: title, action: sel, keyEquivalent: "")
            mi.target = self
            m.addItem(mi)
        }
        return m
    }

    @objc private func pinClicked() { closePopover(); onPin(actionTarget) }
    @objc private func duplicateClicked() { closePopover(); onDuplicate(actionTarget) }
    @objc private func closeClicked() { closePopover(); onClose(actionTarget) }
    @objc private func closeOthersClicked() { closePopover(); onCloseOthers(actionTarget) }
    @objc private func copyWikilinkClicked() { onCopyWikilink(item.path) }
    @objc private func revealClicked() { onReveal(item.path) }

    func dismissPopover() { closePopover() }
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
    private let pinDivider = NSView()
    private var pillByKey: [String: TabPill] = [:]
    private var pills: [TabPill] = []
    private var items: [TabBook.Item] = []
    private var dark = true
    var onSelect: (String) -> Void = { _ in }
    var onClose: (String) -> Void = { _ in }
    var onPin: (String) -> Void = { _ in }
    var onDuplicate: (String) -> Void = { _ in }
    var onCloseOthers: (String) -> Void = { _ in }
    var onReorder: (String, Int) -> Void = { _, _ in }
    var onCopyWikilink: (String) -> Void = { _ in }
    var onReveal: (String) -> Void = { _ in }

    override init(frame: NSRect) {
        super.init(frame: frame)
        wantsLayer = true
        scroll.drawsBackground = false
        scroll.hasHorizontalScroller = false
        scroll.hasVerticalScroller = false
        scroll.horizontalScrollElasticity = .none
        scroll.verticalScrollElasticity = .none
        scroll.documentView = document
        pinDivider.wantsLayer = true
        pinDivider.isHidden = true
        document.addSubview(pinDivider)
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
        let base: NSColor = dark ? .white : .black
        layer?.backgroundColor = base.withAlphaComponent(dark ? 0.07 : 0.06).cgColor
        pinDivider.layer?.backgroundColor = base.withAlphaComponent(0.18).cgColor
    }

    func set(items new: [TabBook.Item]) {
        guard new != items else { return }
        items = new
        let keepKeys = Set(new.map(\.pillKey))
        for (k, pill) in pillByKey where !keepKeys.contains(k) {
            pill.dismissPopover()
            pill.removeFromSuperview()
            pillByKey.removeValue(forKey: k)
        }
        pills = new.map { item in
            if let existing = pillByKey[item.pillKey] {
                existing.update(item: item)
                return existing
            }
            let p = TabPill(item: item)
            p.style(dark: dark)
            p.onSelect = { [weak self] in self?.onSelect($0) }
            p.onClose = { [weak self] in self?.onClose($0) }
            p.onPin = { [weak self] in self?.onPin($0) }
            p.onDuplicate = { [weak self] in self?.onDuplicate($0) }
            p.onCloseOthers = { [weak self] in self?.onCloseOthers($0) }
            p.onCopyWikilink = { [weak self] in self?.onCopyWikilink($0) }
            p.onReveal = { [weak self] in self?.onReveal($0) }
            p.onDragFinish = { [weak self] key, windowX in self?.finishDrag(key: key, windowX: windowX) }
            pillByKey[item.pillKey] = p
            document.addSubview(p)
            return p
        }
        needsLayout = true
    }

    nonisolated static func dropDestination(src: Int, midXs: [Double], dropX: Double) -> Int {
        guard !midXs.isEmpty, src >= 0, src < midXs.count else { return src }
        var dest = midXs.count
        for (i, midX) in midXs.enumerated() where dropX < midX {
            dest = i
            break
        }
        if dest > src { dest -= 1 }
        return dest
    }

    private func finishDrag(key: String, windowX: CGFloat) {
        guard let src = pills.firstIndex(where: { $0.item.pillKey == key }) else { return }
        let docX = document.convert(NSPoint(x: windowX, y: 0), from: nil).x
        let dest = Self.dropDestination(src: src, midXs: pills.map { Double($0.frame.midX) }, dropX: Double(docX))
        if dest != src {
            let item = items[src]
            onReorder(item.id.isEmpty ? item.path : item.id, dest)
        }
    }

    override func layout() {
        super.layout()
        layer?.cornerRadius = bounds.height / 2
        scroll.frame = bounds
        let n = pills.count
        guard n > 0 else { pinDivider.isHidden = true; return }
        let pinCount = items.filter(\.pinned).count
        let hasSplit = pinCount > 0 && pinCount < n
        let divExtra: CGFloat = hasSplit ? 7 : 0
        let room = bounds.width - 2 * inset - CGFloat(n - 1) * gap - divExtra
        let width = min(Self.maxWidth, max(Self.minWidth, room / CGFloat(n)))
        let total = CGFloat(n) * width + CGFloat(n - 1) * gap + divExtra + 2 * inset
        document.frame = NSRect(x: 0, y: 0, width: max(bounds.width, total), height: bounds.height)
        let pillHeight = max(0, bounds.height - 2 * inset)
        var x = inset
        pinDivider.isHidden = !hasSplit
        for (i, p) in pills.enumerated() {
            if hasSplit && i == pinCount {
                pinDivider.frame = NSRect(x: x + 2, y: inset + 4, width: 1, height: max(0, pillHeight - 8))
                x += divExtra
            }
            p.frame = NSRect(x: x, y: inset, width: width, height: pillHeight)
            x += width + gap
        }
        if let active = pills.first(where: { $0.item.active }) { document.scrollToVisible(active.frame.insetBy(dx: -inset, dy: 0)) }
    }
}

// MARK: - The strip

@MainActor
final class TitleStrip: NSView {
    private let sidebarButton = StripButton(symbols: ["sidebar.left"], fallback: "▌", tip: "Show or Hide Sidebar")
    private let addTabButton = StripButton(symbols: ["plus"], fallback: "+", tip: "New Tab")
    private let newButton = StripButton(symbols: ["square.and.pencil"], fallback: "+", tip: "New Note")
    private let splitButton = StripButton(symbols: ["rectangle.split.2x1", "square.split.2x1"], fallback: "◫", tip: "Split Side by Side")
    let tabs = TabsBar(frame: .zero)
    let updatePill = UpdatePill()

    /// Space kept clear for the traffic lights.
    var leftInset: CGFloat = 78 { didSet { needsLayout = true } }
    var returnFocus: () -> Void = {}
    var onToggleSidebar: () -> Void = {}
    var onNewTab: () -> Void = {}
    var onNewNote: () -> Void = {}
    var onSplit: () -> Void = {}
    var onSelectTab: (String) -> Void = { _ in }
    var onCloseTab: (String) -> Void = { _ in }
    var onPinTab: (String) -> Void = { _ in }
    var onDuplicateTab: (String) -> Void = { _ in }
    var onCloseOtherTabs: (String) -> Void = { _ in }
    var onReorderTab: (String, Int) -> Void = { _, _ in }
    var onCopyTabWikilink: (String) -> Void = { _ in }
    var onRevealTab: (String) -> Void = { _ in }
    var onUpdate: () -> Void = {}
    private var tabCount = 0

    override init(frame: NSRect) {
        super.init(frame: frame)
        for (button, action) in [(sidebarButton, #selector(sidebarClicked)), (addTabButton, #selector(addTabClicked)),
                                 (newButton, #selector(newClicked)), (splitButton, #selector(splitClicked))] {
            button.target = self
            button.action = action
            addSubview(button)
        }
        addSubview(tabs)
        addSubview(updatePill)
        updatePill.target = self
        updatePill.action = #selector(updateClicked)
        tabs.onSelect = { [weak self] target in self?.onSelectTab(target); self?.returnFocus() }
        tabs.onClose = { [weak self] target in self?.onCloseTab(target); self?.returnFocus() }
        tabs.onPin = { [weak self] target in self?.onPinTab(target); self?.returnFocus() }
        tabs.onDuplicate = { [weak self] target in self?.onDuplicateTab(target); self?.returnFocus() }
        tabs.onCloseOthers = { [weak self] target in self?.onCloseOtherTabs(target); self?.returnFocus() }
        tabs.onReorder = { [weak self] target, idx in self?.onReorderTab(target, idx); self?.returnFocus() }
        tabs.onCopyWikilink = { [weak self] path in self?.onCopyTabWikilink(path); self?.returnFocus() }
        tabs.onReveal = { [weak self] path in self?.onRevealTab(path); self?.returnFocus() }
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
        for b in [splitButton, newButton] {
            right -= 28
            centred(b, x: right, width: 28, height: 24)
        }
        right -= 10
        if !updatePill.isHidden {
            let pillWidth = updatePill.intrinsicContentSize.width
            right -= pillWidth
            centred(updatePill, x: right, width: pillWidth, height: 20)
            right -= 10
        }
        let addWidth: CGFloat = 24
        let room = max(0, right - x - addWidth - 4)
        let width = min(room, TabsBar.desiredWidth(count: tabCount))
        centred(tabs, x: x, width: width, height: min(h - 6, 26))
        let addX = tabs.isHidden ? x : x + width + 4
        centred(addTabButton, x: addX, width: addWidth, height: 24)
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
    @objc private func addTabClicked() { onNewTab(); returnFocus() }
    @objc private func newClicked() { onNewNote(); returnFocus() }
    @objc private func splitClicked() { onSplit(); returnFocus() }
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
