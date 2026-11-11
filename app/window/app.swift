// The application: window, menus, and the glue between the sidebar, the spaces and the editor host.
import AppKit
import Foundation

@MainActor
final class AppController: NSObject, NSApplicationDelegate, NSWindowDelegate, NSSplitViewDelegate, NSMenuItemValidation {
    private let bridge: PythonBridge
    private let environment = ProcessInfo.processInfo.environment
    private let startArguments: [String]
    private var window: NSWindow?
    private var split = NSSplitView()
    private let sidebar = SidebarController()
    private var view: TerminalView?
    private var host: EditorHost?
    private var listing: Listing?
    private var shown: Space?                      // the space whose notes the sidebar lists
    private var editorExited = false
    private var escalation: DispatchWorkItem?
    private var refresh: Task<Void, Never>?
    private var lastRefresh = Date.distantPast
    private var sidebarWidth: CGFloat = 220
    private var notesBackground = Palette.defaultBackground
    private let effect = NSVisualEffectView()
    private var transparency = Transparency()
    private var fullScreen = false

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
        host.launch(store.selected, extraArguments: startArguments)
        window?.makeKeyAndOrderFront(nil)
        window?.makeFirstResponder(view)
        if #available(macOS 14, *) { NSApp.activate() } else { NSApp.activate(ignoringOtherApps: true) }
        tellAboutHistoryOnce()
        if store.damaged {
            alert("Your list of spaces is damaged", "\(store.path) can't be read, so it is left alone and only your first space is shown. Fix or delete it to add spaces.")
        }
    }

    private func buildWindow(_ view: TerminalView) {
        let saved = UserDefaults.standard.double(forKey: "sidebarWidth")
        if saved >= 150 && saved <= 400 { sidebarWidth = CGFloat(saved) }
        let hidden = UserDefaults.standard.bool(forKey: "sidebarHidden")
        let visible = NSScreen.main?.visibleFrame.size ?? NSSize(width: 1400, height: 900)
        let w = view.cell.width * 100 + 16 + sidebarWidth, h = view.cell.height * 45 + 16
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: min(w, visible.width), height: min(h, visible.height - 40)),
                              styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "Law Notes (beta)"
        window.delegate = self
        split.isVertical = true
        split.dividerStyle = .thin
        split.delegate = self
        // the terminal sits on a blur of what is behind the window, which shows when the background is see-through
        let pane = NSView()
        effect.material = .underWindowBackground
        effect.blendingMode = .behindWindow
        effect.state = .active
        effect.frame = pane.bounds
        effect.autoresizingMask = [.width, .height]
        view.frame = pane.bounds
        view.autoresizingMask = [.width, .height]
        pane.addSubview(effect)
        pane.addSubview(view)
        split.addArrangedSubview(sidebar.view)
        split.addArrangedSubview(pane)
        loadTransparency()
        sidebar.view.isHidden = hidden
        window.contentView = split
        window.center()
        self.window = window
        let grid = view.gridSize(for: view.frame.size)
        host?.terminal.resize(cols: grid.cols, rows: grid.rows)
        DispatchQueue.main.async { [weak self] in
            MainActor.assumeIsolated {
                guard let self, !hidden else { return }
                self.split.setPosition(self.sidebarWidth, ofDividerAt: 0)
            }
        }
    }

    private func wire(_ host: EditorHost, _ view: TerminalView) {
        view.onBytes = { [weak host] in host?.session?.send($0) }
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
        host.onNoteChanged = { [weak self] in self?.updateSidebar() }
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
        sidebar.onAdd = { [weak self] in self?.addSpace(nil) }
        sidebar.onRename = { [weak self] in self?.renameSpace($0) }
        sidebar.onRemove = { [weak self] in self?.removeSpace($0) }
        sidebar.onReveal = { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: $0.folder)]) }
    }

    // MARK: sidebar content

    private func updateSidebar() {
        guard let host else { return }
        let current = shown ?? host.store.selected
        sidebar.update(spaces: host.store.spaces, selected: current.name, listing: listing,
                       highlighted: host.running?.name == current.name ? host.openNote : nil)
    }

    private func refreshTree() {
        guard let space = shown else { return }
        lastRefresh = Date()
        let bridge = self.bridge
        let folder = space.folder
        Task { @MainActor [weak self] in
            let result = await Task.detached { bridge.listing(of: folder) }.value
            guard let self, self.shown?.folder == folder, let result, result != self.listing else { return }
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
        if host.running?.name == space.name { refreshTree(); return }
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

    @objc func sendShortcut(_ sender: NSMenuItem) {
        guard let spec = sender.representedObject as? String, let chord = parseChord(spec) else { return }
        view?.perform(chord)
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
        // the editor names itself "Law Notes 1.7.0 (beta)"; its version is what this window shows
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
        effect.isHidden = value >= 1
        sidebar.setBackground(rgb: notesBackground, opacity: value)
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
        case #selector(moreTransparent(_:)): return !reduceTransparency && transparency.enabled && transparency.canIncreaseTransparency
        case #selector(lessTransparent(_:)): return !reduceTransparency && transparency.enabled && transparency.canDecreaseTransparency
        default: return true
        }
    }

    // MARK: closing

    private func editorLeft() {
        editorExited = true
        escalation?.cancel()
        window?.delegate = nil
        window?.close()
        NSApp.terminate(nil)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if editorExited || host == nil || host?.state == .idle { return .terminateNow }
        hangUpEditor()
        return .terminateCancel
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
                NSApp.terminate(nil)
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
        add(app, "Notes Folder…", #selector(notesFolder(_:)))
        app.addItem(.separator())
        app.addItem(NSMenuItem(title: "Hide Law Notes", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h"))
        app.addItem(.separator())
        add(app, "Quit Law Notes", #selector(quitEditor(_:)), "q")

        let file = submenu("File")
        add(file, "New Note", #selector(sendShortcut(_:)), "n", shortcut: "cmd+n")
        add(file, "Open Note…", #selector(sendShortcut(_:)), "o", shortcut: "cmd+o")
        add(file, "Save", #selector(sendShortcut(_:)), "s", shortcut: "cmd+s")
        file.addItem(.separator())
        add(file, "Add Space…", #selector(addSpace(_:)))
        file.addItem(.separator())
        add(file, "Close Pane", #selector(sendShortcut(_:)), "w", shortcut: "cmd+w")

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

        let help = submenu("Help")
        add(help, "Law Notes Help", #selector(sendShortcut(_:)), "?", shortcut: "ctrl+g")
        NSApp.mainMenu = bar
        NSApp.helpMenu = help
    }
}
