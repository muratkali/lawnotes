// Note tabs: per space, the notes opened in this window. Pure (no AppKit), so `window --tabs` can test every rule.
//
// The editor says which note its active pane shows (OSC 7); a reported note joins the strip and becomes active.
// Closing a tab only takes it off the strip: the editor is never told, except to show the neighbour when the
// active tab goes.
import Foundation

struct TabEntry: Equatable, Sendable {
    var path: String
    var key: String           // the resolved path: two spellings of one file are one tab
}

struct TabList: Equatable, Sendable {
    var tabs: [TabEntry] = []
    var active: String?       // a key
    fileprivate var stamps: [String: Int] = [:]   // key -> when it was last active; the lowest is dropped at the cap
    fileprivate var clock = 0

    func index(of key: String) -> Int? { tabs.firstIndex { $0.key == key } }
    var activePath: String? { active.flatMap { k in tabs.first { $0.key == k }?.path } }

    fileprivate mutating func touch(_ key: String) {
        active = key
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
    mutating func activate(_ path: String) {
        let k = Self.key(path)
        edit { l in if l.index(of: k) != nil { l.touch(k) } }
    }

    /// Take a tab off the strip. Returns the note the editor should show instead when the active tab was closed
    /// (the neighbour on the right, else on the left); nil when nothing needs asking, and for the last tab.
    @discardableResult
    mutating func close(_ path: String) -> String? {
        let k = Self.key(path)
        var next: String?
        edit { l in
            guard let i = l.index(of: k) else { return }
            l.tabs.remove(at: i)
            l.stamps[k] = nil
            guard l.active == k else { return }
            if l.tabs.isEmpty { l.active = nil; return }
            let n = l.tabs[min(i, l.tabs.count - 1)]
            l.touch(n.key)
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

    /// Drop the tabs whose notes are gone (seen at the sidebar's rescan). The active one going leaves none active.
    mutating func prune(space: String, exists: (String) -> Bool) {
        guard var l = lists[space] else { return }
        let gone = l.tabs.filter { !exists($0.path) }.map(\.key)
        if gone.isEmpty { return }
        l.tabs.removeAll { gone.contains($0.key) }
        for k in gone { l.stamps[k] = nil }
        if let a = l.active, gone.contains(a) { l.active = nil }
        lists[space] = l
    }

    /// Restore a saved list (oldest first, the active one last in recency): the cap applies and missing notes are dropped.
    mutating func load(space: String, paths: [String], active: String?, exists: (String) -> Bool) {
        var l = TabList()
        for p in paths where exists(p) {
            let k = Self.key(p)
            if l.index(of: k) == nil { l.tabs.append(TabEntry(path: p, key: k)); l.stamps[k] = l.tabs.count }
        }
        while l.tabs.count > Self.cap { l.stamps[l.tabs.removeFirst().key] = nil }
        l.clock = l.tabs.count
        if let a = active.map(Self.key), l.index(of: a) != nil { l.touch(a) }
        lists[space] = l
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
        var path: String
        var title: String
        var active: Bool
    }

    var items: [Item] {
        let l = list
        let titles = Self.titles(l.tabs)
        return l.tabs.enumerated().map { Item(path: $1.path, title: titles[$0], active: $1.key == l.active) }
    }
}

// MARK: - `window --tabs`

private func jsonLine(_ value: Any) -> String {
    let data = (try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])) ?? Data("null".utf8)
    return String(decoding: data, as: UTF8.self)
}

/// Lines on stdin: `space NAME`, `open PATH` (the editor reports a note), `active PATH`, `close PATH`, `click PATH`
/// (the user picks a tab: only a request), `next` / `prev`, `exists PATH 0|1` (then a rescan: notes that are gone
/// are pruned), `show`. Each `show`, and the end, prints the current list as JSON; `requests` are the notes the
/// editor would be asked to show.
func tabsCommand() {
    var book = TabBook()
    book.use("main")
    var gone = Set<String>()
    var requests: [String] = []
    func show() {
        let tabs = book.items.map { ["path": $0.path, "title": $0.title, "active": $0.active] as [String: Any] }
        let all = book.lists.mapValues { $0.tabs.map(\.path) }
        print(jsonLine(["space": book.current, "tabs": tabs, "requests": requests, "lists": all] as [String: Any]))
    }
    for line in String(decoding: readStandardInput(), as: UTF8.self).split(separator: "\n") {
        let word = line.split(separator: " ", maxSplits: 1).map(String.init)
        guard let command = word.first else { continue }
        let rest = word.count > 1 ? word[1] : ""
        switch command {
        case "space": book.use(rest)
        case "open": book.reported(rest)
        case "active": book.activate(rest)
        case "close": if let n = book.close(rest) { requests.append(n) }
        case "click": requests.append(rest)
        case "next", "prev": if let n = book.neighbour(command == "next" ? 1 : -1) { requests.append(n) }
        case "exists":
            guard let flag = rest.last else { break }
            let path = String(rest.dropLast(2))
            if flag == "0" { gone.insert(path) } else { gone.remove(path) }
            for space in book.lists.keys { book.prune(space: space) { !gone.contains($0) } }
        case "show": show()
        default: break
        }
    }
    show()
}
