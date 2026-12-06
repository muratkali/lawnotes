// Law Notes in its own native window: the editor runs on a pseudo-terminal and this draws it.
// Prototype, not wired into the installer. Build: swiftc -O app/window/*.swift -o window
//
//   window [--repo DIR] [--python PY] [note]   open the window, with its sidebar of spaces (inside the app
//                                    bundle, --repo and --python default to the editor and Python in the bundle)
//   window --render COLS ROWS        headless: terminal bytes on stdin, final grid on stdout
//          [--attrs] [--osc] [--chunk N] [--splits STEP]
//   window --keys                    headless: key names on stdin, the bytes each would send
//   window --run COLS ROWS <program> headless: run a program on a pty, script on stdin
//   window --run COLS ROWS --editor [note]   the same, running the editor exactly as the window would
//   window --tabs                    headless: the note-tab model, lines on stdin, JSON on stdout
//   window --devtools                headless: the git the app would use (or none), as JSON
//   window --update-config           headless: bundle/Sparkle update configuration as JSON
//   window --repo DIR --spaces ...   headless spaces commands (cli_spaces.swift)
//
// Files: model (screen model, no AppKit), keys (pure), pty (the process), view (AppKit), spaces (pure),
// host (the editor on the selected space), sidebar and app (AppKit), cli_spaces and this one (command line).
import AppKit
import Foundation

// MARK: - 5. Command line

func readStandardInput() -> Data { FileHandle.standardInput.readDataToEndOfFile() }

func fail(_ message: String) -> Never {
    FileHandle.standardError.write(Data((message + "\n").utf8))
    exit(2)
}

@MainActor
func dump(_ t: Terminal, attrs: Bool) -> String {
    var lines = (0..<t.rows).map { t.text(row: $0) }
    let c = t.cursorPosition
    lines.append("cursor \(c.row) \(c.col)")
    if attrs { for r in 0..<t.rows { lines += t.attributeRuns(row: r) } }
    return lines.joined(separator: "\n")
}

@MainActor
func render(arguments: [String]) {
    guard arguments.count >= 2, let cols = Int(arguments[0]), let rows = Int(arguments[1]), cols > 0, rows > 0 else {
        fail("usage: window --render COLS ROWS [--attrs] [--chunk N] [--splits STEP]")
    }
    var attrs = false, osc = false, chunk = 0, splitStep = 0
    var i = 2
    while i < arguments.count {
        switch arguments[i] {
        case "--attrs": attrs = true
        case "--osc": osc = true
        case "--chunk": i += 1; chunk = i < arguments.count ? Int(arguments[i]) ?? 0 : 0
        case "--splits": i += 1; splitStep = i < arguments.count ? Int(arguments[i]) ?? 0 : 0
        default: fail("unknown option \(arguments[i])")
        }
        i += 1
    }
    let bytes = [UInt8](readStandardInput())
    func run(_ pieces: [ArraySlice<UInt8>]) -> String {
        let t = Terminal(cols: cols, rows: rows)
        var reports: [String] = []
        t.onNoteReport = { reports.append("R " + $0) }
        t.onTabsReport = { if let s = String(data: $0, encoding: .utf8) { reports.append("T " + s) } }
        t.onOSCTooLong = { [weak t] in reports.append("O \(t?.oscTooLongCount ?? 0)") }
        for p in pieces { t.feed(Array(p)) }
        return ([dump(t, attrs: true)] + reports).joined(separator: "\n")
    }
    if splitStep > 0 {
        // Every way to cut the stream in two must give the screen the unbroken stream gives.
        let whole = run([bytes[...]])
        var checked = 0
        for cut in stride(from: 0, through: bytes.count, by: splitStep) {
            checked += 1
            if run([bytes[..<cut], bytes[cut...]]) != whole {
                print("splits differ at \(cut) of \(bytes.count)")
                exit(1)
            }
        }
        print("splits ok \(checked) of \(bytes.count)")
        return
    }
    let t = Terminal(cols: cols, rows: rows)
    var reports: [String] = []
    t.onNoteReport = { reports.append("R " + $0) }
    t.onTabsReport = { if let s = String(data: $0, encoding: .utf8) { reports.append("T " + s) } }
    t.onOSCTooLong = { reports.append("O \(t.oscTooLongCount)") }
    if chunk > 0 {
        for start in stride(from: 0, to: bytes.count, by: chunk) { t.feed(Array(bytes[start..<min(start + chunk, bytes.count)])) }
    } else {
        t.feed(bytes)
    }
    print(dump(t, attrs: attrs))
    if osc { for r in reports { print(r) } }   // the editor's note reports, one `R PATH` line each
}

