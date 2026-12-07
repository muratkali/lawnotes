// Headless commands for the spaces, for the tests: they use the same model and host as the sidebar and never
// touch the window server.
//
//   window --repo DIR --spaces list|primary|check DIR|set-primary DIR
//   window --repo DIR --spaces add NAME DIR|rename OLD NEW|remove NAME|select NAME|move NAME INDEX|last NAME [REL]|tree NAME
//   window --repo DIR --spaces-run COLS ROWS      the editor on the selected space; a script on stdin
import Foundation

private func json(_ value: Any) -> String {
    let data = (try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys, .prettyPrinted])) ?? Data("null".utf8)
    return String(decoding: data, as: UTF8.self)
}

private func describe(_ store: SpacesStore) -> [[String: Any]] {
    let selected = store.selected.name
    return store.spaces.map { s in
        var o: [String: Any] = ["name": s.name, "folder": s.folder, "primary": s.isPrimary, "exists": s.exists,
                                "selected": s.name == selected]
        if let l = s.last { o["last"] = l }
        return o
    }
}

@MainActor
func spacesCommand(bridge: PythonBridge, arguments a: [String]) {
    let env = ProcessInfo.processInfo.environment
    guard let notes = bridge.notesFolder() else { fail("the notes folder could not be worked out") }
    var store = SpacesStore(configDirectory: configDirectory(environment: env), primaryFolder: notes.folder)
    func need(_ n: Int) { if a.count < n + 1 { fail("missing arguments for \(a.first ?? "")") } }
    do {
        switch a.first {
        case "list": print(json(describe(store)))
        case "primary": print(json(["folder": notes.folder, "source": notes.source]))
        case "version": print(bridge.version() ?? "?")
        case "running":
            let refusal: Any = singleInstanceRefusal(bridge) ?? NSNull()
            print(json(["running": bridge.openEditor() != nil, "refusal": refusal]))
        case "check":
            need(1)
            let v = bridge.check(a[1])
            print(json(["ok": v.ok, "text": v.text]))
            if !v.ok { exit(1) }
        case "set-primary":
            need(1)
            let v = bridge.record(a[1])
            print(json(["ok": v.ok, "text": v.text]))
            if !v.ok { exit(1) }
        case "add": need(2); try store.add(name: a[1], folder: a[2], using: bridge); print("ok")
        case "rename": need(2); try store.rename(a[1], to: a[2]); print("ok")
        case "remove": need(1); try store.remove(a[1]); print("ok")
        case "select": need(1); try store.select(a[1]); print("ok")
        case "move": need(2); try store.move(a[1], to: Int(a[2]) ?? 1); print("ok")
        case "last": need(1); try store.setLast(a[1], note: a.count > 2 ? a[2] : nil); print("ok")
        case "tree":
            need(1)
            let space = try store.space(named: a[1])
            guard let l = bridge.listing(of: space.folder) else { fail("the editor's note list did not answer") }
            let data = (try? JSONEncoder().encode(l)) ?? Data()
            print(String(decoding: data, as: UTF8.self))
        default: fail("usage: window --spaces list|primary|check|set-primary|add|rename|remove|select|move|last|tree|version|running")
        }
    } catch {
        FileHandle.standardError.write(Data("\(error)\n".utf8))
        exit(1)
    }
}

