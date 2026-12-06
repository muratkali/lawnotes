// The application: window, menus, and the glue between the sidebar, the spaces and the editor host.
import AppKit
import Foundation

@MainActor
final class AppController: NSObject, NSApplicationDelegate, NSWindowDelegate, NSSplitViewDelegate, NSMenuItemValidation {
    private let bridge: PythonBridge
    private let environment = ProcessInfo.processInfo.environment
    private let startArguments: [String]
    private var window: NSWindow?
    private var split = QuietSplitView()
    private let cardHost = CardHost(frame: .zero)
    private var chrome: ChromeView?
    private let sidebar = SidebarController()
    private var view: TerminalView?
    private var host: EditorHost?
    private var listing: Listing?
    private var shown: Space?                      // the space whose notes the sidebar lists
    private var editorExited = false
    private var awaitingTerminateReply = false
    private var escalation: DispatchWorkItem?
    private var refresh: Task<Void, Never>?
    private var lastRefresh = Date.distantPast
    private var sidebarWidth: CGFloat = 220
    private var notesBackground = Palette.defaultBackground
    private var transparency = Transparency()
    private var fullScreen = false
    private let palette = CommandPaletteController()
    private lazy var updates = UpdateController(environment: environment)
    private static let tutorialSeenKey = "lawnotes.tutorialSeen"

    init(bridge: PythonBridge, startArguments: [String]) {
        self.bridge = bridge
        self.startArguments = startArguments
    }

    // MARK: launch

    func applicationDidFinishLaunching(_ notification: Notification) {
        if let refusal = singleInstanceRefusal(bridge) {
            if #available(macOS 14, *) { NSApp.activate() } else { NSApp.activate(ignoringOtherApps: true) }
            alert("Law Notes is already open", refusal)
            editorExited = true
            NSApp.terminate(nil)
            return
        }
        guard let notes = bridge.notesFolder() else {
            fatal("Law Notes could not work out where your notes are (its Python did not answer).")
            return
        }
        let store = SpacesStore(configDirectory: configDirectory(environment: environment), primaryFolder: notes.folder)
        let terminal = Terminal(cols: 100, rows: 45)
        let view = TerminalView(terminal: terminal)
        let host = EditorHost(terminal: terminal, bridge: bridge, store: store, environment: environment)
        self.view = view
        self.host = host
        buildMenu()
        wire(host, view)
        buildWindow(view)
        sidebar.update(spaces: store.spaces, selected: store.selected.name, listing: nil, highlighted: nil)
        shown = store.selected
        let shouldStartTutorial = !UserDefaults.standard.bool(forKey: Self.tutorialSeenKey)
            && startArguments.isEmpty
            && store.spaces.count == 1
            && (bridge.listing(of: store.selected.folder)?.notePaths.isEmpty == true)
        if shouldStartTutorial {
            UserDefaults.standard.set(true, forKey: Self.tutorialSeenKey)
            host.launchTutorial(reset: false)
        } else {
            host.launch(store.selected, extraArguments: startArguments)
        }
        window?.makeKeyAndOrderFront(nil)
        measureChrome()
        window?.makeFirstResponder(view)
        if #available(macOS 14, *) { NSApp.activate() } else { NSApp.activate(ignoringOtherApps: true) }
        updates.start()
        if store.damaged {
            alert("Your list of spaces is damaged", "\(store.path) can't be read, so it is left alone and only your first space is shown. Fix or delete it to add spaces.")
        }
    }