func keys() {
    var appCursor = false
    let input = String(decoding: readStandardInput(), as: UTF8.self)
    for line in input.split(separator: "\n", omittingEmptySubsequences: true) {
        let spec = line.trimmingCharacters(in: .whitespaces)
        if spec.isEmpty || spec.hasPrefix("#") { continue }
        // text:, paste: and bpaste: (bracketed) take \n and \e as escapes, since a spec is one line
        func literal(_ s: Substring) -> String {
            String(s).replacingOccurrences(of: "\\n", with: "\n").replacingOccurrences(of: "\\e", with: "\u{1b}")
        }
        if spec.hasPrefix("text:") { print("\(spec) -> \(escapedASCII(Array(literal(spec.dropFirst(5)).utf8)))"); continue }
        if spec.hasPrefix("paste:") {
            print("\(spec) -> \(escapedASCII(pasteBytes(literal(spec.dropFirst(6)), bracketed: false)))"); continue
        }
        if spec.hasPrefix("bpaste:") {
            print("\(spec) -> \(escapedASCII(pasteBytes(literal(spec.dropFirst(7)), bracketed: true)))"); continue
        }
        if spec == "appcursor on" || spec == "appcursor off" { appCursor = spec.hasSuffix("on"); continue }
        guard let chord = parseChord(spec) else { print("\(spec) -> ?"); continue }
        switch encodeKey(chord, appCursor: appCursor) {
        case .bytes(let b): print("\(spec) -> \(b.isEmpty ? "(none)" : escapedASCII(b))")
        case .text: print("\(spec) -> (text)")
        case .paste: print("\(spec) -> (paste)")
        }
    }
}