/// Script lines: `wait MS`, `send ESCAPED`, `key SPEC`, `select NAME`, `open REL`, `tab REL`, `closetab REL`, `nexttab`,
/// `quit`. Ends with the screen and `space`, `note`, `tabs`, `state` lines (and `blocked:` if a switch was refused).
@MainActor
func spacesRun(bridge: PythonBridge, arguments a: [String]) async {
    guard a.count >= 2, let cols = Int(a[0]), let rows = Int(a[1]) else { fail("usage: window --spaces-run COLS ROWS") }
    let env = ProcessInfo.processInfo.environment
    if let refusal = singleInstanceRefusal(bridge) { print("refused: \(refusal)"); exit(3) }
    guard let notes = bridge.notesFolder() else { fail("the notes folder could not be worked out") }
    let store = SpacesStore(configDirectory: configDirectory(environment: env), primaryFolder: notes.folder)
    let terminal = Terminal(cols: cols, rows: rows)
    let stop = Int(env["LAWNOTES_WINDOW_STOP_MS"] ?? "") ?? 15000
    let host = EditorHost(terminal: terminal, bridge: bridge, store: store, environment: env, stopTimeout: stop)
    var blocked: String?
    var errors: [String] = []
    host.onSwitchBlocked = { blocked = $0 }
    host.onError = { errors.append($0) }
    host.launch(store.selected)
    func unescape(_ s: String) -> [UInt8] {
        var out: [UInt8] = []
        let u = Array(s.utf8)
        var i = 0
        while i < u.count {
            if u[i] == 0x5c, i + 1 < u.count {
                i += 1
                switch u[i] {
                case 0x72: out.append(0x0d)
                case 0x6e: out.append(0x0a)
                case 0x65: out.append(0x1b)
                default: out.append(u[i])
                }
            } else { out.append(u[i]) }
            i += 1
        }
        return out
    }
    let script = String(decoding: readStandardInput(), as: UTF8.self).split(separator: "\n").map(String.init)
    await pause(milliseconds: 300)
    for line in script {
        let word = line.split(separator: " ", maxSplits: 1).map(String.init)
        guard let command = word.first else { continue }
        let rest = word.count > 1 ? word[1] : ""
        switch command {
        case "wait": await pause(milliseconds: Int(rest) ?? 100)
        case "send": host.session?.send(unescape(rest))
        case "key":
            if let chord = parseChord(rest), case .bytes(let b) = encodeKey(chord, appCursor: terminal.modes.appCursor) { host.session?.send(b) }
        case "select":
            if let s = try? host.store.space(named: rest) { host.switchTo(s) } else { errors.append("no space \(rest)") }
        case "open":
            if let s = host.running { host.requestNote(path: s.folder + "/" + rest) }
        case "tab": if let s = host.running { host.selectTab(s.folder + "/" + rest) }
        case "closetab": if let s = host.running { host.closeTab(s.folder + "/" + rest) }
        case "pintab": if let s = host.running { host.pinTab(s.folder + "/" + rest) }
        case "reordertab":
            if let s = host.running, let sep = rest.lastIndex(of: " "),
               let idx = Int(rest[rest.index(after: sep)...]) {
                let rel = String(rest[..<sep])
                host.reorderTab(s.folder + "/" + rel, to: idx)
            }
        case "tutorial":
            host.switchToTutorial(reset: rest == "reset")
        case "closeothers": if let s = host.running { host.closeOtherTabs(keeping: s.folder + "/" + rest) }
        case "duplicatetab": if let s = host.running { host.duplicateTab(s.folder + "/" + rest) }
        case "nexttab": host.showTab(1)
        case "quit": host.hangUp()
        default: break
        }
    }
    await pause(milliseconds: 1200)
    print(dump(terminal, attrs: false))
    print("space \(host.running?.name ?? "-")")
    print("note \(host.openNote ?? "-")")
    let strip = host.tabs.items.map {
        ["path": $0.path, "title": $0.title, "active": $0.active, "pinned": $0.pinned, "dirty": $0.dirty, "pane_count": $0.paneCount] as [String: Any]
    }
    print("tabs " + ((try? JSONSerialization.data(withJSONObject: strip, options: [.sortedKeys])).map { String(decoding: $0, as: UTF8.self) } ?? "[]"))
    print("state \(host.state)")
    if let blocked { print("blocked: \(blocked)") }
    for e in errors { print("error: \(e)") }
    host.kill()
}

/// `window --appearance`: lines on stdin, answers on stdout (the transparency decisions, which are pure).
///   more|less OPACITY            the next opacity
///   effective on|off OPACITY reduce=0|1 full=0|1
///   surround|hairline #rrggbb    the frame colour round the card, and its thin line, for that notes background
///   dark bg=#rrggbb              light or dark text for that background
///   plain bg=default|N|#rrggbb reverse=0|1 base=#rrggbb       plain (may be see-through) or opaque
func appearanceCommand() {
    func colour(_ s: String) -> Color {
        if s == "default" { return .default }
        if s.hasPrefix("#"), let v = UInt32(s.dropFirst(), radix: 16) { return .rgb(UInt8(v >> 16 & 255), UInt8(v >> 8 & 255), UInt8(v & 255)) }
        return .indexed(UInt8(s) ?? 0)
    }
    for line in String(decoding: readStandardInput(), as: UTF8.self).split(separator: "\n") {
        let w = line.split(separator: " ").map(String.init)
        func field(_ key: String) -> String { w.first { $0.hasPrefix(key + "=") }.map { String($0.dropFirst(key.count + 1)) } ?? "" }
        switch w.first {
        case "more", "less":
            var t = Transparency(enabled: true, opacity: Double(w.dropFirst().first ?? "") ?? 0.85)
            if w[0] == "more" { t.moreTransparent() } else { t.lessTransparent() }
            print(String(format: "%.2f", t.opacity))
        case "effective":
            let t = Transparency(enabled: w.count > 1 && w[1] == "on", opacity: Double(w.count > 2 ? w[2] : "") ?? 0.85)
            print(String(format: "%.2f", t.effective(reduceTransparency: field("reduce") == "1", fullScreen: field("full") == "1")))
        case "plain":
            var pen = Pen(fg: .default, bg: colour(field("bg")), attrs: [])
            if field("reverse") == "1" { pen.attrs.insert(.reverse) }
            let base = UInt32(field("base").dropFirst(), radix: 16) ?? Palette.defaultBackground
            print(isPlainBackground(pen, base: base) ? "plain" : "opaque")
        case "surround", "hairline":
            let base = UInt32(w.count > 1 ? w[1].dropFirst() : "", radix: 16) ?? 0
            print(String(format: "#%06x", w[0] == "surround" ? surroundColour(of: base) : hairlineColour(of: base)))
        case "dark":
            print(isDarkBackground(UInt32(field("bg").dropFirst(), radix: 16) ?? 0) ? "dark" : "light")
        default: print("?")
        }
    }
}

/// `window --devtools`: the git the editor would be given, and what the user is told when there is none.
func devtoolsCommand() {
    let git = DeveloperTools.git(environment: ProcessInfo.processInfo.environment)
    let notice: Any = git == nil ? DeveloperTools.noGitNotice : NSNull()
    print(json(["git": (git as Any?) ?? NSNull(), "notice": notice]))
}
