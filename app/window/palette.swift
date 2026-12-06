// Command Palette (Cmd+Shift+P / Cmd+K): fuzzy action + note index and floating borderless panel.
import AppKit
import Foundation

// MARK: - Pure Index (no AppKit, shared with `--palette`)

struct PaletteAction: Identifiable, Equatable, Codable, Sendable {
    let id: String
    let title: String
    let category: String
    let shortcut: String
    let keywords: String
    let symbol: String

    init(id: String, title: String, category: String, shortcut: String = "", keywords: String = "", symbol: String = "command") {
        self.id = id
        self.title = title
        self.category = category
        self.shortcut = shortcut
        self.keywords = keywords
        self.symbol = symbol
    }
}

enum PaletteIndex {
    private static func normalize(_ s: String) -> String {
        s.lowercased()
            .replacingOccurrences(of: "…", with: "")
            .split(whereSeparator: { $0.isWhitespace })
            .joined(separator: " ")
    }

    private static func isWordBoundary(_ text: String, at index: String.Index) -> Bool {
        if index == text.startIndex { return true }
        let prev = text[text.index(before: index)]
        return !prev.isLetter && !prev.isNumber
    }

    static func score(query: String, action: PaletteAction, recentRank: Int? = nil) -> Int? {
        let q = normalize(query)
        let recencyBonus = recentRank.map { max(0, 250 - $0 * 25) } ?? 0
        if q.isEmpty {
            return 1000 + recencyBonus
        }

        let title = normalize(action.title)
        let category = normalize(action.category)
        let shortcut = normalize(action.shortcut)
        let keywords = normalize(action.keywords)
        let haystack = [title, category, keywords, shortcut].filter { !$0.isEmpty }.joined(separator: " ")
        let words = q.split(separator: " ").map(String.init)

        if words.allSatisfy({ haystack.contains($0) }) {
            var base = 2000
            if title == q { base = 10000 }
            else if title.hasPrefix(q) { base = 8000 }
            else if words.count > 1, words.allSatisfy({ title.contains($0) }) { base = 6500 }
            else if title.contains(q) { base = 5500 }
            else if !keywords.isEmpty && keywords.contains(q) { base = 4000 }
            else if category.hasPrefix(q) { base = 3200 }
            return base + recencyBonus - title.count
        }

        guard words.count == 1, let single = words.first else { return nil }
        // Single-token subsequence match against title (preferring word-start hits).
        var searchStart = title.startIndex
        var gaps = 0
        var boundaries = 0
        for ch in single {
            guard let found = title[searchStart...].firstIndex(of: ch) else { return nil }
            gaps += title.distance(from: searchStart, to: found)
            if isWordBoundary(title, at: found) { boundaries += 1 }
            searchStart = title.index(after: found)
        }
        return 1200 + boundaries * 120 + recencyBonus - gaps * 12 - title.count
    }

    static func rank(query: String, actions: [PaletteAction], recentIds: [String] = []) -> [PaletteAction] {
        var recentMap: [String: Int] = [:]
        for (i, id) in recentIds.enumerated() where recentMap[id] == nil {
            recentMap[id] = i
        }
        let trimmed = normalize(query)
        let scored: [(Int, Int, PaletteAction)] = actions.enumerated().compactMap { idx, action in
            guard let s = score(query: trimmed, action: action, recentRank: recentMap[action.id]) else { return nil }
            return (s, idx, action)
        }
        if trimmed.isEmpty && recentMap.isEmpty {
            return actions
        }
        return scored.sorted { a, b in
            if a.0 != b.0 { return a.0 > b.0 }
            return a.1 < b.1
        }.map(\.2)
    }

