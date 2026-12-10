// Note tabs: per space, the notes opened in this window. Pure (no AppKit), so `window --tabs` can test every rule.
//
// The editor says which note its active pane shows (OSC 7); a reported note joins the strip and becomes active.
// Closing a tab only takes it off the strip: the editor is never told, except to show the neighbour when the
// active tab goes.
import Foundation

struct ReportedTab: Codable, Equatable, Sendable {
    var id: String
    var path: String
    var title: String
    var dirty: Bool
    var pinned: Bool
    var paneCount: Int
    var examLeft: String
    var oscolaCount: Int
    var preview: String

    enum CodingKeys: String, CodingKey {
        case id, path, title, dirty, pinned, preview
        case paneCount = "pane_count"
        case examLeft = "exam_left"
        case oscolaCount = "oscola_count"
    }
}

struct TabsReport: Codable, Equatable, Sendable {
    var active: String
    var tabs: [ReportedTab]
    var gen: Int? = nil
    var part: Int? = nil
    var total: Int? = nil
    var rejected: Bool? = nil
    var rejectedCmds: [String]? = nil
    var rejectedSeqs: [String: UInt64]? = nil
    var ack: UInt64? = nil

    enum CodingKeys: String, CodingKey {
        case active, tabs, gen, part, total, rejected, ack
        case rejectedCmds = "rejected_cmds"
        case rejectedSeqs = "rejected_seqs"
    }

    /// Compare against `rejected_seqs` when present; valid because `EditorHost` keeps at most one in-flight command per kind (`pendingReorder` / `pendingCloseOthers`).
    func wasRejected(_ cmd: String, commandSeq: UInt64? = nil) -> Bool {
        guard rejected == true else { return false }
        if let seqs = rejectedSeqs, !seqs.isEmpty {
            guard let maxRej = seqs[cmd] else { return false }
            return commandSeq.map { $0 <= maxRej } ?? true
        }
        guard let cmds = rejectedCmds, !cmds.isEmpty else { return true }
        return cmds.contains(cmd)
    }
}

struct TabsReportAssembler: Sendable {
    private var currentGen: Int? = nil
    private var totalParts = 0
    private var activeID = ""
    private var isRejected = false
    private var rejectedCmdSet = Set<String>()
    private var rejectedSeqMap: [String: UInt64] = [:]
    private var pendingAck: UInt64? = nil
    private var chunks: [Int: [ReportedTab]] = [:]

    mutating func reset() {
        currentGen = nil
        totalParts = 0
        activeID = ""
        isRejected = false
        rejectedCmdSet.removeAll()
        rejectedSeqMap.removeAll()
        pendingAck = nil
        chunks.removeAll()
    }

    mutating func receive(_ report: TabsReport) -> TabsReport? {
        guard let gen = report.gen, let part = report.part, let total = report.total else {
            reset()
            return report
        }
        guard total > 0, total <= 64, part >= 0, part < total else {
            reset()
            return nil
        }
        if currentGen != gen || totalParts != total {
            currentGen = gen
            totalParts = total
            activeID = report.active
            isRejected = false
            rejectedCmdSet.removeAll()
            rejectedSeqMap.removeAll()
            pendingAck = nil
            chunks.removeAll()
        }
        if report.active != activeID {
            reset()
            return nil
        }
        isRejected = isRejected || (report.rejected == true)
        if let cmds = report.rejectedCmds {
            rejectedCmdSet.formUnion(cmds)
        }
        if let seqs = report.rejectedSeqs {
            for (cmd, seq) in seqs {
                rejectedSeqMap[cmd] = max(rejectedSeqMap[cmd] ?? 0, seq)
            }
        }
        if let ack = report.ack {
            pendingAck = max(pendingAck ?? 0, ack)
        }
        chunks[part] = report.tabs
        guard chunks.count == total else { return nil }
        var merged: [ReportedTab] = []
        for idx in 0..<total {
            guard let partTabs = chunks[idx] else { return nil }
            merged.append(contentsOf: partTabs)
        }
        let cmds = rejectedCmdSet.isEmpty ? nil : Array(rejectedCmdSet).sorted()
        let seqs = rejectedSeqMap.isEmpty ? nil : rejectedSeqMap
        let out = TabsReport(active: activeID, tabs: merged, rejected: isRejected ? true : nil, rejectedCmds: cmds, rejectedSeqs: seqs, ack: pendingAck)
        reset()
        return out
    }
}

