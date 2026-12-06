// The sidebar: spaces at the top level, and under the selected one its folders and notes.
import AppKit
import Foundation

@MainActor
final class SidebarItem: NSObject {
    enum Kind {
        case space(Space)
        case folder(TreeNode)
        case note(TreeNode)
        case action(id: String, title: String, symbol: String)
        case info(String)
    }
    let kind: Kind
    var children: [SidebarItem] = []
    init(_ kind: Kind) { self.kind = kind }

    var key: String {
        switch kind {
        case .space(let s): return "space:" + s.name
        case .folder(let n): return "folder:" + n.rel
        case .note(let n): return "note:" + n.rel
        case .action(let id, _, _): return "action:" + id
        case .info(let t): return "info:" + t
        }
    }
}

/// After any click the keyboard goes back to the editor, so the sidebar never takes typing.
@MainActor
final class SidebarOutline: NSOutlineView {
    var afterClick: () -> Void = {}
    override func mouseDown(with event: NSEvent) {
        super.mouseDown(with: event)
        afterClick()
    }
    override func rightMouseDown(with event: NSEvent) {
        super.rightMouseDown(with: event)
        afterClick()
    }
    override var acceptsFirstResponder: Bool { false }
}

@MainActor
final class SidebarController: NSObject, NSOutlineViewDataSource, NSOutlineViewDelegate, NSMenuDelegate {
    let view = NSView()            // sits on the window's surround colour: no card, no tint of its own
    private let outline = SidebarOutline()
    private var roots: [SidebarItem] = []
    private var expanded = Set<String>()
    private var spaces: [Space] = []
    private var selected: String? = ""
    private var listing: Listing?
    private var highlighted: String?

    var onSelectSpace: (Space) -> Void = { _ in }
    var onOpenNote: (TreeNode) -> Void = { _ in }
    var onNewNoteInFolder: (TreeNode) -> Void = { _ in }
    var onRevealNode: (TreeNode) -> Void = { _ in }
    var onCopyWikilink: (TreeNode) -> Void = { _ in }
    var onCopyRelPath: (TreeNode) -> Void = { _ in }
    var onAction: (String) -> Void = { _ in }
    var onAdd: () -> Void = {}
    var onRename: (Space) -> Void = { _ in }
    var onRemove: (Space) -> Void = { _ in }
    var onReveal: (Space) -> Void = { _ in }
    var returnFocus: () -> Void = {}

