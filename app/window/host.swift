// The editor behind the window: one editor at a time, on the selected space. Switching space asks the
// running editor to leave (the same hang-up as closing the window, which saves) and starts the next one only
// after it has gone. No AppKit, so the headless `--spaces-run` drives exactly what the window drives.
import Foundation

@MainActor
final class EditorHost {
    enum State { case idle, running, stopping }

    let terminal: Terminal
    let bridge: PythonBridge
    let environment: [String: String]
    let stopTimeout: Int                          // milliseconds
    private(set) var store: SpacesStore
    private(set) var running: Space?
    private(set) var state = State.idle
    private(set) var session: PTYSession?
    private(set) var openNote: String?          // relative path of the note the editor shows (its own report; the screen only as a fallback)
    private(set) var tabs = TabBook()
    private var reportSeen = false              // the editor has reported a note this run: the screen is no longer read
    private var restored = Set<String>()        // spaces whose saved tabs were loaded this session
    private var generation = 0
    private var pending: Space?
    private var pendingArguments: [String] = []
    private var persistNextSelection = true
    private var stopTimer: Task<Void, Never>?

    var onOutput: () -> Void = {}
    var onSpaceStarted: (Space) -> Void = { _ in }
    var onEditorExit: () -> Void = {}             // the editor left and no switch was waiting
    var onSwitchBlocked: (String) -> Void = { _ in }
    var onNoteChanged: () -> Void = {}
    var onTabsChanged: () -> Void = {}
    var onError: (String) -> Void = { _ in }

    init(terminal: Terminal, bridge: PythonBridge, store: SpacesStore, environment: [String: String],
         stopTimeout: Int = 15_000) {
        self.terminal = terminal
        self.bridge = bridge
        self.store = store
        self.environment = environment
        self.stopTimeout = stopTimeout
        terminal.onNoteReport = { [weak self] in self?.noteReported($0) }
    }

    var home: String { environment["HOME"] ?? NSHomeDirectory() }

    static func tutorialFolder(environment: [String: String]) -> String {
        let home = environment["HOME"] ?? NSHomeDirectory()
        return home + "/Library/Application Support/lawnotes/tutorial"
    }

    static func tutorialSpace(environment: [String: String]) -> Space {
        Space(
            name: "Interactive Tutorial",
            folder: tutorialFolder(environment: environment),
            isPrimary: false,
            exists: true,
            last: "Start Here — Tutorial.md"
        )
    }

    // MARK: starting

    func launch(_ space: Space, extraArguments: [String] = [], persistSelection: Bool = true) {
        guard state == .idle else { return }
        terminal.feed([0x1b, 0x63])               // a clean screen for the next editor
        openNote = nil
        reportSeen = false
        useTabs(of: space)
        var note: [String] = extraArguments
        let isTutorial = extraArguments.contains("--tutorial") || space.folder == Self.tutorialFolder(environment: environment)
        if note.isEmpty, let last = space.last {
            let path = space.folder + "/" + last
            if FileManager.default.fileExists(atPath: path) { note = [path] }
        }
        var env = bridge.editorEnvironment(environment)
        env["LAWNOTES_DIR"] = space.folder
        if let history = historyPath(for: space, primaryFolder: store.primaryFolder, environment: environment) {
            env["LAWNOTES_HISTORY"] = history
        }
        do {
            let s = try PTYSession.start(program: bridge.python, arguments: PythonBridge.flags + [bridge.repo + "/lawnotes.py"] + note,
                                         cols: terminal.cols, rows: terminal.rows, environment: env)
            session = s
            running = space
            state = .running
            generation += 1
            let mine = generation
            let events = s.events
            Task { @MainActor [weak self] in
                for await event in events { self?.handle(event, generation: mine) }
            }
            if persistSelection && !isTutorial {
                try? mutate { try $0.select(space.name) }   // a damaged spaces file just means the choice isn't remembered
            }
            onSpaceStarted(space)
        } catch {
            onError("\(error)")
        }
    }

