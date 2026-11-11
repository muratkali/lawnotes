// What the Mac app needs from the machine it runs on, decided without starting anything that could open a
// system dialog: whether real developer tools exist, and whether the notes are already open elsewhere.
import Foundation

struct OpenEditor: Equatable, Sendable {
    var pid: Int
    var terminal: String      // TERM_PROGRAM of the pane or window it runs in; "LawNotesWindow" for this app
}

/// The message for a second copy that must not start, or nil when nothing else has the notes open.
func singleInstanceRefusal(_ bridge: PythonBridge) -> String? {
    guard let other = bridge.openEditor() else { return nil }
    let place = other.terminal == "LawNotesWindow" ? "in another Law Notes window" : "in Terminal (or another terminal)"
    return "Law Notes is already open \(place). Two copies on the same notes could overwrite each other's changes, so this one will close. Quit the other copy first (Control+Q in it), then open Law Notes again."
}

enum DeveloperTools {
    /// A real git, or nil. /usr/bin/git on a Mac without developer tools is a stand-in that opens an "install
    /// developer tools" dialog when run, so it is never used and never run: only tools that are really there
    /// count. `LAWNOTES_APP_DEVTOOLS=none` pretends there are none (for tests).
    static func git(environment: [String: String]) -> String? {
        if environment["LAWNOTES_APP_DEVTOOLS"] == "none" { return nil }
        var candidates: [String] = []
        if let selected = selectedDeveloperDirectory() { candidates.append(selected + "/usr/bin/git") }
        candidates += ["/Library/Developer/CommandLineTools/usr/bin/git", "/opt/homebrew/bin/git", "/usr/local/bin/git"]
        return candidates.first { FileManager.default.isExecutableFile(atPath: $0) }
    }

    /// `xcode-select -p` is a real tool, not a stand-in: it only prints the chosen folder, or fails.
    private static func selectedDeveloperDirectory() -> String? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/xcode-select")
        p.arguments = ["-p"]
        let out = Pipe()
        p.standardOutput = out
        p.standardError = FileHandle.nullDevice
        do { try p.run() } catch { return nil }
        let data = out.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        guard p.terminationStatus == 0 else { return nil }
        let path = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        return path.hasPrefix("/") ? path : nil
    }

    /// Said once, in plain words, when there is no git: the editor then keeps no version history.
    static let noGitNotice = "Law Notes keeps older versions of your notes with a free Apple tool, git, which isn't on this Mac yet, so version history is off. Your notes are saved exactly as before. To turn history on, open Terminal, run  xcode-select --install  and open Law Notes again."
}

/// Sleep without Duration (macOS 13): the app supports macOS 12.
func pause(milliseconds: Int) async {
    try? await Task.sleep(nanoseconds: UInt64(max(0, milliseconds)) * 1_000_000)
}