struct TabEntry: Equatable, Sendable {
    var path: String
    var key: String           // the resolved path: two spellings of one file are one tab
    var id: String = ""       // Python tab id when reported via OSC 7770; empty when dormant / OSC 7 only
    var dirty: Bool = false
    var pinned: Bool = false
    var paneCount: Int = 1
    var examLeft: String = ""
    var oscolaCount: Int = 0
    var preview: String = ""

    var pillKey: String { id.isEmpty ? "k:" + key : "id:" + id }
}

struct TabList: Equatable, Sendable {
    var tabs: [TabEntry] = []
    var active: String?       // a key
    var activeID: String?     // live tab id when OSC 7770 is active
    fileprivate var stamps: [String: Int] = [:]   // key -> when it was last active; the lowest is dropped at the cap
    fileprivate var clock = 0

    func index(of key: String) -> Int? { tabs.firstIndex { $0.key == key } }
    func index(ofID id: String) -> Int? { !id.isEmpty ? tabs.firstIndex { $0.id == id } : nil }
    func matchIndex(_ idOrPathKey: String) -> Int? { index(ofID: idOrPathKey) ?? index(of: idOrPathKey) }
    var activeEntry: TabEntry? {
        if let aid = activeID, let e = tabs.first(where: { $0.id == aid }) { return e }
        return active.flatMap { k in tabs.first { $0.key == k } }
    }
    var activePath: String? { activeEntry?.path }

    fileprivate mutating func touch(_ key: String, id: String? = nil) {
        active = key
        activeID = id
        clock += 1
        stamps[key] = clock
    }
}

struct TabBook: Sendable {
    static let cap = 12

    private(set) var current = ""
    private(set) var lists: [String: TabList] = [:]

    var list: TabList { lists[current] ?? TabList() }

    static func key(_ path: String) -> String {
        URL(fileURLWithPath: path).resolvingSymlinksInPath().standardized.path
    }

    /// Switching space swaps to that space's list; every list is kept for the session.
    mutating func use(_ space: String) {
        current = space
        if lists[space] == nil { lists[space] = TabList() }
    }

    private mutating func edit(_ body: (inout TabList) -> Void) {
        var l = list
        body(&l)
        lists[current] = l
    }

    /// The editor reports a note: appended if absent, and active. Beyond the cap the least recently active tab goes.
    mutating func reported(_ path: String) {
        guard !path.isEmpty else { return }
        let k = Self.key(path)
        edit { l in
            if l.index(of: k) == nil {
                if l.tabs.count >= Self.cap, let oldest = l.tabs.min(by: { l.stamps[$0.key, default: 0] < l.stamps[$1.key, default: 0] }) {
                    l.tabs.removeAll { $0.key == oldest.key }
                    l.stamps[oldest.key] = nil
                }
                l.tabs.append(TabEntry(path: path, key: k))
            }
            l.touch(k)
        }
    }

    /// Make a tab that is on the strip the active one (without a report from the editor).
    mutating func activate(_ pathOrID: String) {
        let k = Self.key(pathOrID)
        edit { l in
            if let i = l.index(ofID: pathOrID) ?? l.index(of: k) {
                let entry = l.tabs[i]
                l.touch(entry.key, id: entry.id.isEmpty ? nil : entry.id)
            }
        }
    }

    /// Reset all live process IDs and transient live metadata on space switch or process restart.
    mutating func detachLiveIDs() {
        edit { l in
            for i in l.tabs.indices {
                l.tabs[i].id = ""
                l.tabs[i].dirty = false
                l.tabs[i].paneCount = 1
                l.tabs[i].examLeft = ""
                l.tabs[i].oscolaCount = 0
                l.tabs[i].preview = ""
            }
            l.activeID = nil
        }
    }