    static let defaultCatalogActions: [PaletteAction] = [
        PaletteAction(id: "new-note", title: "New Note…", category: "Notes", shortcut: "⌘N", symbol: "doc.badge.plus"),
        PaletteAction(id: "open-note", title: "Open Note…", category: "Notes", shortcut: "⌘O", symbol: "doc.text"),
        PaletteAction(id: "new-tab", title: "New Tab", category: "Tabs", shortcut: "⌘T", symbol: "plus"),
        PaletteAction(id: "search-all", title: "Search All Notes…", category: "Search", shortcut: "^P", symbol: "magnifyingglass"),
        PaletteAction(id: "case-index", title: "Case Index…", category: "Search", shortcut: "^B", symbol: "book"),
        PaletteAction(id: "outline", title: "Outline (Headings & Cases)…", category: "Search", shortcut: "^L", symbol: "list.bullet.indent"),
        PaletteAction(id: "oscola", title: "Check OSCOLA…", category: "Study", shortcut: "⌥K", keywords: "citation slips", symbol: "checkmark.circle"),
        PaletteAction(id: "todos", title: "Open To-dos…", category: "Study", shortcut: "⌥J", symbol: "checklist"),
        PaletteAction(id: "cards", title: "Revision Cards…", category: "Study", shortcut: "⌥C", keywords: "flashcards active recall", symbol: "rectangle.stack"),
        PaletteAction(id: "exam", title: "Exam / Essay Mode…", category: "Study", shortcut: "⌥X", keywords: "timer word limit", symbol: "clock"),
        PaletteAction(id: "template", title: "Insert Template…", category: "Writing", shortcut: "^T", keywords: "irac brief statute", symbol: "doc.richtext"),
        PaletteAction(id: "links", title: "Links & Backlinks…", category: "Writing", shortcut: "⌥L", symbol: "link"),
        PaletteAction(id: "abbreviations", title: "Abbreviations…", category: "Writing", shortcut: "⌥A", symbol: "textformat.abc"),
        PaletteAction(id: "history", title: "Version History…", category: "Notes", shortcut: "^R", keywords: "git snapshots", symbol: "arrow.counterclockwise"),
        PaletteAction(id: "export", title: "Export Word / PDF…", category: "Notes", shortcut: "⌥E", symbol: "square.and.arrow.up"),
        PaletteAction(id: "themes", title: "Themes…", category: "View", shortcut: "⌥T", symbol: "paintpalette"),
        PaletteAction(id: "split-right", title: "Split Side by Side", category: "Panes", shortcut: "⌥D", symbol: "rectangle.split.2x1"),
        PaletteAction(id: "split-down", title: "Split Top and Bottom", category: "Panes", shortcut: "⌥⇧D", symbol: "rectangle.split.1x2"),
        PaletteAction(id: "toggle-sidebar", title: "Toggle Sidebar", category: "View", shortcut: "⌃⌘S", symbol: "sidebar.leading"),
        PaletteAction(id: "tutorial", title: "Interactive Tutorial", category: "Help", shortcut: "", keywords: "onboarding guide tort", symbol: "questionmark.circle"),
    ]
}

// MARK: - Headless CLI (`--palette`)

func paletteCommand() {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    let input = String(decoding: data, as: UTF8.self)
    var actions = PaletteIndex.defaultCatalogActions
    var recent: [String] = []
    var outLines: [String] = []

    for raw in input.split(separator: "\n", omittingEmptySubsequences: false) {
        let line = String(raw).trimmingCharacters(in: .whitespacesAndNewlines)
        if line.isEmpty { continue }
        if line.hasPrefix("actions:") {
            let payload = String(line.dropFirst("actions:".count))
            if let d = payload.data(using: .utf8),
               let parsed = try? JSONDecoder().decode([PaletteAction].self, from: d) {
                actions = parsed
            }
            continue
        }
        if line.hasPrefix("recent:") {
            recent = line.dropFirst("recent:".count)
                .split(separator: ",")
                .map { String($0).trimmingCharacters(in: .whitespaces) }
                .filter { !$0.isEmpty }
            continue
        }
        let query = line.hasPrefix("query:") ? String(line.dropFirst("query:".count)) : line
        let ranked = PaletteIndex.rank(query: query, actions: actions, recentIds: recent)
        let ids = ranked.map(\.id)
        if let encoded = try? JSONSerialization.data(withJSONObject: ids),
           let s = String(data: encoded, encoding: .utf8) {
            outLines.append(s)
        }
    }
    print(outLines.joined(separator: "\n"))
}

// MARK: - Floating Palette Panel

private final class PalettePanel: NSPanel {
    var onToggle: () -> Void = {}
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }

    override func performKeyEquivalent(with event: NSEvent) -> Bool {
        let mods = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
        let key = event.charactersIgnoringModifiers?.lowercased()
        if (mods == [.command, .shift] && key == "p") || (mods == [.command] && key == "k") {
            onToggle()
            return true
        }
        return super.performKeyEquivalent(with: event)
    }
}