    override init() {
        super.init()
        setAppearance(dark: isDarkBackground(surroundColour(of: Palette.defaultBackground)))
        let column = NSTableColumn(identifier: NSUserInterfaceItemIdentifier("main"))
        outline.addTableColumn(column)
        outline.outlineTableColumn = column
        outline.headerView = nil
        outline.style = .sourceList
        outline.backgroundColor = .clear
        outline.rowSizeStyle = .default
        outline.indentationPerLevel = 12
        outline.floatsGroupRows = false
        outline.dataSource = self
        outline.delegate = self
        outline.target = self
        outline.action = #selector(clicked(_:))
        outline.afterClick = { [weak self] in self?.returnFocus() }
        let menu = NSMenu()
        menu.delegate = self
        outline.menu = menu

        let scroll = NSScrollView()
        scroll.documentView = outline
        scroll.hasVerticalScroller = true
        scroll.drawsBackground = false
        scroll.autohidesScrollers = true
        scroll.translatesAutoresizingMaskIntoConstraints = false

        let add = NSButton(image: NSImage(systemSymbolName: "plus", accessibilityDescription: "Add Space") ?? NSImage(),
                           target: self, action: #selector(addClicked(_:)))
        add.bezelStyle = .accessoryBarAction
        add.isBordered = false
        add.toolTip = "Add Space…"
        add.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(scroll)
        view.addSubview(add)
        NSLayoutConstraint.activate([
            scroll.topAnchor.constraint(equalTo: view.topAnchor, constant: 2),
            scroll.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            scroll.bottomAnchor.constraint(equalTo: add.topAnchor, constant: -4),
            add.leadingAnchor.constraint(equalTo: view.leadingAnchor, constant: 10),
            add.bottomAnchor.constraint(equalTo: view.bottomAnchor, constant: -6),
            add.widthAnchor.constraint(equalToConstant: 24),
            add.heightAnchor.constraint(equalToConstant: 22),
        ])
    }

    /// Light or dark text to suit the surround colour behind the sidebar rather than the system appearance.
    func setAppearance(dark: Bool) {
        view.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
    }

    // MARK: content

    func update(spaces: [Space], selected: String?, listing: Listing?, highlighted: String?) {
        self.spaces = spaces
        self.selected = selected
        self.listing = listing
        self.highlighted = highlighted
        roots = spaces.map { s in
            let item = SidebarItem(.space(s))
            if s.name == selected {
                if !s.exists {
                    item.children = [SidebarItem(.info("Folder not found"))]
                } else if let l = listing {
                    item.children = l.children.map(makeItem)
                    if l.children.isEmpty {
                        item.children = [
                            SidebarItem(.action(id: "new-note", title: "New Note…", symbol: "square.and.pencil")),
                            SidebarItem(.action(id: "tutorial", title: "Interactive Tutorial", symbol: "questionmark.circle")),
                        ]
                    }
                }
            }
            return item
        }
        outline.reloadData()
        for r in roots {
            if case .space(let s) = r.kind, s.name == selected { outline.expandItem(r) }
        }
        restoreExpansion(roots.flatMap { $0.children })
        select()
    }

    private func makeItem(_ n: TreeNode) -> SidebarItem {
        let item = SidebarItem(n.kind == "folder" ? .folder(n) : .note(n))
        item.children = (n.children ?? []).map(makeItem)
        return item
    }

    private func restoreExpansion(_ items: [SidebarItem]) {
        for i in items {
            if case .folder(let n) = i.kind, expanded.contains(n.rel) {
                outline.expandItem(i)
                restoreExpansion(i.children)
            }
        }
    }

    /// Highlight the note the editor shows, or else the selected space.
    private func select() {
        func find(_ items: [SidebarItem], _ key: String) -> SidebarItem? {
            for i in items {
                if i.key == key { return i }
                if let f = find(i.children, key) { return f }
            }
            return nil
        }
        guard let selected else {
            outline.deselectAll(nil)
            return
        }
        var target = find(roots, "space:" + selected)
        if let h = highlighted, let note = find(roots, "note:" + h), outline.row(forItem: note) >= 0 { target = note }
        if let t = target {
            let row = outline.row(forItem: t)
            if row >= 0 { outline.selectRowIndexes(IndexSet(integer: row), byExtendingSelection: false) }
        }
    }

    // MARK: data source

    func outlineView(_ outlineView: NSOutlineView, numberOfChildrenOfItem item: Any?) -> Int {
        (item as? SidebarItem)?.children.count ?? roots.count
    }
    func outlineView(_ outlineView: NSOutlineView, child index: Int, ofItem item: Any?) -> Any {
        (item as? SidebarItem)?.children[index] ?? roots[index]
    }
    func outlineView(_ outlineView: NSOutlineView, isItemExpandable item: Any) -> Bool {
        guard let i = item as? SidebarItem else { return false }
        switch i.kind {
        case .space(let s): return s.name == selected
        case .folder: return true
        default: return false
        }
    }
    func outlineView(_ outlineView: NSOutlineView, isGroupItem item: Any) -> Bool { false }
    func outlineView(_ outlineView: NSOutlineView, shouldSelectItem item: Any) -> Bool {
        switch (item as? SidebarItem)?.kind {
        case .info, .action: return false
        default: return true
        }
    }

    func outlineView(_ outlineView: NSOutlineView, viewFor tableColumn: NSTableColumn?, item: Any) -> NSView? {
        guard let i = item as? SidebarItem else { return nil }
        let id = NSUserInterfaceItemIdentifier("cell")
        let cell = outlineView.makeView(withIdentifier: id, owner: self) as? NSTableCellView ?? {
            let c = NSTableCellView()
            c.identifier = id
            let image = NSImageView()
            let text = NSTextField(labelWithString: "")
            text.lineBreakMode = .byTruncatingMiddle
            image.translatesAutoresizingMaskIntoConstraints = false
            text.translatesAutoresizingMaskIntoConstraints = false
            c.addSubview(image)
            c.addSubview(text)
            c.imageView = image
            c.textField = text
            NSLayoutConstraint.activate([
                image.leadingAnchor.constraint(equalTo: c.leadingAnchor, constant: 2),
                image.centerYAnchor.constraint(equalTo: c.centerYAnchor),
                image.widthAnchor.constraint(equalToConstant: 16),
                text.leadingAnchor.constraint(equalTo: image.trailingAnchor, constant: 6),
                text.trailingAnchor.constraint(equalTo: c.trailingAnchor, constant: -4),
                text.centerYAnchor.constraint(equalTo: c.centerYAnchor),
            ])
            return c
        }()
        var symbol = "doc.text", title = "", dim = false
        switch i.kind {
        case .space(let s):
            symbol = s.isPrimary ? "books.vertical" : "folder"
            title = s.exists ? s.name : s.name + " (missing)"
            dim = !s.exists
        case .folder(let n): symbol = "folder"; title = n.name
        case .note(let n): title = n.name
        case .action(_, let t, let sym): symbol = sym; title = t
        case .info(let t): symbol = "info.circle"; title = t; dim = true
        }
        cell.imageView?.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)
        cell.textField?.stringValue = title
        cell.textField?.textColor = dim ? .tertiaryLabelColor : .labelColor
        return cell
    }