    /// Arrange the current tab strip to match confirmed slot tokens (`"id:<id>"` or `"key:<key>"`) before `applyReport`.
    mutating func applySlotOrder(_ slotTokens: [String]) {
        edit { l in
            var remaining = l.tabs
            var arranged: [TabEntry] = []
            for tok in slotTokens {
                if tok.hasPrefix("id:") {
                    let targetID = String(tok.dropFirst(3))
                    if let idx = remaining.firstIndex(where: { $0.id == targetID }) {
                        arranged.append(remaining.remove(at: idx))
                    }
                } else if tok.hasPrefix("key:") {
                    let targetKey = String(tok.dropFirst(4))
                    if let idx = remaining.firstIndex(where: { $0.id.isEmpty && $0.key == targetKey }) {
                        arranged.append(remaining.remove(at: idx))
                    }
                }
            }
            arranged.append(contentsOf: remaining)
            l.tabs = arranged
        }
    }

    /// Reconcile a full OSC 7770 workspace-tab report from Python while preserving dormant restored tabs and order.
    /// Live tabs always appear in Python's confirmed order with each ID matched at most once.
    /// Returns live IDs whose saved dormant pinned state should be synced back to Python.
    @discardableResult
    mutating func applyReport(_ report: TabsReport) -> [String] {
        var seenReportIDs = Set<String>()
        for r in report.tabs {
            guard !r.id.isEmpty, seenReportIDs.insert(r.id).inserted else { return [] }
        }
        if !report.active.isEmpty, !seenReportIDs.contains(report.active) {
            return []
        }
        var pinsToSync: [String] = []
        edit { l in
            var reportEntries: [TabEntry] = report.tabs.map { r in
                TabEntry(
                    path: r.path,
                    key: Self.key(r.path),
                    id: r.id,
                    dirty: r.dirty,
                    pinned: r.pinned,
                    paneCount: max(1, r.paneCount),
                    examLeft: r.examLeft,
                    oscolaCount: max(0, r.oscolaCount),
                    preview: r.preview
                )
            }
            var dormantPinned = Set(l.tabs.filter { $0.id.isEmpty && $0.pinned }.map(\.key))
            for entry in reportEntries where entry.pinned {
                dormantPinned.remove(entry.key)
            }
            for i in reportEntries.indices where !reportEntries[i].pinned {
                if dormantPinned.remove(reportEntries[i].key) != nil {
                    reportEntries[i].pinned = true
                    pinsToSync.append(reportEntries[i].id)
                }
            }

            enum Slot { case dormant(TabEntry), liveSlot }
            var byID = [String: TabEntry]()
            var idsByKey = [String: [String]]()
            for entry in reportEntries {
                byID[entry.id] = entry
                idsByKey[entry.key, default: []].append(entry.id)
            }
            let liveKeys = Set(reportEntries.map(\.key))
            var unclaimedIDs = Set(reportEntries.map(\.id))
            var slots: [Slot] = []
            var seenDormantKeys = Set<String>()

            for old in l.tabs {
                if old.id.isEmpty {
                    if let matchedID = idsByKey[old.key]?.first(where: { unclaimedIDs.contains($0) }) {
                        unclaimedIDs.remove(matchedID)
                        slots.append(.liveSlot)
                    } else if !liveKeys.contains(old.key), seenDormantKeys.insert(old.key).inserted {
                        slots.append(.dormant(old))
                    }
                } else if unclaimedIDs.remove(old.id) != nil, let matched = byID[old.id] {
                    if old.key != matched.key, matched.paneCount > 1,
                       !liveKeys.contains(old.key), seenDormantKeys.insert(old.key).inserted {
                        slots.append(.dormant(TabEntry(path: old.path, key: old.key, pinned: old.pinned)))
                    }
                    slots.append(.liveSlot)
                }
            }

            var liveCursor = 0
            var combined: [TabEntry] = []
            for slot in slots {
                switch slot {
                case .dormant(let entry):
                    combined.append(entry)
                case .liveSlot:
                    if liveCursor < reportEntries.count {
                        combined.append(reportEntries[liveCursor])
                        liveCursor += 1
                    }
                }
            }
            while liveCursor < reportEntries.count {
                combined.append(reportEntries[liveCursor])
                liveCursor += 1
            }

            let finalTabs = combined.filter(\.pinned) + combined.filter { !$0.pinned }
            l.tabs = finalTabs
            if !report.active.isEmpty, let activeEntry = finalTabs.first(where: { $0.id == report.active }) {
                l.touch(activeEntry.key, id: activeEntry.id)
            } else {
                l.activeID = nil
            }
        }
        return pinsToSync
    }