private final class PaletteRowView: NSTableCellView {
    private let iconView = NSImageView()
    private let titleLabel = NSTextField(labelWithString: "")
    private let categoryLabel = NSTextField(labelWithString: "")
    private let shortcutLabel = NSTextField(labelWithString: "")

    override init(frame: NSRect) {
        super.init(frame: frame)
        iconView.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: 13, weight: .medium)
        iconView.contentTintColor = .secondaryLabelColor
        iconView.translatesAutoresizingMaskIntoConstraints = false

        titleLabel.font = .systemFont(ofSize: 13, weight: .medium)
        titleLabel.lineBreakMode = .byTruncatingTail
        titleLabel.translatesAutoresizingMaskIntoConstraints = false

        categoryLabel.font = .systemFont(ofSize: 11, weight: .regular)
        categoryLabel.textColor = .secondaryLabelColor
        categoryLabel.setContentHuggingPriority(.required, for: .horizontal)
        categoryLabel.translatesAutoresizingMaskIntoConstraints = false

        shortcutLabel.font = .monospacedSystemFont(ofSize: 11, weight: .medium)
        shortcutLabel.textColor = .tertiaryLabelColor
        shortcutLabel.alignment = .right
        shortcutLabel.setContentHuggingPriority(.required, for: .horizontal)
        shortcutLabel.translatesAutoresizingMaskIntoConstraints = false

        addSubview(iconView)
        addSubview(titleLabel)
        addSubview(categoryLabel)
        addSubview(shortcutLabel)

        NSLayoutConstraint.activate([
            iconView.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 12),
            iconView.centerYAnchor.constraint(equalTo: centerYAnchor),
            iconView.widthAnchor.constraint(equalToConstant: 16),
            iconView.heightAnchor.constraint(equalToConstant: 16),

            titleLabel.leadingAnchor.constraint(equalTo: iconView.trailingAnchor, constant: 10),
            titleLabel.centerYAnchor.constraint(equalTo: centerYAnchor),

            categoryLabel.leadingAnchor.constraint(greaterThanOrEqualTo: titleLabel.trailingAnchor, constant: 10),
            categoryLabel.centerYAnchor.constraint(equalTo: centerYAnchor),

            shortcutLabel.leadingAnchor.constraint(equalTo: categoryLabel.trailingAnchor, constant: 10),
            shortcutLabel.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -14),
            shortcutLabel.centerYAnchor.constraint(equalTo: centerYAnchor),
        ])
    }

    required init?(coder: NSCoder) { fatalError() }

    func configure(_ action: PaletteAction) {
        iconView.image = NSImage(systemSymbolName: action.symbol, accessibilityDescription: action.category)
            ?? NSImage(systemSymbolName: "command", accessibilityDescription: action.category)
        titleLabel.stringValue = action.title
        categoryLabel.stringValue = action.category
        shortcutLabel.stringValue = action.shortcut
    }
}

@MainActor
final class CommandPaletteController: NSObject, NSTableViewDataSource, NSTableViewDelegate, NSTextFieldDelegate {
    struct Entry {
        let action: PaletteAction
        let handler: () -> Void
    }

    private var panel: PalettePanel?
    private let searchField = NSTextField()
    private let tableView = NSTableView()
    private weak var parentWindow: NSWindow?
    private weak var returnFocusView: NSView?
    private var entries: [Entry] = []
    private var filtered: [Entry] = []
    private var recentIds: [String] = []
    private var resignObserver: NSObjectProtocol?

    var isVisible: Bool { panel?.isVisible ?? false }

    func toggle(in window: NSWindow, returnFocusTo focusView: NSView?, entries: [Entry]) {
        if isVisible {
            close()
        } else {
            show(in: window, returnFocusTo: focusView, entries: entries)
        }
    }