    private func buildWindow(_ view: TerminalView) {
        let saved = UserDefaults.standard.double(forKey: "sidebarWidth")
        if saved >= 150 && saved <= 400 { sidebarWidth = CGFloat(saved) }
        let hidden = UserDefaults.standard.bool(forKey: "sidebarHidden")
        let visible = NSScreen.main?.visibleFrame.size ?? NSSize(width: 1400, height: 900)
        // the card inset (6 + 10 across, 2 + 10 down), the terminal's padding (12 each side) and the title strip
        let w = view.cell.width * 100 + 24 + 16 + sidebarWidth, h = view.cell.height * 45 + 24 + 12 + 28
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: min(w, visible.width), height: min(h, visible.height - 40)),
                              styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                              backing: .buffered, defer: false)
        window.title = "Law Notes (beta)"          // kept for Mission Control, the Window menu and accessibility
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.delegate = self
        split.isVertical = true
        split.dividerStyle = .thin
        split.delegate = self
        view.frame = cardHost.card.bounds
        view.autoresizingMask = [.width, .height]
        cardHost.card.addSubview(view)
        split.addArrangedSubview(sidebar.view)
        split.addArrangedSubview(cardHost)
        let chrome = ChromeView(body: split)
        self.chrome = chrome
        cardHost.onMove = { [weak self] in self?.cutHole() }
        cardHost.postsFrameChangedNotifications = true
        NotificationCenter.default.addObserver(forName: NSView.frameDidChangeNotification, object: cardHost, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.cutHole() }
        }
        wireStrip(chrome.strip)
        self.window = window
        loadTransparency()
        sidebar.view.isHidden = hidden
        window.contentView = chrome
        window.center()
        measureChrome()
        chrome.layoutSubtreeIfNeeded()
        let grid = view.gridSize(for: view.frame.size)
        host?.terminal.resize(cols: grid.cols, rows: grid.rows)
        DispatchQueue.main.async { [weak self] in
            MainActor.assumeIsolated {
                guard let self, !hidden else { return }
                self.split.setPosition(self.sidebarWidth, ofDividerAt: 0)
            }
        }
    }

    private func wireStrip(_ strip: TitleStrip) {
        strip.returnFocus = { [weak self] in self?.window?.makeFirstResponder(self?.view) }
        strip.onToggleSidebar = { [weak self] in self?.toggleSidebar(nil) }
        strip.onNewTab = { [weak self] in self?.newTab(nil) }
        strip.onNewNote = { [weak self] in self?.newNote(nil) }
        strip.onSplit = { [weak self] in self?.splitSide(nil) }
        strip.onSelectTab = { [weak self] in self?.host?.selectTab($0) }
        strip.onCloseTab = { [weak self] in self?.host?.closeTab($0) }
        strip.onPinTab = { [weak self] in self?.host?.pinTab($0) }
        strip.onDuplicateTab = { [weak self] in self?.host?.duplicateTab($0) }
        strip.onCloseOtherTabs = { [weak self] in self?.host?.closeOtherTabs(keeping: $0) }
        strip.onReorderTab = { [weak self] id, idx in self?.host?.reorderTab(id, to: idx) }
        strip.onCopyTabWikilink = { [weak self] in self?.copyWikilink(path: $0) }
        strip.onRevealTab = { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: $0)]) }
        strip.onUpdate = { [weak self] in self?.updates.checkForUpdates(nil) }
        strip.updatePill.menuProvider = { [weak self] in self?.updates.pillMenu() }
        updates.onChange = { [weak strip] in strip?.setUpdate(version: $0) }
    }

    /// The strip is as tall as the system title bar, so the traffic lights sit in it; the tabs start after them.
    /// Measured outside full screen only (there the title bar is gone and the strip must not jump).
    private func measureChrome() {
        guard let window, let chrome, !fullScreen else { return }
        let bar = window.frame.height - window.contentLayoutRect.height
        if bar >= 20 && bar <= 80 { chrome.stripHeight = bar.rounded() }
        if let zoom = window.standardWindowButton(.zoomButton), let parent = zoom.superview {
            let right = parent.convert(zoom.frame, to: nil).maxX
            if right > 40 && right < 200 { chrome.strip.leftInset = (right + 12).rounded() }
        }
    }

    /// The surround is cut away where the card is, so a see-through window shows through the card once.
    private func cutHole() {
        guard let chrome else { return }
        chrome.surround.hole = chrome.surround.convert(cardHost.card.bounds, from: cardHost.card)
    }

    func windowDidResize(_ notification: Notification) { measureChrome() }

    private func wire(_ host: EditorHost, _ view: TerminalView) {
        view.onBytes = { [weak host] in host?.session?.send($0) }
        view.onTabStep = { [weak host] in host?.showTab($0) }
        view.onSelectTabIndex = { [weak host] in host?.selectTabAt(index: $0) }
        view.onCommandPalette = { [weak self] in self?.openCommandPalette(nil) }
        view.onGridResize = { [weak host] cols, rows in host?.session?.resize(cols: cols, rows: rows) }
        view.onBackground = { [weak self] rgb in
            self?.notesBackground = rgb
            self?.applyTransparency()
        }
        host.terminal.onBell = { NSSound.beep() }
        host.onOutput = { [weak self] in
            self?.view?.terminalChanged()
            self?.scheduleRefresh()
        }
        host.onSpaceStarted = { [weak self] space in
            self?.shown = space
            self?.listing = nil
            self?.updateSidebar()
            self?.refreshTree()
        }
        host.onNoteChanged = { [weak self] in
            guard let self else { return }
            self.updateSidebar()
            if self.shown?.folder == EditorHost.tutorialFolder(environment: self.environment),
               self.listing?.notePaths.isEmpty ?? true {
                self.refreshTree()
            }
        }
        host.onTabsChanged = { [weak self] in self?.updateTabs() }
        host.onEditorExit = { [weak self] in self?.editorLeft() }
        host.onSwitchBlocked = { [weak self] message in
            self?.alert("Not switching yet", message)
            self?.shown = self?.host?.running
            self?.updateSidebar()
        }
        host.onError = { [weak self] message in self?.alert("Law Notes", message) }
        sidebar.returnFocus = { [weak self] in self?.window?.makeFirstResponder(self?.view) }
        sidebar.onSelectSpace = { [weak self] in self?.choose($0) }
        sidebar.onOpenNote = { [weak self] n in
            guard let self, let path = n.path else { return }
            self.host?.requestNote(path: path)
        }
        sidebar.onNewNoteInFolder = { [weak self] n in self?.newNoteInFolder(n) }
        sidebar.onRevealNode = { n in
            if let path = n.path { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }
        }
        sidebar.onCopyWikilink = { [weak self] n in self?.copyWikilink(n) }
        sidebar.onCopyRelPath = { n in
            NSPasteboard.general.clearContents()
            NSPasteboard.general.setString(n.rel, forType: .string)
        }
        sidebar.onAction = { [weak self] id in
            if id == "new-note" { self?.newNote(nil) }
            else if id == "tutorial" { self?.openTutorial(nil) }
        }
        sidebar.onAdd = { [weak self] in self?.addSpace(nil) }
        sidebar.onRename = { [weak self] in self?.renameSpace($0) }
        sidebar.onRemove = { [weak self] in self?.removeSpace($0) }
        sidebar.onReveal = { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: $0.folder)]) }
    }

    // MARK: sidebar content

    private func updateTabs() {
        guard let host else { return }
        chrome?.strip.setTabs(host.tabs.items)
    }

    private func updateSidebar() {
        guard let host else { return }
        let current = shown ?? host.store.selected
        let showingTutorial = host.runningTutorial && TabBook.key(current.folder) == TabBook.key(EditorHost.tutorialFolder(environment: environment))
        if showingTutorial {
            sidebar.update(spaces: host.store.spaces, selected: nil, listing: nil, highlighted: nil)
            return
        }
        let highlighted = (!host.runningTutorial && host.running?.name == current.name) ? host.openNote : nil
        sidebar.update(spaces: host.store.spaces, selected: current.name, listing: listing, highlighted: highlighted)
    }

    private func refreshTree() {
        guard let space = shown else { return }
        lastRefresh = Date()
        let bridge = self.bridge
        let folder = space.folder
        Task { @MainActor [weak self] in
            let result = await Task.detached { bridge.listing(of: folder) }.value
            guard let self, let result else { return }
            if self.host?.runningTutorial != true {
                self.host?.pruneTabs(folder: folder, listed: Set(result.notePaths.map(TabBook.key)))
            }
            guard self.shown?.folder == folder, result != self.listing else { return }
            self.listing = result
            self.updateSidebar()
        }
    }

    /// Rescan once the editor has gone quiet, and not more often than every few seconds (iCloud folders are slow).
    private func scheduleRefresh() {
        refresh?.cancel()
        refresh = Task { @MainActor [weak self] in
            await pause(milliseconds: 1500)
            guard !Task.isCancelled, let self else { return }
            if Date().timeIntervalSince(self.lastRefresh) < 4 { self.scheduleRefresh(); return }
            self.refreshTree()
        }
    }

    private func choose(_ space: Space) {
        guard let host else { return }
        shown = space
        listing = nil
        updateSidebar()
        if !host.runningTutorial && host.running?.name == space.name { refreshTree(); return }
        if !space.exists {
            alert("“\(space.name)” isn't there", "Its folder, \(space.folder), can't be found. It is still in the sidebar; reconnect the drive or put the folder back, or remove the space.")
            shown = host.running
            updateSidebar()
            return
        }
        host.switchTo(space)
    }

    // MARK: actions

    @objc func notesFolder(_ sender: Any?) {
        guard let host else { return }
        let current = host.store.primaryFolder
        if let fixed = environment["LAWNOTES_DIR"], !fixed.isEmpty {
            alert("The notes folder is set by LAWNOTES_DIR",
                  "This copy of Law Notes was started with LAWNOTES_DIR=\(fixed), which always wins, so the folder can't be changed here. Your notes are in \(current).")
            return
        }
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        panel.allowsMultipleSelection = false
        panel.prompt = "Use This Folder"
        panel.title = "Notes Folder"
        panel.message = "Choose the folder your notes live in. Nothing is moved or copied: your notes stay in \(current), and the folder you choose is read as it is. Law Notes, the lawnotes command and the updater will all use it."
        panel.directoryURL = URL(fileURLWithPath: current)
        guard panel.runModal() == .OK, let url = panel.url else { return }
        let verdict = bridge.record(url.path)
        guard verdict.ok else {
            alert("That folder can't be used", verdict.text)
            return
        }
        var store = host.store
        store.updatePrimaryFolder(verdict.text)
        host.replaceStore(store)
        let primary = store.spaces[0]
        if host.running?.isPrimary == true || host.state == .idle {
            host.switchTo(primary, force: true)
        } else {
            updateSidebar()
        }
        alert("Notes folder changed", "Your first space is now \(verdict.text). Nothing was moved or copied; your earlier notes are still in \(current).")
    }

    @objc func addSpace(_ sender: Any?) {
        guard let host else { return }
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        panel.prompt = "Add Space"
        panel.title = "Add Space"
        panel.message = "Choose a folder of notes to add as a space. Nothing is moved or copied."
        guard panel.runModal() == .OK, let url = panel.url else { return }
        guard let name = ask("Name this space", "It will appear in the sidebar.", url.lastPathComponent) else { return }
        do {
            try host.mutate { try $0.add(name: name, folder: url.path, using: bridge) }
            let space = try host.store.space(named: name.trimmingCharacters(in: .whitespacesAndNewlines))
            choose(space)
        } catch {
            alert("Couldn't add the space", "\(error)")
        }
    }

    private func renameSpace(_ space: Space) {
        guard let host, let name = ask("Rename “\(space.name)”", "", space.name) else { return }
        do {
            try host.mutate { try $0.rename(space.name, to: name) }
            if shown?.name == space.name { shown = try? host.store.space(named: name.trimmingCharacters(in: .whitespacesAndNewlines)) }
            updateSidebar()
        } catch {
            alert("Couldn't rename the space", "\(error)")
        }
    }

    private func removeSpace(_ space: Space) {
        guard let host else { return }
        let confirm = NSAlert()
        confirm.messageText = "Remove “\(space.name)” from the sidebar?"
        confirm.informativeText = "Only the entry goes. Nothing is deleted or moved: the notes stay in \(space.folder)."
        confirm.addButton(withTitle: "Remove")
        confirm.addButton(withTitle: "Cancel")
        guard confirm.runModal() == .alertFirstButtonReturn else { return }
        do {
            let wasRunning = host.running?.name == space.name
            try host.mutate { try $0.remove(space.name) }
            if wasRunning { choose(host.store.spaces[0]) } else {
                if shown?.name == space.name { shown = host.running }
                updateSidebar()
            }
        } catch {
            alert("Couldn't remove the space", "\(error)")
        }
    }

    @objc func toggleSidebar(_ sender: Any?) {
        let hide = !sidebar.view.isHidden
        sidebar.view.isHidden = hide
        UserDefaults.standard.set(hide, forKey: "sidebarHidden")
        if !hide { split.setPosition(sidebarWidth, ofDividerAt: 0) }
        window?.makeFirstResponder(view)
    }

    /// The strip's icons and the menu items run these same actions.
    @objc func newTab(_ sender: Any?) { host?.newTab() }
    @objc func newNote(_ sender: Any?) { if let c = parseChord("cmd+n") { view?.perform(c) } }
    @objc func splitSide(_ sender: Any?) { if let c = parseChord("opt+d") { view?.perform(c) } }
    @objc func closeSmart(_ sender: Any?) {
        if (host?.tabs.list.activeEntry?.paneCount ?? 1) > 1 {
            sendEditor("opt+w")
        } else if (host?.tabs.list.tabs.count ?? 0) > 1 {
            closeTab(sender)
        } else {
            sendEditor("opt+w")
        }
    }
    @objc func closeTab(_ sender: Any?) {
        guard let active = host?.tabs.list.activeEntry else { return }
        host?.closeTab(active.id.isEmpty ? active.path : active.id)
    }
    @objc func nextTab(_ sender: Any?) { host?.showTab(1) }
    @objc func previousTab(_ sender: Any?) { host?.showTab(-1) }

    private func newNoteInFolder(_ folder: TreeNode) {
        guard let host, let space = shown ?? host.running, host.running?.name == space.name,
              let raw = ask("New Note in “\(folder.name)”", "Enter a note name:", "") else { return }
        let name = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty, !name.contains(".."), !name.hasPrefix("/"), !name.hasPrefix(".") else { return }
        let ext = name.lowercased().hasSuffix(".md") || name.lowercased().hasSuffix(".txt") ? name : name + ".md"
        let path = space.folder + "/" + folder.rel + "/" + ext
        guard EditorHost.relative(path, in: space.folder) != nil else {
            alert("Law Notes", "Could not use that note name.")
            return
        }
        host.requestNote(path: path)
    }

    private func copyWikilink(_ node: TreeNode) {
        copyWikilink(path: node.rel)
    }

    private func copyWikilink(path rawPath: String) {
        var rel = rawPath
        if let space = shown ?? host?.running, let r = EditorHost.relative(rawPath, in: space.folder) {
            rel = r
        }
        for ext in [".md", ".txt"] where rel.lowercased().hasSuffix(ext) {
            rel = String(rel.dropLast(ext.count))
            break
        }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString("[[\(rel)]]", forType: .string)
    }

    @objc func versionHistory(_ sender: Any?) {
        tellAboutHistoryOnce()
        if let c = parseChord("ctrl+r") { view?.perform(c) }
    }

    @objc func sendShortcut(_ sender: NSMenuItem) {
        guard let spec = sender.representedObject as? String, let chord = parseChord(spec) else { return }
        view?.perform(chord)
    }

    @objc func openCommandPalette(_ sender: Any?) {
        guard let window else { return }
        let opening = !palette.isVisible
        palette.toggle(in: window, returnFocusTo: view, entries: buildPaletteEntries())
        if opening, host?.runningTutorial == true {
            host?.sendSessionCommand(["cmd": "tutorial_event", "event": "palette"])
        }
    }

    @objc func openTutorial(_ sender: Any?) {
        UserDefaults.standard.set(true, forKey: Self.tutorialSeenKey)
        host?.switchToTutorial(reset: false)
    }

    @objc func resetTutorial(_ sender: Any?) {
        UserDefaults.standard.set(true, forKey: Self.tutorialSeenKey)
        host?.switchToTutorial(reset: true)
    }

    private func sendEditor(_ spec: String) {
        guard let chord = parseChord(spec) else { return }
        view?.perform(chord)
    }

    private func sendStudySessionCommand(_ cmd: String) {
        host?.sendSessionCommand(["cmd": cmd])
        if let v = view { window?.makeFirstResponder(v) }
    }

    @objc func renumberFootnotes(_ sender: Any?) { sendStudySessionCommand("renumber_footnotes") }
    @objc func checkIrac(_ sender: Any?) { sendStudySessionCommand("check_irac") }
    @objc func exportAuthorityMatrix(_ sender: Any?) { sendStudySessionCommand("export_matrix") }
    @objc func exportAttackSheet(_ sender: Any?) { sendStudySessionCommand("export_attack_sheet") }

    private func buildPaletteEntries() -> [CommandPaletteController.Entry] {
        var entries: [CommandPaletteController.Entry] = [
            .init(action: PaletteAction(id: "new-note", title: "New Note…", category: "Notes", shortcut: "⌘N", symbol: "doc.badge.plus")) { [weak self] in self?.newNote(nil) },
            .init(action: PaletteAction(id: "open-note", title: "Open Note…", category: "Notes", shortcut: "⌘O", symbol: "doc.text")) { [weak self] in self?.sendEditor("cmd+o") },
            .init(action: PaletteAction(id: "save-note", title: "Save Note", category: "Notes", shortcut: "⌘S", symbol: "checkmark.circle")) { [weak self] in self?.sendEditor("cmd+s") },
            .init(action: PaletteAction(id: "search-all", title: "Search All Notes…", category: "Search", shortcut: "^P", symbol: "magnifyingglass")) { [weak self] in self?.sendEditor("ctrl+p") },
            .init(action: PaletteAction(id: "case-index", title: "Case Index…", category: "Search", shortcut: "^B", symbol: "book")) { [weak self] in self?.sendEditor("ctrl+b") },
            .init(action: PaletteAction(id: "outline", title: "Outline (Headings & Cases)…", category: "Search", shortcut: "^L", symbol: "list.bullet.indent")) { [weak self] in self?.sendEditor("ctrl+l") },
            .init(action: PaletteAction(id: "find", title: "Find in Note…", category: "Search", shortcut: "⌘F", symbol: "magnifyingglass")) { [weak self] in self?.sendEditor("cmd+f") },
            .init(action: PaletteAction(id: "replace", title: "Find and Replace…", category: "Search", shortcut: "⌥R", symbol: "arrow.2.squarepath")) { [weak self] in self?.sendEditor("opt+r") },
            .init(action: PaletteAction(id: "oscola", title: "Check OSCOLA…", category: "Study", shortcut: "⌥K", keywords: "citation slips", symbol: "checkmark.circle")) { [weak self] in self?.sendEditor("opt+k") },
            .init(action: PaletteAction(id: "insert-footnote", title: "Insert Footnote", category: "Writing", shortcut: "⌥N", keywords: "oscola reference footnote", symbol: "text.badge.plus")) { [weak self] in self?.sendEditor("opt+n") },
            .init(action: PaletteAction(id: "renumber-footnotes", title: "Renumber Footnotes", category: "Writing", shortcut: "", keywords: "oscola cross-reference", symbol: "list.number")) { [weak self] in self?.renumberFootnotes(nil) },
            .init(action: PaletteAction(id: "check-irac", title: "Check IRAC Structure…", category: "Study", shortcut: "", keywords: "problem question issue rule application conclusion", symbol: "list.bullet.rectangle")) { [weak self] in self?.checkIrac(nil) },
            .init(action: PaletteAction(id: "todos", title: "Open To-dos…", category: "Study", shortcut: "⌥J", symbol: "checklist")) { [weak self] in self?.sendEditor("opt+j") },
            .init(action: PaletteAction(id: "cards", title: "Revision Cards…", category: "Study", shortcut: "⌥C", keywords: "flashcards active recall", symbol: "rectangle.stack")) { [weak self] in self?.sendEditor("opt+c") },
            .init(action: PaletteAction(id: "exam", title: "Exam / Essay Mode…", category: "Study", shortcut: "⌥X", keywords: "timer word limit", symbol: "clock")) { [weak self] in self?.sendEditor("opt+x") },
            .init(action: PaletteAction(id: "export-matrix", title: "Export Case & Statute Matrix…", category: "Study", shortcut: "", keywords: "authority hub table markdown", symbol: "tablecells")) { [weak self] in self?.exportAuthorityMatrix(nil) },
            .init(action: PaletteAction(id: "export-attack-sheet", title: "Export Exam Attack Sheet…", category: "Study", shortcut: "", keywords: "condense ratios highlights", symbol: "doc.text.magnifyingglass")) { [weak self] in self?.exportAttackSheet(nil) },
            .init(action: PaletteAction(id: "template", title: "Insert Template…", category: "Writing", shortcut: "^T", keywords: "irac brief statute", symbol: "doc.richtext")) { [weak self] in self?.sendEditor("ctrl+t") },
            .init(action: PaletteAction(id: "links", title: "Links & Backlinks…", category: "Writing", shortcut: "⌥L", symbol: "link")) { [weak self] in self?.sendEditor("opt+l") },
            .init(action: PaletteAction(id: "abbreviations", title: "Abbreviations…", category: "Writing", shortcut: "⌥A", symbol: "textformat.abc")) { [weak self] in self?.sendEditor("opt+a") },
            .init(action: PaletteAction(id: "spelling", title: "Spelling & Dictionary", category: "Writing", shortcut: "^W", symbol: "textformat.abc")) { [weak self] in self?.sendEditor("ctrl+w") },
            .init(action: PaletteAction(id: "highlight", title: "Highlight Word or Selection", category: "Writing", shortcut: "⌥H", symbol: "highlighter")) { [weak self] in self?.sendEditor("opt+h") },
            .init(action: PaletteAction(id: "history", title: "Version History…", category: "Notes", shortcut: "^R", keywords: "git snapshots", symbol: "arrow.counterclockwise")) { [weak self] in self?.versionHistory(nil) },
            .init(action: PaletteAction(id: "export", title: "Export Word / PDF…", category: "Notes", shortcut: "⌥E", symbol: "square.and.arrow.up")) { [weak self] in self?.sendEditor("opt+e") },
            .init(action: PaletteAction(id: "themes", title: "Themes…", category: "View", shortcut: "⌥T", symbol: "paintpalette")) { [weak self] in self?.sendEditor("opt+t") },
            .init(action: PaletteAction(id: "split-right", title: "Split Side by Side", category: "Panes", shortcut: "⌥D", symbol: "rectangle.split.2x1")) { [weak self] in self?.sendEditor("opt+d") },
            .init(action: PaletteAction(id: "split-down", title: "Split Top and Bottom", category: "Panes", shortcut: "⌥⇧D", symbol: "rectangle.split.1x2")) { [weak self] in self?.sendEditor("shift+opt+d") },
            .init(action: PaletteAction(id: "next-pane", title: "Next Pane", category: "Panes", shortcut: "⌥O", symbol: "arrow.right.square")) { [weak self] in self?.sendEditor("opt+o") },
            .init(action: PaletteAction(id: "close-pane", title: "Close Pane", category: "Panes", shortcut: "⌘W", symbol: "xmark")) { [weak self] in self?.sendEditor("cmd+w") },
            .init(action: PaletteAction(id: "new-tab", title: "New Tab…", category: "Tabs", shortcut: "⌘T", symbol: "plus.square")) { [weak self] in self?.newTab(nil) },
            .init(action: PaletteAction(id: "close-tab", title: "Close Tab", category: "Tabs", shortcut: "⇧⌘W", symbol: "xmark.square")) { [weak self] in self?.closeTab(nil) },
            .init(action: PaletteAction(id: "next-tab", title: "Show Next Tab", category: "Tabs", shortcut: "^⇥", symbol: "arrow.right.square")) { [weak self] in self?.nextTab(nil) },
            .init(action: PaletteAction(id: "prev-tab", title: "Show Previous Tab", category: "Tabs", shortcut: "^⇧⇥", symbol: "arrow.left.square")) { [weak self] in self?.previousTab(nil) },
            .init(action: PaletteAction(id: "pin-tab", title: "Pin / Unpin Current Tab", category: "Tabs", shortcut: "", symbol: "pin")) { [weak self] in
                if let e = self?.host?.tabs.list.activeEntry { self?.host?.pinTab(e.id.isEmpty ? e.path : e.id) }
            },
            .init(action: PaletteAction(id: "duplicate-tab", title: "Duplicate Current Tab", category: "Tabs", shortcut: "", symbol: "plus.square.on.square")) { [weak self] in
                if let e = self?.host?.tabs.list.activeEntry { self?.host?.duplicateTab(e.id.isEmpty ? e.path : e.id) }
            },
            .init(action: PaletteAction(id: "close-other-tabs", title: "Close Other Tabs", category: "Tabs", shortcut: "", symbol: "xmark.circle")) { [weak self] in
                if let e = self?.host?.tabs.list.activeEntry { self?.host?.closeOtherTabs(keeping: e.id.isEmpty ? e.path : e.id) }
            },
            .init(action: PaletteAction(id: "toggle-sidebar", title: "Toggle Sidebar", category: "View", shortcut: "⌃⌘S", symbol: "sidebar.leading")) { [weak self] in self?.toggleSidebar(nil) },
            .init(action: PaletteAction(id: "add-space", title: "Add Folder Space…", category: "Spaces", shortcut: "", symbol: "plus.rectangle.on.folder")) { [weak self] in self?.addSpace(nil) },
            .init(action: PaletteAction(id: "reveal-folder", title: "Open Notes Folder in Finder", category: "Spaces", shortcut: "", symbol: "folder")) { [weak self] in
                if let folder = self?.shown?.folder ?? self?.host?.running?.folder {
                    NSWorkspace.shared.open(URL(fileURLWithPath: folder))
                }
            },
            .init(action: PaletteAction(id: "bigger", title: "Bigger Text", category: "View", shortcut: "⌘+", symbol: "plus")) { [weak self] in self?.bigger(nil) },
            .init(action: PaletteAction(id: "smaller", title: "Smaller Text", category: "View", shortcut: "⌘-", symbol: "minus")) { [weak self] in self?.smaller(nil) },
            .init(action: PaletteAction(id: "actual-size", title: "Actual Size", category: "View", shortcut: "⌘0", symbol: "textformat.size")) { [weak self] in self?.actualSize(nil) },
            .init(action: PaletteAction(id: "tutorial", title: "Interactive Tutorial", category: "Help", shortcut: "", keywords: "onboarding tort donoghue guide", symbol: "questionmark.circle")) { [weak self] in self?.openTutorial(nil) },
            .init(action: PaletteAction(id: "reset-tutorial", title: "Reset Interactive Tutorial", category: "Help", shortcut: "", keywords: "onboarding reset", symbol: "arrow.counterclockwise")) { [weak self] in self?.resetTutorial(nil) },
            .init(action: PaletteAction(id: "help", title: "Shortcuts & Help", category: "Help", shortcut: "^G", symbol: "questionmark.circle")) { [weak self] in self?.sendEditor("ctrl+g") },
        ]
        if let nodes = listing?.children {
            var stack = nodes
            var seen = 0
            while !stack.isEmpty && seen < 100 {
                let node = stack.removeFirst()
                if node.kind == "note", let path = node.path {
                    seen += 1
                    entries.append(.init(
                        action: PaletteAction(id: "note:\(path)", title: node.name, category: "Open Note", shortcut: "", keywords: node.rel, symbol: "doc.text"),
                        handler: { [weak self] in
                            self?.host?.requestNote(path: path)
                        }
                    ))
                } else if let children = node.children, !children.isEmpty {
                    stack.insert(contentsOf: children, at: 0)
                }
            }
        }
        return entries
    }
    @objc func quitEditor(_ sender: Any?) {
        guard let view, host?.state == .running else { NSApp.terminate(nil); return }
        view.perform(Chord(key: .char("q"), mods: .command))
    }
    @objc func bigger(_ sender: Any?) { if let v = view { v.setFontSize(v.fontSize + 1) } }
    @objc func smaller(_ sender: Any?) { if let v = view { v.setFontSize(v.fontSize - 1) } }
    @objc func actualSize(_ sender: Any?) { view?.setFontSize(TerminalView.defaultSize) }
    @objc func about(_ sender: Any?) {
        var options: [NSApplication.AboutPanelOptionKey: Any] = [
            .applicationName: "Law Notes (beta)",
            .credits: NSAttributedString(string: "A native window for the Law Notes editor (prototype)."),
        ]
        // the editor names itself "Law Notes CLI 1.7.0 (beta)"; only its version number is shown here
        if let line = bridge.version(), let m = line.range(of: #"\d[\w.\-]*"#, options: .regularExpression) {
            options[.applicationVersion] = String(line[m])
            options[.version] = ""
        }
        NSApp.orderFrontStandardAboutPanel(options: options)
    }

    // MARK: transparency

    private var reduceTransparency: Bool { NSWorkspace.shared.accessibilityDisplayShouldReduceTransparency }

    private func loadTransparency() {
        let d = UserDefaults.standard
        transparency.enabled = d.bool(forKey: "transparent")
        let saved = d.double(forKey: "backgroundOpacity")
        transparency.opacity = saved > 0 ? Transparency.clamp(saved) : Transparency.standard
        let center = NotificationCenter.default
        for (name, full) in [(NSWindow.willEnterFullScreenNotification, true), (NSWindow.willExitFullScreenNotification, false)] {
            center.addObserver(forName: name, object: window, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.fullScreen = full; self?.applyTransparency() }
            }
        }
        NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.accessibilityDisplayOptionsDidChangeNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.applyTransparency() }
        }
        applyTransparency()
    }

    private func applyTransparency() {
        let value = transparency.effective(reduceTransparency: reduceTransparency, fullScreen: fullScreen)
        view?.setBackgroundOpacity(value)
        // the frame round the card is the notes background pulled towards black; the card keeps the notes colour
        let surround = surroundColour(of: notesBackground)
        let dark = isDarkBackground(surround)
        chrome?.effect.isHidden = value >= 1
        chrome?.surround.setColour(rgb: surround, opacity: value)
        chrome?.strip.style(dark: dark)
        cardHost.setBorder(rgb: hairlineColour(of: notesBackground))
        sidebar.setAppearance(dark: dark)
        window?.backgroundColor = value >= 1 ? NSColor(rgb: surround) : .clear
        window?.isOpaque = value >= 1
        view?.needsDisplay = true
    }

    private func saveTransparency() {
        UserDefaults.standard.set(transparency.enabled, forKey: "transparent")
        UserDefaults.standard.set(transparency.opacity, forKey: "backgroundOpacity")
        applyTransparency()
    }

    @objc func toggleTransparency(_ sender: Any?) { transparency.enabled.toggle(); saveTransparency() }
    @objc func moreTransparent(_ sender: Any?) { transparency.moreTransparent(); saveTransparency() }
    @objc func lessTransparent(_ sender: Any?) { transparency.lessTransparent(); saveTransparency() }

    /// With "Reduce transparency" on the items are greyed out and the toggle keeps its state.
    func validateMenuItem(_ item: NSMenuItem) -> Bool {
        switch item.action {
        case #selector(toggleTransparency(_:)):
            item.state = transparency.enabled ? .on : .off
            return !reduceTransparency
        case #selector(newTab(_:)): return host?.state == .running
        case #selector(closeTab(_:)): return host?.tabs.list.activePath != nil
        case #selector(closeSmart(_:)): return host?.state == .running
        case #selector(renumberFootnotes(_:)), #selector(checkIrac(_:)),
             #selector(exportAuthorityMatrix(_:)), #selector(exportAttackSheet(_:)):
            return host?.state == .running
        case #selector(nextTab(_:)), #selector(previousTab(_:)): return (host?.tabs.list.tabs.count ?? 0) > 1
        case #selector(moreTransparent(_:)): return !reduceTransparency && transparency.enabled && transparency.canIncreaseTransparency
        case #selector(lessTransparent(_:)): return !reduceTransparency && transparency.enabled && transparency.canDecreaseTransparency
        default: return true
        }
    }

    // MARK: closing

    private func finishTermination() {
        if awaitingTerminateReply {
            awaitingTerminateReply = false
            NSApp.reply(toApplicationShouldTerminate: true)
        } else {
            NSApp.terminate(nil)
        }
    }

    private func editorLeft() {
        editorExited = true
        escalation?.cancel()
        window?.delegate = nil
        window?.close()
        finishTermination()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if editorExited || host == nil || host?.state == .idle { return .terminateNow }
        awaitingTerminateReply = true
        hangUpEditor()
        return .terminateLater
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if editorExited { return true }
        hangUpEditor()
        return false
    }

    /// Closing the window is hanging up: the editor saves the note on SIGHUP and exits, and then the app quits.
    private func hangUpEditor() {
        guard escalation == nil else { return }
        host?.hangUp()
        let work = DispatchWorkItem { [weak self] in
            MainActor.assumeIsolated {   // the editor did not leave within 15 seconds
                self?.host?.kill()
                self?.editorExited = true
                self?.finishTermination()
            }
        }
        escalation = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 15, execute: work)
    }

    // MARK: split view

    func splitView(_ splitView: NSSplitView, canCollapseSubview subview: NSView) -> Bool { false }
    func splitView(_ splitView: NSSplitView, constrainMinCoordinate proposedMinimumPosition: CGFloat, ofSubviewAt dividerIndex: Int) -> CGFloat { 150 }
    func splitView(_ splitView: NSSplitView, constrainMaxCoordinate proposedMaximumPosition: CGFloat, ofSubviewAt dividerIndex: Int) -> CGFloat { 400 }
    func splitView(_ splitView: NSSplitView, shouldAdjustSizeOfSubview view: NSView) -> Bool { view !== sidebar.view }
    func splitViewDidResizeSubviews(_ notification: Notification) {
        guard !sidebar.view.isHidden, sidebar.view.frame.width >= 150 else { return }
        sidebarWidth = sidebar.view.frame.width
        UserDefaults.standard.set(Double(sidebarWidth), forKey: "sidebarWidth")
    }

    // MARK: small dialogs

    private func alert(_ title: String, _ text: String) {
        let a = NSAlert()
        a.messageText = title
        a.informativeText = text
        a.runModal()
    }

    /// Without git the editor keeps no version history; the user hears about it once, and again only if git
    /// has come and gone since.
    private func tellAboutHistoryOnce() {
        guard bridge.bundled else { return }
        let told = UserDefaults.standard.bool(forKey: "toldNoHistory")
        if DeveloperTools.git(environment: environment) != nil {
            if told { UserDefaults.standard.set(false, forKey: "toldNoHistory") }
        } else if !told {
            UserDefaults.standard.set(true, forKey: "toldNoHistory")
            alert("Version history is off", DeveloperTools.noGitNotice)
        }
    }

    private func fatal(_ text: String) {
        alert("Law Notes could not start", text)
        editorExited = true
        NSApp.terminate(nil)
    }

    private func ask(_ title: String, _ text: String, _ initial: String) -> String? {
        let a = NSAlert()
        a.messageText = title
        a.informativeText = text
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        field.stringValue = initial
        a.accessoryView = field
        a.addButton(withTitle: "OK")
        a.addButton(withTitle: "Cancel")
        a.window.initialFirstResponder = field
        return a.runModal() == .alertFirstButtonReturn ? field.stringValue : nil
    }

    // MARK: menus

    private func buildMenu() {
        let bar = NSMenu()
        func add(_ menu: NSMenu, _ title: String, _ action: Selector, _ key: String = "",
                 _ mods: NSEvent.ModifierFlags = .command, shortcut: String? = nil) {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
            item.keyEquivalentModifierMask = mods
            item.target = self
            item.representedObject = shortcut
            menu.addItem(item)
        }
        func submenu(_ title: String) -> NSMenu {
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            let menu = NSMenu(title: title)
            item.submenu = menu
            bar.addItem(item)
            return menu
        }
        let app = submenu("Law Notes")
        add(app, "About Law Notes", #selector(about(_:)))
        app.addItem(.separator())
        updates.addMenuItems(to: app)
        app.addItem(.separator())
        add(app, "Notes Folder…", #selector(notesFolder(_:)))
        app.addItem(.separator())
        app.addItem(NSMenuItem(title: "Hide Law Notes", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h"))
        app.addItem(.separator())
        add(app, "Quit Law Notes", #selector(quitEditor(_:)), "q")

        let file = submenu("File")
        add(file, "New Tab", #selector(newTab(_:)), "t")
        add(file, "New Note", #selector(newNote(_:)), "n")
        add(file, "Open Note…", #selector(sendShortcut(_:)), "o", shortcut: "cmd+o")
        add(file, "Save", #selector(sendShortcut(_:)), "s", shortcut: "cmd+s")
        file.addItem(.separator())
        add(file, "Add Space…", #selector(addSpace(_:)))
        file.addItem(.separator())
        add(file, "Split Side by Side", #selector(splitSide(_:)))
        file.addItem(.separator())
        add(file, "Close Pane or Tab", #selector(closeSmart(_:)), "w")
        add(file, "Close Tab", #selector(closeTab(_:)), "w", [.command, .shift])

        let edit = submenu("Edit")
        add(edit, "Undo", #selector(sendShortcut(_:)), "z", shortcut: "cmd+z")
        add(edit, "Redo", #selector(sendShortcut(_:)), "z", [.command, .shift], shortcut: "cmd+shift+z")
        edit.addItem(.separator())
        add(edit, "Cut", #selector(sendShortcut(_:)), "x", shortcut: "cmd+x")
        add(edit, "Copy", #selector(sendShortcut(_:)), "c", shortcut: "cmd+c")
        add(edit, "Paste", #selector(sendShortcut(_:)), "v", shortcut: "cmd+v")
        edit.addItem(.separator())
        add(edit, "Find…", #selector(sendShortcut(_:)), "f", shortcut: "cmd+f")
        add(edit, "Find Next", #selector(sendShortcut(_:)), "g", shortcut: "cmd+g")

        let notesMenu = submenu("Notes")
        add(notesMenu, "Command Palette…", #selector(openCommandPalette(_:)), "k")
        notesMenu.addItem(.separator())
        add(notesMenu, "Insert Template… (^T)", #selector(sendShortcut(_:)), "", [], shortcut: "ctrl+t")
        add(notesMenu, "Case Index… (^B)", #selector(sendShortcut(_:)), "", [], shortcut: "ctrl+b")
        add(notesMenu, "Outline… (^L)", #selector(sendShortcut(_:)), "", [], shortcut: "ctrl+l")
        notesMenu.addItem(.separator())
        add(notesMenu, "Check OSCOLA… (⌥K)", #selector(sendShortcut(_:)), "", [], shortcut: "opt+k")
        add(notesMenu, "Insert Footnote (⌥N)", #selector(sendShortcut(_:)), "f", [.command, .option], shortcut: "opt+n")
        add(notesMenu, "Renumber Footnotes", #selector(renumberFootnotes(_:)))
        add(notesMenu, "Check IRAC Structure…", #selector(checkIrac(_:)))
        add(notesMenu, "Open To-dos… (⌥J)", #selector(sendShortcut(_:)), "", [], shortcut: "opt+j")
        add(notesMenu, "Revision Cards… (⌥C)", #selector(sendShortcut(_:)), "", [], shortcut: "opt+c")
        add(notesMenu, "Exam / Essay Mode… (⌥X)", #selector(sendShortcut(_:)), "", [], shortcut: "opt+x")
        notesMenu.addItem(.separator())
        add(notesMenu, "Export Case & Statute Matrix…", #selector(exportAuthorityMatrix(_:)))
        add(notesMenu, "Export Exam Attack Sheet…", #selector(exportAttackSheet(_:)))
        notesMenu.addItem(.separator())
        add(notesMenu, "Find and Replace… (⌥R)", #selector(sendShortcut(_:)), "", [], shortcut: "opt+r")
        add(notesMenu, "Abbreviations… (⌥A)", #selector(sendShortcut(_:)), "", [], shortcut: "opt+a")
        add(notesMenu, "Links & Backlinks… (⌥L)", #selector(sendShortcut(_:)), "", [], shortcut: "opt+l")
        add(notesMenu, "Version History… (^R)", #selector(versionHistory(_:)), "", [])
        notesMenu.addItem(.separator())
        add(notesMenu, "Export Word / PDF… (⌥E)", #selector(sendShortcut(_:)), "", [], shortcut: "opt+e")
        add(notesMenu, "Themes… (⌥T)", #selector(sendShortcut(_:)), "", [], shortcut: "opt+t")

        let viewMenu = submenu("View")
        add(viewMenu, "Show or Hide Sidebar", #selector(toggleSidebar(_:)), "s", [.command, .control])
        viewMenu.addItem(.separator())
        add(viewMenu, "Transparent Window", #selector(toggleTransparency(_:)), "u")
        add(viewMenu, "More Transparent", #selector(moreTransparent(_:)), "[", [.command, .option])
        add(viewMenu, "Less Transparent", #selector(lessTransparent(_:)), "]", [.command, .option])
        viewMenu.addItem(.separator())
        add(viewMenu, "Bigger", #selector(bigger(_:)), "+")
        add(viewMenu, "Smaller", #selector(smaller(_:)), "-")
        add(viewMenu, "Actual Size", #selector(actualSize(_:)), "0")
        viewMenu.addItem(.separator())
        let full = NSMenuItem(title: "Enter Full Screen", action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        full.keyEquivalentModifierMask = [.command, .control]
        viewMenu.addItem(full)

        let windowMenu = submenu("Window")
        windowMenu.addItem(NSMenuItem(title: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m"))
        windowMenu.addItem(NSMenuItem(title: "Zoom", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: ""))
        windowMenu.addItem(.separator())
        add(windowMenu, "Show Next Tab", #selector(nextTab(_:)), "]", [.command, .shift])
        add(windowMenu, "Show Previous Tab", #selector(previousTab(_:)), "[", [.command, .shift])
        windowMenu.addItem(.separator())
        windowMenu.addItem(NSMenuItem(title: "Bring All to Front", action: #selector(NSApplication.arrangeInFront(_:)), keyEquivalent: ""))
        NSApp.windowsMenu = windowMenu

        let help = submenu("Help")
        add(help, "Law Notes Help", #selector(sendShortcut(_:)), "?", shortcut: "ctrl+g")
        help.addItem(.separator())
        add(help, "Interactive Tutorial", #selector(openTutorial(_:)), "")
        add(help, "Reset Interactive Tutorial", #selector(resetTutorial(_:)), "")
        NSApp.mainMenu = bar
        NSApp.helpMenu = help
    }
}