    /// Toggle pinned state and keep pinned tabs first.
    mutating func togglePin(_ pathOrID: String) {
        let k = Self.key(pathOrID)
        edit { l in
            guard let i = l.index(ofID: pathOrID) ?? l.index(of: k) else { return }
            l.tabs[i].pinned.toggle()
            l.tabs = l.tabs.filter(\.pinned) + l.tabs.filter { !$0.pinned }
        }
    }

    /// Reorder a tab within its pinned/unpinned partition.
    mutating func reorder(_ pathOrID: String, to destinationIndex: Int) {
        let k = Self.key(pathOrID)
        edit { l in
            guard let src = l.index(ofID: pathOrID) ?? l.index(of: k) else { return }
            let item = l.tabs[src]
            let pinCount = l.tabs.filter(\.pinned).count
            let low = item.pinned ? 0 : pinCount
            let high = item.pinned ? max(0, pinCount - 1) : max(pinCount, l.tabs.count - 1)
            let dest = min(max(destinationIndex, low), high)
            l.tabs.remove(at: src)
            l.tabs.insert(item, at: dest)
        }
    }

    /// Close dormant non-pinned tabs other than the given one; live tabs await Python confirmation.
    mutating func closeDormantOthers(keeping pathOrID: String) {
        let k = Self.key(pathOrID)
        edit { l in
            guard let keepIdx = l.index(ofID: pathOrID) ?? l.index(of: k) else { return }
            let keep = l.tabs[keepIdx]
            l.tabs.removeAll { $0 != keep && $0.id.isEmpty && !$0.pinned }
        }
    }

    /// Close all non-pinned tabs other than the given one; returns paths that were closed.
    @discardableResult
    mutating func closeOthers(keeping pathOrID: String) -> [String] {
        let k = Self.key(pathOrID)
        var removed: [String] = []
        edit { l in
            guard let keepIdx = l.index(ofID: pathOrID) ?? l.index(of: k) else { return }
            let keep = l.tabs[keepIdx]
            removed = l.tabs.enumerated().compactMap { idx, e in
                (idx != keepIdx && !e.pinned) ? e.path : nil
            }
            l.tabs.removeAll { $0 != keep && !$0.pinned }
            l.touch(keep.key, id: keep.id.isEmpty ? nil : keep.id)
        }
        return removed
    }

    func tabPath(at index: Int) -> String? {
        let l = list
        guard index >= 0 && index < l.tabs.count else { return nil }
        return l.tabs[index].path
    }

    func entry(at index: Int) -> TabEntry? {
        let l = list
        guard index >= 0 && index < l.tabs.count else { return nil }
        return l.tabs[index]
    }

    /// Take a tab off the strip. Returns the note the editor should show instead when the active tab was closed
    /// (the neighbour on the right, else on the left); nil when nothing needs asking, and for the last tab.
    @discardableResult
    mutating func close(_ pathOrID: String) -> String? {
        let k = Self.key(pathOrID)
        var next: String?
        edit { l in
            guard let i = l.index(ofID: pathOrID) ?? l.index(of: k) else { return }
            let removing = l.tabs.remove(at: i)
            if !l.tabs.contains(where: { $0.key == removing.key }) { l.stamps[removing.key] = nil }
            let wasActive = (!removing.id.isEmpty && l.activeID == removing.id) || (l.activeID == nil && l.active == removing.key)
            guard wasActive else { return }
            if l.tabs.isEmpty { l.active = nil; l.activeID = nil; return }
            let n = l.tabs[min(i, l.tabs.count - 1)]
            l.touch(n.key, id: n.id.isEmpty ? nil : n.id)
            next = n.path
        }
        return next
    }

    /// The neighbour of the active tab, wrapping round, for Show Next / Previous Tab.
    func neighbour(_ step: Int) -> String? {
        let l = list
        guard l.tabs.count > 1, let a = l.active, let i = l.index(of: a) else { return nil }
        return l.tabs[((i + step) % l.tabs.count + l.tabs.count) % l.tabs.count].path
    }