    func show(in window: NSWindow, returnFocusTo focusView: NSView?, entries: [Entry]) {
        self.parentWindow = window
        self.returnFocusView = focusView
        self.entries = entries

        let panel = ensurePanel()
        searchField.stringValue = ""
        refilter("")

        let width: CGFloat = min(560, max(420, window.frame.width - 80))
        let height: CGFloat = 380
        let x = window.frame.midX - width / 2
        let y = window.frame.maxY - height - 72
        panel.setFrame(NSRect(x: x, y: y, width: width, height: height), display: true)

        if let obs = resignObserver {
            NotificationCenter.default.removeObserver(obs)
            resignObserver = nil
        }
        resignObserver = NotificationCenter.default.addObserver(
            forName: NSWindow.didResignKeyNotification,
            object: panel,
            queue: .main
        ) { [weak self] _ in
            Task { @MainActor in
                self?.close(restoreFocus: false)
            }
        }

        window.addChildWindow(panel, ordered: .above)
        panel.makeKeyAndOrderFront(nil)
        panel.makeFirstResponder(searchField)
    }

    func close(restoreFocus: Bool = true) {
        if let obs = resignObserver {
            NotificationCenter.default.removeObserver(obs)
            resignObserver = nil
        }
        guard let panel, panel.isVisible else { return }
        if let parent = panel.parent {
            parent.removeChildWindow(panel)
        }
        panel.orderOut(nil)
        if restoreFocus, let focus = returnFocusView, let win = parentWindow {
            win.makeKeyAndOrderFront(nil)
            win.makeFirstResponder(focus)
        }
        returnFocusView = nil
        parentWindow = nil
    }

