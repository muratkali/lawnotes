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
    private(set) var openNote: String?          // relative path of the note the editor shows, as far as the screen says
    private var generation = 0
    private var pending: Space?
    private var stopTimer: Task<Void, Never>?

    var onOutput: () -> Void = {}
    var onSpaceStarted: (Space) -> Void = { _ in }
    var onEditorExit: () -> Void = {}             // the editor left and no switch was waiting
    var onSwitchBlocked: (String) -> Void = { _ in }
    var onNoteChanged: () -> Void = {}
    var onError: (String) -> Void = { _ in }

    init(terminal: Terminal, bridge: PythonBridge, store: SpacesStore, environment: [String: String],
         stopTimeout: Int = 15_000) {
        self.terminal = terminal
        self.bridge = bridge
        self.store = store
        self.environment = environment
        self.stopTimeout = stopTimeout
    }

    var home: String { environment["HOME"] ?? NSHomeDirectory() }

    // MARK: starting

    func launch(_ space: Space, extraArguments: [String] = []) {
        guard state == .idle else { return }
        terminal.feed([0x1b, 0x63])               // a clean screen for the next editor
        openNote = nil
        var note: [String] = extraArguments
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
            try? mutate { try $0.select(space.name) }   // a damaged spaces file just means the choice isn't remembered
            onSpaceStarted(space)
        } catch {
            onError("\(error)")
        }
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
                pending = nil
                launch((try? store.space(named: next.name)) ?? next)
            } else {
                running = nil
                onEditorExit()
            }
        }
    }

    // MARK: switching

    /// Ask for another space. The editor in the way is asked to leave first; it saves on the way out.
    func switchTo(_ target: Space, force: Bool = false) {
        switch state {
        case .idle: launch(target)
        case .stopping: pending = target
        case .running:
            if !force && running == target { return }
            pending = target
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

    /// The status bar is the second row from the bottom: "Tort/Duty.md  ✓ saved ...". Nothing in the editor
    /// reports its open note, so this reads the screen; with split panes it sees the left pane's note.
    private func noteScreen() {
        guard let running, terminal.rows >= 3 else { return }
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