    /// Drop dormant tabs whose notes are gone (seen at the sidebar's rescan); keep live editor drafts until closed.
    mutating func prune(space: String, exists: (String) -> Bool) {
        guard var l = lists[space] else { return }
        let gone = l.tabs.filter { $0.id.isEmpty && !exists($0.path) }.map(\.key)
        if gone.isEmpty { return }
        l.tabs.removeAll { gone.contains($0.key) }
        for k in gone { l.stamps[k] = nil }
        if let aid = l.activeID, !l.tabs.contains(where: { $0.id == aid }) { l.activeID = nil }
        if let a = l.active, gone.contains(a) { l.active = nil }
        lists[space] = l
    }

    /// Restore a saved list (oldest first, the active one last in recency): missing notes are dropped and
    /// unpinned non-active tabs are evicted down to `cap` (pinned tabs and the active tab are never evicted).
    mutating func load(space: String, entries: [(path: String, pinned: Bool)], active: String?, exists: (String) -> Bool) {
        var l = TabList()
        for entry in entries where exists(entry.path) {
            let k = Self.key(entry.path)
            if l.index(of: k) == nil {
                l.tabs.append(TabEntry(path: entry.path, key: k, pinned: entry.pinned))
                l.stamps[k] = l.tabs.count
            }
        }
        let activeKey = active.map(Self.key)
        while l.tabs.count > Self.cap {
            if let dropIdx = l.tabs.firstIndex(where: { !$0.pinned && $0.key != activeKey }) {
                l.stamps[l.tabs.remove(at: dropIdx).key] = nil
            } else {
                break
            }
        }
        l.tabs = l.tabs.filter(\.pinned) + l.tabs.filter { !$0.pinned }
        l.clock = l.tabs.count
        if let a = activeKey, l.index(of: a) != nil { l.touch(a) }
        lists[space] = l
    }

    mutating func load(space: String, paths: [String], active: String?, exists: (String) -> Bool) {
        load(space: space, entries: paths.map { ($0, false) }, active: active, exists: exists)
    }

    // MARK: titles

    /// The file name without its extension; tabs that would read the same add folders, nearest first ("Tort/Duty").
    static func titles(_ tabs: [TabEntry]) -> [String] {
        func parts(_ p: String) -> [String] {
            var comps = p.split(separator: "/").map(String.init)
            if let last = comps.popLast() { comps.append((last as NSString).deletingPathExtension) }
            return comps
        }
        let all = tabs.map { parts($0.path) }
        return all.indices.map { i in
            var depth = 1
            while depth < all[i].count {
                let mine = all[i].suffix(depth).joined(separator: "/")
                if !all.indices.contains(where: { $0 != i && all[$0].suffix(depth).joined(separator: "/") == mine }) { break }
                depth += 1
            }
            return all[i].suffix(depth).joined(separator: "/")
        }
    }

    struct Item: Equatable, Sendable {
        var id: String = ""
        var path: String
        var title: String
        var active: Bool
        var dirty: Bool = false
        var pinned: Bool = false
        var paneCount: Int = 1
        var examLeft: String = ""
        var oscolaCount: Int = 0
        var preview: String = ""
        var key: String = ""

        var pillKey: String { id.isEmpty ? "k:" + (key.isEmpty ? TabBook.key(path) : key) : "id:" + id }
    }

    var items: [Item] {
        let l = list
        let titles = Self.titles(l.tabs)
        let hasActiveID = l.activeID.map { aid in l.tabs.contains { $0.id == aid } } ?? false
        return l.tabs.enumerated().map { idx, e in
            let isActive = hasActiveID ? (e.id == l.activeID) : (e.key == l.active)
            return Item(
                id: e.id,
                path: e.path,
                title: titles[idx],
                active: isActive,
                dirty: e.dirty,
                pinned: e.pinned,
                paneCount: e.paneCount,
                examLeft: e.examLeft,
                oscolaCount: e.oscolaCount,
                preview: e.preview,
                key: e.key
            )
        }
    }
}

// MARK: - `window --tabs`

private func jsonLine(_ value: Any) -> String {
    let data = (try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])) ?? Data("null".utf8)
    return String(decoding: data, as: UTF8.self)
}

struct TabLoadPayload: Decodable {
    struct Entry: Decodable { let path: String; let pinned: Bool? }
    let entries: [Entry]
    let active: String?
}

