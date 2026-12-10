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
    private var tabsReportSeen = false          // OSC 7770 workspace tabs report has arrived this run
    private var tabsAssembler = TabsReportAssembler()
    private let sessionDirBase: String
    private var sessionDirPath: String = ""
    private static let tutorialTabKey = "\u{0}__lawnotes_tutorial__"
    private(set) var runningTutorial = false
    private var sessionSeq: UInt64 = 0
    private var restored = Set<String>()        // spaces whose saved tabs were loaded this session
    private var generation = 0
    private var pending: Space?
    private var pendingArguments: [String] = []
    private var persistNextSelection = true
    private struct PendingReorder {
        let spaceKey: String
        let expectedLiveIDs: [String]
        let slotTokens: [String]
        let commandSeq: UInt64
        let createdAt: Date
    }
    private var pendingReorder: PendingReorder?
    private struct PendingCloseOthers {
        let spaceKey: String
        let keepIDOrPath: String
        let keepID: String?
        let keepKey: String
        let commandSeq: UInt64
        let createdAt: Date
    }
    private var pendingCloseOthers: PendingCloseOthers?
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
        let homeDir = environment["HOME"] ?? NSHomeDirectory()
        self.sessionDirBase = homeDir + "/.cache/lawnotes/session-\(ProcessInfo.processInfo.processIdentifier)-\(UUID().uuidString.prefix(8))"
        terminal.onNoteReport = { [weak self] in self?.noteReported($0) }
        terminal.onTabsReport = { [weak self] in self?.tabsReported($0) }
        terminal.onOSCTooLong = { [weak self] in self?.tabsAssembler.reset() }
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
        let isTutorial = extraArguments.contains("--tutorial") || TabBook.key(space.folder) == TabBook.key(Self.tutorialFolder(environment: environment))
        if !isTutorial, let refusal = singleInstanceRefusal(bridge) {
            onSwitchBlocked(refusal)
            return
        }
        terminal.feed([0x1b, 0x63])               // a clean screen for the next editor
        openNote = nil
        reportSeen = false
        tabsReportSeen = false
        tabsAssembler.reset()
        var note: [String] = extraArguments
        if note.isEmpty {
            let candidates = [!isTutorial ? store.savedTabEntries(space.name).active : nil, space.last]
            for candidate in candidates.compactMap({ $0 }) {
                let path = space.folder + "/" + candidate
                if Self.relative(path, in: space.folder) != nil && Self.isRegularNoteFile(path) {
                    note = [path]
                    break
                }
            }
        }
        var env = bridge.editorEnvironment(environment)
        env["LAWNOTES_DIR"] = space.folder
        if !sessionDirPath.isEmpty {
            try? FileManager.default.removeItem(atPath: sessionDirPath)
            sessionDirPath = ""
        }
        let nextGen = generation + 1
        let nextSessionDir = "\(sessionDirBase)-g\(nextGen)"
        try? FileManager.default.removeItem(atPath: nextSessionDir)
        do {
            try FileManager.default.createDirectory(
                atPath: nextSessionDir,
                withIntermediateDirectories: true,
                attributes: [.posixPermissions: 0o700]
            )
        } catch {
            onError("couldn't create editor session folder: \(error.localizedDescription)")
        }
        sessionSeq = 0
        env["LAWNOTES_SESSION"] = nextSessionDir
        if let history = historyPath(for: space, primaryFolder: store.primaryFolder, environment: environment) {
            env["LAWNOTES_HISTORY"] = history
        }
        do {
            let s = try PTYSession.start(program: bridge.python, arguments: PythonBridge.flags + [bridge.repo + "/lawnotes.py"] + note,
                                         cols: terminal.cols, rows: terminal.rows, environment: env)
            session = s
            sessionDirPath = nextSessionDir
            running = space
            runningTutorial = isTutorial
            state = .running
            generation = nextGen
            useTabs(of: space, isTutorial: isTutorial)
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
            try? FileManager.default.removeItem(atPath: nextSessionDir)
            sessionDirPath = ""
            running = nil
            runningTutorial = false
            pendingReorder = nil
            state = .idle
            tabs.detachLiveIDs()
            onTabsChanged()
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
            if !sessionDirPath.isEmpty {
                try? FileManager.default.removeItem(atPath: sessionDirPath)
                sessionDirPath = ""
            }
            let wasTutorial = runningTutorial
            if let r = running { remember(r) }
            runningTutorial = false
            pendingReorder = nil
            if let next = pending {
                let nextArgs = pendingArguments
                let persist = persistNextSelection
                pending = nil
                pendingArguments = []
                persistNextSelection = true
                let target = nextArgs.contains("--tutorial") ? next : ((try? store.space(named: next.name)) ?? next)
                launch(target, extraArguments: nextArgs, persistSelection: persist)
                if state == .idle {
                    if wasTutorial && !nextArgs.contains("--tutorial") {
                        launchTutorial()
                    }
                    if state == .idle {
                        running = nil
                        onEditorExit()
                    }
                }
            } else {
                running = nil
                onEditorExit()
            }
        }
    }

    // MARK: switching

    /// Ask for another space. The editor in the way is asked to leave first; it saves on the way out.
    func switchTo(_ target: Space, force: Bool = false, extraArguments: [String] = [], persistSelection: Bool = true) {
        let targetIsTutorial = extraArguments.contains("--tutorial") || TabBook.key(target.folder) == TabBook.key(Self.tutorialFolder(environment: environment))
        if !targetIsTutorial && (state == .idle || runningTutorial) {
            if let refusal = singleInstanceRefusal(bridge) {
                onSwitchBlocked(refusal)
                return
            }
        }
        switch state {
        case .idle: launch(target, extraArguments: extraArguments, persistSelection: persistSelection)
        case .stopping:
            pending = target
            pendingArguments = extraArguments
            persistNextSelection = persistSelection
        case .running:
            if !force && runningTutorial == targetIsTutorial && running == target { return }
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

    func kill() {
        if !sessionDirPath.isEmpty {
            try? FileManager.default.removeItem(atPath: sessionDirPath)
            sessionDirPath = ""
        }
        session?.kill9()
    }

    // MARK: asking the editor for a note, and learning which one it shows

    nonisolated static func writeSpoolCommand(_ data: Data, to dirPath: String, name: String) -> Bool {
        let fm = FileManager.default
        guard fm.fileExists(atPath: dirPath) else { return false }
        let tmpPath = (dirPath as NSString).appendingPathComponent("." + name + ".tmp")
        let finalPath = (dirPath as NSString).appendingPathComponent(name)
        guard fm.createFile(atPath: tmpPath, contents: data, attributes: [.posixPermissions: 0o600]) else {
            return false
        }
        if Darwin.rename(tmpPath, finalPath) != 0 {
            try? fm.removeItem(atPath: tmpPath)
            return false
        }
        return true
    }

    private static func isRegularNoteFile(_ path: String) -> Bool {
        let resolved = URL(fileURLWithPath: path).resolvingSymlinksInPath()
        return (try? resolved.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true
    }

    private func ackReady(_ expectedSeq: UInt64, in report: TabsReport) -> Bool {
        guard let ack = report.ack else { return false }
        return ack >= expectedSeq
    }

    @discardableResult
    func sendSessionCommand(_ payload: [String: Any]) -> UInt64? {
        guard state == .running, let activeSession = session else { return nil }
        sessionSeq += 1
        let seq = sessionSeq
        let dirPath = sessionDirPath
        let rand = String(UUID().uuidString.prefix(8))
        let name = String(format: "fenced-%012llu-%@.json", seq, rand)
        do {
            var encoded = try JSONSerialization.data(withJSONObject: payload)
            encoded.append(0x0a)
            let packet = encoded
            activeSession.sendAfter { [weak self] in
                guard Self.writeSpoolCommand(packet, to: dirPath, name: name) else {
                    Task { @MainActor [weak self] in
                        self?.onError("couldn't send editor command")
                    }
                    return nil
                }
                return Array("\u{1b}[7770;\(seq)~".utf8)
            }
            return seq
        } catch {
            onError("couldn't send editor command: \(error.localizedDescription)")
            return nil
        }
    }

    private func dormantLiveInsertIndex(for entry: TabEntry) -> Int {
        let l = tabs.list
        guard let i = l.index(of: entry.key) else { return l.tabs.filter { !$0.id.isEmpty }.count }
        return l.tabs.prefix(i).filter { !$0.id.isEmpty }.count
    }

    /// Ask the editor to open or focus a note; running editors switch/open a tab via the per-instance session file.
    func requestNote(path: String) {
        if state == .running {
            pendingCloseOthers = nil
            let k = TabBook.key(path)
            let l = tabs.list
            if let i = l.index(of: k) {
                let entry = l.tabs[i]
                if !entry.id.isEmpty {
                    sendSessionCommand(["cmd": "switch_tab", "id": entry.id])
                } else {
                    sendSessionCommand(["cmd": "new_tab", "path": path, "pinned": entry.pinned, "index": dormantLiveInsertIndex(for: entry)])
                }
            } else {
                sendSessionCommand(["cmd": "open", "path": path, "new_tab": true])
            }
            return
        }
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

    /// The editor reports all open workspace tabs & badges via OSC 7770.
    private func tabsReported(_ data: Data) {
        guard let decoded = try? JSONDecoder().decode(TabsReport.self, from: data),
              let report = tabsAssembler.receive(decoded) else { return }
        tabsReportSeen = true
        reportSeen = true
        if let pending = pendingReorder {
            let reportIDs = report.tabs.map(\.id)
            if pending.spaceKey != tabs.current || Date().timeIntervalSince(pending.createdAt) > 2.0 {
                pendingReorder = nil
            } else if ackReady(pending.commandSeq, in: report) {
                if !report.wasRejected("reorder_tab", commandSeq: pending.commandSeq)
                    && pending.expectedLiveIDs == reportIDs {
                    tabs.applySlotOrder(pending.slotTokens)
                }
                pendingReorder = nil
            } else if Set(pending.expectedLiveIDs) != Set(reportIDs) {
                pendingReorder = nil
            }
        }
        let pinsToSync = tabs.applyReport(report)
        if let pending = pendingCloseOthers {
            if pending.spaceKey != tabs.current || Date().timeIntervalSince(pending.createdAt) > 10.0 {
                pendingCloseOthers = nil
            } else if ackReady(pending.commandSeq, in: report) {
                if !report.wasRejected("close_others", commandSeq: pending.commandSeq) {
                    let ids = Set(report.tabs.map(\.id))
                    let keys = Set(report.tabs.map { TabBook.key($0.path) })
                    let keptPresent = pending.keepID.map { ids.contains($0) } ?? keys.contains(pending.keepKey)
                    let othersRemoved = report.tabs.allSatisfy { tab in
                        let isKept = pending.keepID.map { tab.id == $0 } ?? (TabBook.key(tab.path) == pending.keepKey)
                        return isKept || tab.pinned
                    }
                    if keptPresent && othersRemoved {
                        tabs.closeDormantOthers(keeping: pending.keepIDOrPath)
                    }
                }
                pendingCloseOthers = nil
            }
        }
        saveTabs()
        onTabsChanged()
        for id in pinsToSync {
            sendSessionCommand(["cmd": "pin_tab", "id": id, "pinned": true])
        }
        if let running, let path = tabs.list.activePath, let rel = Self.relative(path, in: running.folder), rel != openNote {
            openNote = rel
            onNoteChanged()
        }
    }

    /// The editor reports the note its active pane shows (OSC 7, see LAWNOTES_REPORT_NOTE). A report joins the tab
    /// strip; an empty one (a list or help is up) changes nothing, so the sidebar keeps its highlight.
    private func noteReported(_ path: String) {
        reportSeen = true
        guard let running, !path.isEmpty, let rel = Self.relative(path, in: running.folder) else { return }
        if !tabsReportSeen {
            tabs.reported(path)
            saveTabs()
            onTabsChanged()
        }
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

    private func useTabs(of space: Space, isTutorial: Bool = false) {
        pendingReorder = nil
        pendingCloseOthers = nil
        if isTutorial {
            tabs.use(Self.tutorialTabKey)
            tabs.detachLiveIDs()
            onTabsChanged()
            return
        }
        tabs.use(space.name)
        if restored.insert(space.name).inserted {
            let saved = store.savedTabEntries(space.name)
            tabs.load(space: space.name, entries: saved.entries.map { (space.folder + "/" + $0.path, $0.pinned) },
                      active: saved.active.map { space.folder + "/" + $0 }) {
                Self.relative($0, in: space.folder) != nil && Self.isRegularNoteFile($0)
            }
        }
        tabs.detachLiveIDs()
        onTabsChanged()
    }

    private func saveTabs() {
        guard let space = running, !runningTutorial else { return }
        let l = tabs.list
        let savedEntries = l.tabs.compactMap { entry in
            Self.relative(entry.path, in: space.folder).map { SavedTab(path: $0, pinned: entry.pinned) }
        }
        let active = l.activePath.flatMap { Self.relative($0, in: space.folder) }
        try? mutate { try $0.setSavedTabs(space.name, entries: savedEntries, active: active) }
    }

    private func matchedTab(_ idOrPath: String) -> TabEntry? {
        let l = tabs.list
        let k = TabBook.key(idOrPath)
        guard let i = l.index(ofID: idOrPath) ?? l.index(of: k) else { return nil }
        return l.tabs[i]
    }

    func newTab() {
        guard state == .running else { return }
        pendingCloseOthers = nil
        sendSessionCommand(["cmd": "new_tab"])
    }

    /// The user picked a tab: switch instantly to a live tab or open a dormant one.
    func selectTab(_ idOrPath: String) {
        pendingCloseOthers = nil
        if let entry = matchedTab(idOrPath) {
            if !entry.id.isEmpty {
                sendSessionCommand(["cmd": "switch_tab", "id": entry.id])
            } else if state == .running {
                sendSessionCommand(["cmd": "new_tab", "path": entry.path, "pinned": entry.pinned, "index": dormantLiveInsertIndex(for: entry)])
            } else {
                requestNote(path: entry.path)
            }
            return
        }
        requestNote(path: idOrPath)
    }

    /// Close a tab by id or path; live tabs wait for Python OSC 7770 confirmation, dormant tabs drop locally.
    func closeTab(_ idOrPath: String) {
        guard let entry = matchedTab(idOrPath) else { return }
        pendingReorder = nil
        pendingCloseOthers = nil
        if state == .running && !entry.id.isEmpty {
            var payload: [String: Any] = ["cmd": "close_tab", "id": entry.id]
            if let folder = running?.folder, let nextDormant = tabs.list.tabs.first(where: {
                $0.id.isEmpty && $0.key != entry.key && Self.relative($0.path, in: folder) != nil && Self.isRegularNoteFile($0.path)
            }) {
                payload["fallback_path"] = nextDormant.path
                payload["fallback_pinned"] = nextDormant.pinned
            }
            sendSessionCommand(payload)
            return
        }
        let next = tabs.close(idOrPath)
        saveTabs()
        onTabsChanged()
        if let next {
            requestNote(path: next)
        }
    }

    func showTab(_ step: Int) {
        let l = tabs.list
        guard l.tabs.count > 1, let active = l.activeEntry, let idx = l.tabs.firstIndex(of: active) else { return }
        let targetIdx = ((idx + step) % l.tabs.count + l.tabs.count) % l.tabs.count
        let t = l.tabs[targetIdx]
        selectTab(t.id.isEmpty ? t.path : t.id)
    }

    func selectTabAt(index: Int) {
        let l = tabs.list
        guard !l.tabs.isEmpty else { return }
        let idx = (index == 8) ? (l.tabs.count - 1) : index
        guard idx >= 0 && idx < l.tabs.count else { return }
        let t = l.tabs[idx]
        selectTab(t.id.isEmpty ? t.path : t.id)
    }

    func pinTab(_ idOrPath: String) {
        guard let before = matchedTab(idOrPath) else { return }
        pendingReorder = nil
        pendingCloseOthers = nil
        if state == .running && !before.id.isEmpty {
            sendSessionCommand(["cmd": "pin_tab", "id": before.id, "pinned": !before.pinned])
            return
        }
        tabs.togglePin(idOrPath)
        saveTabs()
        onTabsChanged()
    }

    func reorderTab(_ idOrPath: String, to destinationIndex: Int) {
        guard let entry = matchedTab(idOrPath) else { return }
        pendingCloseOthers = nil
        if state == .running && !entry.id.isEmpty {
            var simulated = tabs.list.tabs
            guard let src = simulated.firstIndex(where: { $0.id == entry.id }) else { return }
            let pinCount = simulated.filter(\.pinned).count
            let low = entry.pinned ? 0 : pinCount
            let high = entry.pinned ? max(0, pinCount - 1) : max(pinCount, simulated.count - 1)
            let clamped = min(max(destinationIndex, low), high)
            let oldLiveIdx = simulated.filter({ !$0.id.isEmpty }).firstIndex(where: { $0.id == entry.id })
            let item = simulated.remove(at: src)
            simulated.insert(item, at: clamped)
            let newLiveIdx = simulated.filter({ !$0.id.isEmpty }).firstIndex(where: { $0.id == entry.id })
            if newLiveIdx != oldLiveIdx, let liveIdx = newLiveIdx {
                let expectedLiveIDs = simulated.filter { !$0.id.isEmpty }.map(\.id)
                let slotTokens = simulated.map { $0.id.isEmpty ? "key:" + $0.key : "id:" + $0.id }
                if let commandSeq = sendSessionCommand(["cmd": "reorder_tab", "id": entry.id, "index": liveIdx]) {
                    pendingReorder = PendingReorder(
                        spaceKey: tabs.current,
                        expectedLiveIDs: expectedLiveIDs,
                        slotTokens: slotTokens,
                        commandSeq: commandSeq,
                        createdAt: Date()
                    )
                } else {
                    pendingReorder = nil
                }
                return
            }
        }
        pendingReorder = nil
        tabs.reorder(idOrPath, to: destinationIndex)
        saveTabs()
        onTabsChanged()
    }

    func closeOtherTabs(keeping idOrPath: String) {
        guard let entry = matchedTab(idOrPath) else { return }
        pendingReorder = nil
        if state == .running {
            let commandSeq: UInt64?
            if !entry.id.isEmpty {
                commandSeq = sendSessionCommand(["cmd": "close_others", "id": entry.id])
            } else {
                _ = sendSessionCommand(["cmd": "new_tab", "path": entry.path, "pinned": entry.pinned])
                commandSeq = sendSessionCommand(["cmd": "close_others", "path": entry.path])
            }
            if let commandSeq {
                pendingCloseOthers = PendingCloseOthers(
                    spaceKey: tabs.current,
                    keepIDOrPath: idOrPath,
                    keepID: entry.id.isEmpty ? nil : entry.id,
                    keepKey: entry.key,
                    commandSeq: commandSeq,
                    createdAt: Date()
                )
            }
            return
        }
        pendingCloseOthers = nil
        tabs.closeOthers(keeping: idOrPath)
        saveTabs()
        onTabsChanged()
    }

    func duplicateTab(_ idOrPath: String) {
        guard let entry = matchedTab(idOrPath) else { return }
        pendingCloseOthers = nil
        if !entry.id.isEmpty {
            sendSessionCommand(["cmd": "duplicate_tab", "id": entry.id])
        } else {
            let openCmd: [String: Any] = [
                "cmd": "new_tab",
                "path": entry.path,
                "pinned": entry.pinned,
                "index": dormantLiveInsertIndex(for: entry),
            ]
            sendSessionCommand(["cmds": [openCmd, ["cmd": "duplicate_tab", "path": entry.path]]])
        }
    }

    /// After the sidebar's rescan: tabs whose notes are no longer in `listed` and no longer on disk are dropped.
    func pruneTabs(folder: String, listed: Set<String>) {
        var changed = false
        for space in store.spaces where TabBook.key(space.folder) == TabBook.key(folder) {
            let before = tabs.lists[space.name]?.tabs.count
            tabs.prune(space: space.name) { path in
                listed.contains(TabBook.key(path)) || Self.isRegularNoteFile(path)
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
        guard !runningTutorial, let note = openNote else { return }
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