    func outlineViewItemDidExpand(_ notification: Notification) {
        if let i = notification.userInfo?["NSObject"] as? SidebarItem, case .folder(let n) = i.kind { expanded.insert(n.rel) }
    }
    func outlineViewItemDidCollapse(_ notification: Notification) {
        if let i = notification.userInfo?["NSObject"] as? SidebarItem, case .folder(let n) = i.kind { expanded.remove(n.rel) }
    }

    // MARK: clicks

    @objc private func clicked(_ sender: Any?) {
        let row = outline.clickedRow
        guard row >= 0, let item = outline.item(atRow: row) as? SidebarItem else { return }
        switch item.kind {
        case .space(let s): onSelectSpace(s)
        case .folder:
            if outline.isItemExpanded(item) { outline.collapseItem(item) } else { outline.expandItem(item) }
        case .note(let n): onOpenNote(n)
        case .action(let id, _, _): onAction(id)
        case .info: break
        }
        select()
    }

    @objc private func addClicked(_ sender: Any?) {
        onAdd()
        returnFocus()
    }

    // MARK: right-click menus

    func menuNeedsUpdate(_ menu: NSMenu) {
        menu.removeAllItems()
        let row = outline.clickedRow
        guard row >= 0, let item = outline.item(atRow: row) as? SidebarItem else { return }
        switch item.kind {
        case .space(let s):
            func add(_ title: String, _ action: @escaping (Space) -> Void) {
                menu.addItem(ClosureItem(title: title, handler: { [weak self] in action(s); self?.returnFocus() }))
            }
            add("Rename…", onRename)
            if !s.isPrimary { add("Remove from Sidebar", onRemove) }
            add("Show in Finder", onReveal)
        case .folder(let n):
            menu.addItem(ClosureItem(title: "New Note Here…", handler: { [weak self] in self?.onNewNoteInFolder(n); self?.returnFocus() }))
            menu.addItem(ClosureItem(title: "Show in Finder", handler: { [weak self] in self?.onRevealNode(n); self?.returnFocus() }))
        case .note(let n):
            menu.addItem(ClosureItem(title: "Open Note", handler: { [weak self] in self?.onOpenNote(n); self?.returnFocus() }))
            menu.addItem(.separator())
            menu.addItem(ClosureItem(title: "Copy [[Wikilink]]", handler: { [weak self] in self?.onCopyWikilink(n); self?.returnFocus() }))
            menu.addItem(ClosureItem(title: "Copy Relative Path", handler: { [weak self] in self?.onCopyRelPath(n); self?.returnFocus() }))
            menu.addItem(.separator())
            menu.addItem(ClosureItem(title: "Show in Finder", handler: { [weak self] in self?.onRevealNode(n); self?.returnFocus() }))
        case .action, .info:
            break
        }
    }
}

@MainActor
final class ClosureItem: NSMenuItem {
    private let handler: () -> Void
    init(title: String, handler: @escaping () -> Void) {
        self.handler = handler
        super.init(title: title, action: #selector(fire), keyEquivalent: "")
        target = self
    }
    required init(coder: NSCoder) { fatalError("not used") }
    @objc private func fire() { handler() }
}