/// Lines on stdin: `space NAME`, `open PATH` (the editor reports a note), `active PATH`, `close PATH`, `click PATH`
/// (the user picks a tab: only a request), `next` / `prev`, `exists PATH 0|1` (then a rescan: notes that are gone
/// are pruned), `load JSON`, `show`. Each `show`, and the end, prints the current list as JSON; `requests` are the notes the
/// editor would be asked to show.
func tabsCommand() {
    var book = TabBook()
    book.use("main")
    var assembler = TabsReportAssembler()
    var lastAck: UInt64? = nil
    var lastRejected = false
    var lastRejectedCmds: [String] = []
    var lastRejectedSeqs: [String: UInt64] = [:]
    var lastReport: TabsReport? = nil
    var gone = Set<String>()
    var requests: [String] = []
    func show() {
        let tabs = book.items.map {
            ["id": $0.id, "path": $0.path, "title": $0.title, "active": $0.active,
             "dirty": $0.dirty, "pinned": $0.pinned, "paneCount": $0.paneCount,
             "examLeft": $0.examLeft, "oscolaCount": $0.oscolaCount] as [String: Any]
        }
        let all = book.lists.mapValues { $0.tabs.map(\.path) }
        var out: [String: Any] = ["space": book.current, "tabs": tabs, "requests": requests, "lists": all, "rejected": lastRejected, "rejected_cmds": lastRejectedCmds, "rejected_seqs": lastRejectedSeqs]
        if let lastAck { out["ack"] = lastAck }
        print(jsonLine(out))
    }
    for line in String(decoding: readStandardInput(), as: UTF8.self).split(separator: "\n") {
        let word = line.split(separator: " ", maxSplits: 1).map(String.init)
        guard let command = word.first else { continue }
        let rest = word.count > 1 ? word[1] : ""
        switch command {
        case "space": book.use(rest)
        case "detach": book.detachLiveIDs()
        case "open": book.reported(rest)
        case "report":
            if let r = try? JSONDecoder().decode(TabsReport.self, from: Data(rest.utf8)),
               let full = assembler.receive(r) {
                lastAck = full.ack ?? lastAck
                lastRejected = (full.rejected == true)
                lastRejectedCmds = full.rejectedCmds ?? []
                lastRejectedSeqs = full.rejectedSeqs ?? [:]
                lastReport = full
                book.applyReport(full)
            }
        case "active": book.activate(rest)
        case "pin": book.togglePin(rest)
        case "reorder":
            let parts = rest.split(separator: " ")
            if parts.count >= 2, let idx = Int(parts.last!) {
                let target = parts.dropLast().joined(separator: " ")
                book.reorder(target, to: idx)
            }
        case "closeothers": book.closeOthers(keeping: rest)
        case "close": if let n = book.close(rest) { requests.append(n) }
        case "click": requests.append(rest)
        case "next", "prev": if let n = book.neighbour(command == "next" ? 1 : -1) { requests.append(n) }
        case "exists":
            guard let flag = rest.last else { break }
            let path = String(rest.dropLast(2))
            if flag == "0" { gone.insert(path) } else { gone.remove(path) }
            for space in book.lists.keys { book.prune(space: space) { !gone.contains($0) } }
        case "load":
            if let p = try? JSONDecoder().decode(TabLoadPayload.self, from: Data(rest.utf8)) {
                book.load(space: book.current, entries: p.entries.map { ($0.path, $0.pinned ?? false) },
                          active: p.active) { !gone.contains($0) }
            }
        case "dropdest":
            let parts = rest.split(separator: " ")
            if parts.count >= 3, let src = Int(parts[0]), let dropX = Double(parts[1]) {
                let mids = parts.dropFirst(2).compactMap(Double.init)
                requests.append(String(TabsBar.dropDestination(src: src, midXs: mids, dropX: dropX)))
            }
        case "wasrejected":
            let parts = rest.split(separator: " ", maxSplits: 1).map(String.init)
            if parts.count == 2, let seq = UInt64(parts[1]) {
                requests.append((lastReport?.wasRejected(parts[0], commandSeq: seq) == true) ? "1" : "0")
            }
        case "show": show()
        default: break
        }
    }
    show()
}