    private func ensurePanel() -> PalettePanel {
        if let existing = panel { return existing }

        let p = PalettePanel(
            contentRect: NSRect(x: 0, y: 0, width: 540, height: 380),
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        p.level = .floating
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.isMovableByWindowBackground = false
        p.collectionBehavior = [.transient, .ignoresCycle]
        p.onToggle = { [weak self] in self?.close() }

        let root = NSVisualEffectView()
        root.material = .popover
        root.blendingMode = .behindWindow
        root.state = .active
        root.wantsLayer = true
        root.layer?.cornerRadius = 12
        root.layer?.masksToBounds = true
        root.layer?.borderWidth = 1
        root.layer?.borderColor = NSColor.separatorColor.cgColor

        let searchIcon = NSImageView()
        searchIcon.image = NSImage(systemSymbolName: "magnifyingglass", accessibilityDescription: "Search")
        searchIcon.contentTintColor = .secondaryLabelColor
        searchIcon.symbolConfiguration = NSImage.SymbolConfiguration(pointSize: 14, weight: .medium)
        searchIcon.translatesAutoresizingMaskIntoConstraints = false

        searchField.placeholderString = "Type a command or note…"
        searchField.isBordered = false
        searchField.drawsBackground = false
        searchField.focusRingType = .none
        searchField.font = .systemFont(ofSize: 15, weight: .regular)
        searchField.delegate = self
        searchField.translatesAutoresizingMaskIntoConstraints = false

        let topDivider = NSBox()
        topDivider.boxType = .separator
        topDivider.translatesAutoresizingMaskIntoConstraints = false

        let column = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("action"))
        column.resizingMask = .autoresizingMask
        tableView.addTableColumn(column)
        tableView.headerView = nil
        tableView.rowHeight = 34
        tableView.intercellSpacing = .zero
        tableView.backgroundColor = .clear
        tableView.dataSource = self
        tableView.delegate = self
        tableView.target = self
        tableView.doubleAction = #selector(runClickedRow)

        let scroll = NSScrollView()
        scroll.documentView = tableView
        scroll.hasVerticalScroller = true
        scroll.drawsBackground = false
        scroll.borderType = .noBorder
        scroll.translatesAutoresizingMaskIntoConstraints = false

        let bottomDivider = NSBox()
        bottomDivider.boxType = .separator
        bottomDivider.translatesAutoresizingMaskIntoConstraints = false

        let hint = NSTextField(labelWithString: "↑↓ navigate   ⏎ run   esc close")
        hint.font = .systemFont(ofSize: 11, weight: .regular)
        hint.textColor = .tertiaryLabelColor
        hint.translatesAutoresizingMaskIntoConstraints = false

        root.addSubview(searchIcon)
        root.addSubview(searchField)
        root.addSubview(topDivider)
        root.addSubview(scroll)
        root.addSubview(bottomDivider)
        root.addSubview(hint)

        NSLayoutConstraint.activate([
            searchIcon.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 14),
            searchIcon.topAnchor.constraint(equalTo: root.topAnchor, constant: 15),
            searchIcon.widthAnchor.constraint(equalToConstant: 16),
            searchIcon.heightAnchor.constraint(equalToConstant: 16),

            searchField.leadingAnchor.constraint(equalTo: searchIcon.trailingAnchor, constant: 10),
            searchField.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -14),
            searchField.centerYAnchor.constraint(equalTo: searchIcon.centerYAnchor),

            topDivider.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            topDivider.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            topDivider.topAnchor.constraint(equalTo: searchField.bottomAnchor, constant: 12),

            scroll.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            scroll.topAnchor.constraint(equalTo: topDivider.bottomAnchor, constant: 4),
            scroll.bottomAnchor.constraint(equalTo: bottomDivider.topAnchor, constant: -4),

            bottomDivider.leadingAnchor.constraint(equalTo: root.leadingAnchor),
            bottomDivider.trailingAnchor.constraint(equalTo: root.trailingAnchor),
            bottomDivider.bottomAnchor.constraint(equalTo: hint.topAnchor, constant: -6),

            hint.leadingAnchor.constraint(equalTo: root.leadingAnchor, constant: 14),
            hint.trailingAnchor.constraint(equalTo: root.trailingAnchor, constant: -14),
            hint.bottomAnchor.constraint(equalTo: root.bottomAnchor, constant: -7),
        ])

        p.contentView = root
        self.panel = p
        return p
    }

    private func refilter(_ query: String) {
        let rankedActions = PaletteIndex.rank(query: query, actions: entries.map(\.action), recentIds: recentIds)
        var byId: [String: Entry] = [:]
        for entry in entries where byId[entry.action.id] == nil {
            byId[entry.action.id] = entry
        }
        filtered = rankedActions.compactMap { byId[$0.id] }
        tableView.reloadData()
        if !filtered.isEmpty {
            tableView.selectRowIndexes(IndexSet(integer: 0), byExtendingSelection: false)
            tableView.scrollRowToVisible(0)
        }
    }

    private func executeRow(_ row: Int) {
        guard filtered.indices.contains(row) else { return }
        let chosen = filtered[row]
        recentIds.removeAll { $0 == chosen.action.id }
        recentIds.insert(chosen.action.id, at: 0)
        if recentIds.count > 12 { recentIds.removeLast() }
        close()
        chosen.handler()
    }

    @objc private func runClickedRow() {
        let row = tableView.clickedRow >= 0 ? tableView.clickedRow : tableView.selectedRow
        executeRow(row)
    }

    // MARK: - NSTextFieldDelegate

    func controlTextDidChange(_ obj: Notification) {
        refilter(searchField.stringValue)
    }

    func control(_ control: NSControl, textView: NSTextView, doCommandBy selector: Selector) -> Bool {
        switch selector {
        case #selector(NSResponder.moveUp(_:)):
            guard !filtered.isEmpty else { return true }
            let next = tableView.selectedRow > 0 ? tableView.selectedRow - 1 : filtered.count - 1
            tableView.selectRowIndexes(IndexSet(integer: next), byExtendingSelection: false)
            tableView.scrollRowToVisible(next)
            return true
        case #selector(NSResponder.moveDown(_:)):
            guard !filtered.isEmpty else { return true }
            let next = tableView.selectedRow + 1 < filtered.count ? tableView.selectedRow + 1 : 0
            tableView.selectRowIndexes(IndexSet(integer: next), byExtendingSelection: false)
            tableView.scrollRowToVisible(next)
            return true
        case #selector(NSResponder.insertNewline(_:)):
            executeRow(tableView.selectedRow)
            return true
        case #selector(NSResponder.cancelOperation(_:)):
            close()
            return true
        default:
            return false
        }
    }

    // MARK: - NSTableViewDataSource / NSTableViewDelegate

    func numberOfRows(in tableView: NSTableView) -> Int {
        filtered.count
    }

    func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
        guard filtered.indices.contains(row) else { return nil }
        let identifier = NSUserInterfaceItemIdentifier("PaletteRowView")
        let cell = (tableView.makeView(withIdentifier: identifier, owner: self) as? PaletteRowView)
            ?? PaletteRowView(frame: .zero)
        cell.identifier = identifier
        cell.configure(filtered[row].action)
        return cell
    }
}