    func launchTutorial(reset: Bool = false) {
        let space = Self.tutorialSpace(environment: environment)
        let args = reset ? ["--tutorial", "--reset"] : ["--tutorial"]
        launch(space, extraArguments: args, persistSelection: false)
    }

    func switchToTutorial(reset: Bool = false) {
        let space = Self.tutorialSpace(environment: environment)
        let args = reset ? ["--tutorial", "--reset"] : ["--tutorial"]
        switchTo(space, force: true, extraArguments: args, persistSelection: false)
    }

    private func handle(_ event: PTYEvent, generation g: Int) {
        guard g == generation else { return }
        switch event {
        case .output(let data):
            terminal.feed([UInt8](data))
            if !terminal.replies.isEmpty { session?.send(terminal.replies); terminal.replies = [] }
            noteScreen()
            onOutput()
        case .exited:
            stopTimer?.cancel()
            session = nil
            state = .idle
            if let r = running { remember(r) }
            if let next = pending {
                let nextArgs = pendingArguments
                let persist = persistNextSelection
                pending = nil
                pendingArguments = []
                persistNextSelection = true
                let target = nextArgs.contains("--tutorial") ? next : ((try? store.space(named: next.name)) ?? next)
                launch(target, extraArguments: nextArgs, persistSelection: persist)
            } else {
                running = nil
                onEditorExit()
            }
        }
    }

    // MARK: switching

    /// Ask for another space. The editor in the way is asked to leave first; it saves on the way out.
    func switchTo(_ target: Space, force: Bool = false, extraArguments: [String] = [], persistSelection: Bool = true) {
        switch state {
        case .idle: launch(target, extraArguments: extraArguments, persistSelection: persistSelection)
        case .stopping:
            pending = target
            pendingArguments = extraArguments
            persistNextSelection = persistSelection
        case .running:
            if !force && running == target { return }
            pending = target
            pendingArguments = extraArguments
            persistNextSelection = persistSelection
            state = .stopping
            session?.hangUp()
            let timeout = stopTimeout
            stopTimer = Task { @MainActor [weak self] in
                await pause(milliseconds: timeout)
                guard !Task.isCancelled, let self, self.state == .stopping else { return }
                // never a second editor on top of one that has not left
                self.pending = nil
                self.state = .running
                self.onSwitchBlocked("Law Notes hasn't finished saving and closing “\(self.running?.name ?? "this space")”. It stays open; try again in a moment.")
            }
        }
    }

    /// Hang up for good (the window closing): the editor saves and the app can go.
    func hangUp() {
        pending = nil
        if state == .running { state = .stopping; session?.hangUp() } else if state == .idle { onEditorExit() }
    }

    func kill() { session?.kill9() }

    // MARK: asking the editor for a note, and learning which one it shows

    /// The editor's own mechanism: a request file it watches (see take_request / check_inbox in lawnotes.py).
    func requestNote(path: String) {
        let dir = home + "/.cache/lawnotes"
        let body: [String: Any] = ["note": path, "time": Date().timeIntervalSince1970]
        do {
            try FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
            let data = try JSONSerialization.data(withJSONObject: body)
            try data.write(to: URL(fileURLWithPath: dir + "/open-request.json"), options: .atomic)
        } catch {
            onError("couldn't ask the editor to open the note: \(error.localizedDescription)")
        }
    }

    /// The editor reports the note its active pane shows (OSC 7, see LAWNOTES_REPORT_NOTE). A report joins the tab
    /// strip; an empty one (a list or help is up) changes nothing, so the sidebar keeps its highlight.
    private func noteReported(_ path: String) {
        reportSeen = true
        guard let running, !path.isEmpty, let rel = Self.relative(path, in: running.folder) else { return }
        tabs.reported(path)
        saveTabs()
        onTabsChanged()
        if rel != openNote {
            openNote = rel
            onNoteChanged()
        }
    }