/// Run a program on a pty without a window. The script on stdin: `wait MS`, `send ESCAPED`, `key SPEC`,
/// `resize COLS ROWS`, `hup`, `waitfor MS TEXT` (until TEXT is on the screen), `end` (print now, don't wait for
/// the program to exit). Prints the final screen, then `exit STATUS` (or `running`).
@MainActor
func runHeadless(arguments: [String]) async {
    guard arguments.count >= 3, let cols = Int(arguments[0]), let rows = Int(arguments[1]) else {
        fail("usage: window --run COLS ROWS program [args...]   or   --run COLS ROWS --editor [note]")
    }
    var program = arguments[2]
    var programArguments = Array(arguments.dropFirst(3))
    var environment: [String: String]?
    if program == "--editor" {
        let bridge = requireBridge()
        if let refusal = singleInstanceRefusal(bridge) { print("refused: \(refusal)"); exit(3) }
        program = bridge.python
        programArguments = PythonBridge.flags + [bridge.repo + "/lawnotes.py"] + programArguments
        environment = bridge.editorEnvironment(ProcessInfo.processInfo.environment)
    }
    let script = String(decoding: readStandardInput(), as: UTF8.self).split(separator: "\n").map(String.init)
    let terminal = Terminal(cols: cols, rows: rows)
    let session: PTYSession
    do {
        session = try PTYSession.start(program: program, arguments: programArguments, cols: cols, rows: rows, environment: environment)
    } catch { fail("\(error)") }
    var status: Int32?
    var waitForExit = true
    let events = session.events
    let reader = Task { @MainActor in
        for await event in events {
            switch event {
            case .output(let d):
                terminal.feed([UInt8](d))
                if !terminal.replies.isEmpty { session.send(terminal.replies); terminal.replies = [] }
            case .exited(let s): status = s
            }
        }
    }
    func unescape(_ s: String) -> [UInt8] {
        var out: [UInt8] = []
        let u = Array(s.utf8)
        var i = 0
        while i < u.count {
            if u[i] == 0x5c, i + 1 < u.count {
                i += 1
                switch u[i] {
                case 0x78 where i + 2 < u.count:
                    out.append(UInt8(String(decoding: u[(i + 1)...(i + 2)], as: UTF8.self), radix: 16) ?? 0)
                    i += 2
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
    await pause(milliseconds: 300)
    for line in script {
        let word = line.split(separator: " ", maxSplits: 1).map(String.init)
        guard let command = word.first else { continue }
        let rest = word.count > 1 ? word[1] : ""
        switch command {
        case "wait": await pause(milliseconds: Int(rest) ?? 100)
        case "send": session.send(unescape(rest))
        case "key":
            if let chord = parseChord(rest), case .bytes(let b) = encodeKey(chord, appCursor: terminal.modes.appCursor) { session.send(b) }
        case "resize":
            let n = rest.split(separator: " ").compactMap { Int($0) }
            if n.count == 2 { terminal.resize(cols: n[0], rows: n[1]); session.resize(cols: n[0], rows: n[1]) }
        case "hup": session.hangUp()
        case "waitfor":
            let parts = rest.split(separator: " ", maxSplits: 1).map(String.init)
            guard parts.count == 2, let limit = Int(parts[0]) else { break }
            for _ in 0..<(limit / 50) {
                if (0..<terminal.rows).contains(where: { terminal.text(row: $0).contains(parts[1]) }) { break }
                await pause(milliseconds: 50)
            }
        case "end": waitForExit = false
        default: break
        }
    }
    for _ in 0..<200 where status == nil && waitForExit { await pause(milliseconds: 50) }
    await pause(milliseconds: 100)
    print(dump(terminal, attrs: false))
    print(status.map { "exit \($0)" } ?? "running")
    if status == nil { session.kill9() }
    reader.cancel()
}

var arguments = Array(CommandLine.arguments.dropFirst())
var repo: String?
var python: String?
while let first = arguments.first, first == "--repo" || first == "--python" {
    guard arguments.count >= 2 else { fail("\(first) needs a value") }
    if first == "--repo" { repo = arguments[1] } else { python = arguments[1] }
    arguments.removeFirst(2)
}
@MainActor
func requireBridge() -> PythonBridge {
    if let repo { return PythonBridge(python: python ?? "/usr/bin/python3", repo: repo) }
    guard var bundled = PythonBridge.inBundle() else { fail("this needs --repo DIR, the folder holding lawnotes.py") }
    if let python { bundled.python = python }
    return bundled
}
switch arguments.first {
case "--render": render(arguments: Array(arguments.dropFirst()))
case "--keys": keys()
case "--run": await runHeadless(arguments: Array(arguments.dropFirst()))
case "--appearance": appearanceCommand()
case "--tabs": tabsCommand()
case "--palette": paletteCommand()
case "--devtools": devtoolsCommand()
case "--update-config": updateConfigCommand()
case "--spaces": spacesCommand(bridge: requireBridge(), arguments: Array(arguments.dropFirst()))
case "--spaces-run": await spacesRun(bridge: requireBridge(), arguments: Array(arguments.dropFirst()))
case "-h", "--help":
    print("usage: window --repo DIR [--python PY] [note]\n       window --render COLS ROWS [--attrs] [--chunk N] [--splits STEP]\n       window --keys\n       window --run COLS ROWS <program> [args...]|--editor [note]\n       window --tabs\n       window --palette\n       window --appearance\n       window --devtools\n       window --update-config\n       window --repo DIR --spaces list|primary|check|set-primary|add|rename|remove|select|move|last|tree|running\n       window --repo DIR --spaces-run COLS ROWS")
default:
    let bridge = requireBridge()
    ProcessInfo.processInfo.processName = "Law Notes"
    let app = NSApplication.shared
    let controller = AppController(bridge: bridge, startArguments: arguments)
    app.setActivationPolicy(.regular)
    app.delegate = controller
    app.run()
}