    /// `path` relative to `folder`, if it is a note inside it. The folder and the directory holding the note are
    /// resolved (a symlinked notes folder still matches); the note itself is not, so a symlinked note counts.
    static func relative(_ path: String, in folder: String) -> String? {
        let url = URL(fileURLWithPath: path)
        let name = url.lastPathComponent
        guard !name.hasPrefix("."), [".md", ".txt"].contains(where: { name.lowercased().hasSuffix($0) }) else { return nil }
        let base = TabBook.key(folder) + "/"
        let full = TabBook.key(url.deletingLastPathComponent().path) + "/" + name
        return full.hasPrefix(base) && full.count > base.count ? String(full.dropFirst(base.count)) : nil
    }

    // MARK: tabs

    private func useTabs(of space: Space) {
        tabs.use(space.name)
        if restored.insert(space.name).inserted {
            let saved = store.savedTabs(space.name)
            tabs.load(space: space.name, paths: saved.paths.map { space.folder + "/" + $0 },
                      active: saved.active.map { space.folder + "/" + $0 }) { FileManager.default.fileExists(atPath: $0) }
        }
        onTabsChanged()
    }

    private func saveTabs() {
        guard let space = running else { return }
        let l = tabs.list
        let rels = l.tabs.compactMap { Self.relative($0.path, in: space.folder) }
        let active = l.activePath.flatMap { Self.relative($0, in: space.folder) }
        try? mutate { try $0.setTabs(space.name, paths: rels, active: active) }
    }

    /// The user picked a tab: ask the editor for that note (it saves the one it is leaving).
    func selectTab(_ path: String) { requestNote(path: path) }

    /// Take a tab off the strip. The editor is only asked for something when the active tab goes: its neighbour.
    func closeTab(_ path: String) {
        let next = tabs.close(path)
        saveTabs()
        onTabsChanged()
        if let next { requestNote(path: next) }
    }

    func showTab(_ step: Int) {
        if let next = tabs.neighbour(step) { requestNote(path: next) }
    }

    /// After the sidebar's rescan: tabs whose notes are no longer in `listed` and no longer on disk are dropped.
    func pruneTabs(folder: String, listed: Set<String>) {
        var changed = false
        for space in store.spaces where TabBook.key(space.folder) == TabBook.key(folder) {
            let before = tabs.lists[space.name]?.tabs.count
            tabs.prune(space: space.name) { path in
                listed.contains(TabBook.key(path)) || FileManager.default.fileExists(atPath: path)
            }
            if tabs.lists[space.name]?.tabs.count != before { changed = true }
        }
        if changed { saveTabs(); onTabsChanged() }
    }

    /// Fallback only, for an editor that does not report (an older one): the status bar is the second row from the
    /// bottom, "Tort/Duty.md  ✓ saved ...". It cuts the name first in narrow windows and with split panes shows
    /// the left pane's note, which is why the report is preferred.
    private func noteScreen() {
        guard !reportSeen, let running, terminal.rows >= 3 else { return }
        let line = terminal.text(row: terminal.rows - 2).trimmingCharacters(in: .whitespaces)
        var name = line
        if let r = line.range(of: "  ") { name = String(line[..<r.lowerBound]) }
        let lower = name.lowercased()
        guard lower.hasSuffix(".md") || lower.hasSuffix(".txt"), !name.contains("│"), name != openNote,
              FileManager.default.fileExists(atPath: running.folder + "/" + name) else { return }
        openNote = name
        onNoteChanged()
    }

    private func remember(_ space: Space) {
        guard let note = openNote else { return }
        try? mutate { try $0.setLast(space.name, note: note) }
    }

    /// Changes to the spaces go through the host so it and the sidebar hold the same list.
    func mutate(_ body: (inout SpacesStore) throws -> Void) throws {
        var copy = store
        try body(&copy)
        store = copy
    }

    func replaceStore(_ fresh: SpacesStore) { store = fresh }
}
