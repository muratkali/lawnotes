// Spaces: named notes folders, listed in the sidebar. Pure model (no AppKit), used by the sidebar and by
// `window --spaces ...`. What a notes folder is, and what is a note, comes from the repo's own Python
// (app/spaces_helper.py), never from rules written again here.
import Foundation

// MARK: - The editor's rules, asked of its own code

struct TreeNode: Codable, Equatable, Sendable {
    var name: String
    var kind: String          // "folder" or "note"
    var rel: String
    var path: String?
    var children: [TreeNode]?
}

struct Listing: Codable, Equatable, Sendable {
    var missing: Bool
    var children: [TreeNode]
}

extension Listing {
    /// Every note in the listing, as an absolute path.
    var notePaths: [String] {
        func walk(_ nodes: [TreeNode]) -> [String] {
            nodes.flatMap { $0.kind == "note" ? [$0.path].compactMap { $0 } : walk($0.children ?? []) }
        }
        return walk(children)
    }
}

struct FolderVerdict: Equatable, Sendable {
    var ok: Bool
    var text: String          // the cleaned folder, or the editor's reason for refusing it
}

struct PythonBridge: Sendable {
    var python = "/usr/bin/python3"
    var repo: String
    var helpers: String?          // Contents/Helpers of the Mac app: prebuilt spell and PDF helpers; nil when run from a checkout
    var bundled = false           // running from the app bundle: its own Python, no developer tools assumed

    /// Python without the user's PYTHON* variables, user site-packages or current folder, and without writing
    /// .pyc files (the bundle is never written to).
    static let flags = ["-B", "-I"]

    /// The editor's own version, as it names itself ("Law Notes CLI 1.7.0 (beta)"; the window shows only the number), from `lawnotes.py --version`.
    func version() -> String? {
        guard let data = run(["--version"], script: repo + "/lawnotes.py") else { return nil }
        let line = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        return line.isEmpty ? nil : line
    }

    private func run(_ args: [String], folder: String? = nil, script: String? = nil) -> Data? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: python)
        p.arguments = Self.flags + [script ?? repo + "/app/spaces_helper.py"] + args
        var env = Self.withoutPythonVariables(ProcessInfo.processInfo.environment)
        if let folder { env["LAWNOTES_DIR"] = folder }
        p.environment = env
        let out = Pipe()
        p.standardOutput = out
        p.standardError = FileHandle.nullDevice
        do { try p.run() } catch { return nil }
        let data = out.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        return p.terminationStatus == 0 ? data : nil
    }

    private func object(_ args: [String]) -> [String: Any]? {
        guard let data = run(args), let o = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        return o
    }

    static func withoutPythonVariables(_ env: [String: String]) -> [String: String] {
        env.filter { !$0.key.hasPrefix("PYTHON") }
    }

    /// What the editor is started with: no PYTHON* variables, the note report on, and in the app the three hooks that keep it from
    /// compiling helpers, running git when there is none, or reading the Terminal product's update message.
    func editorEnvironment(_ base: [String: String]) -> [String: String] {
        var env = Self.withoutPythonVariables(base)
        env["LAWNOTES_REPORT_NOTE"] = "1"   // the editor tells this window which note its active pane shows (OSC 7)
        env["LAWNOTES_REPORT_TABS"] = "1"   // the editor reports all open workspace tabs & badges (OSC 7770)
        guard bundled else { return env }
        if let helpers { env["LAWNOTES_HELPERS"] = helpers }
        env["LAWNOTES_GIT"] = DeveloperTools.git(environment: base) ?? ""
        env["LAWNOTES_NO_UPDATE_MESSAGE"] = "1"
        return env
    }

    /// The Python and editor inside this app's bundle, if this executable is in one.
    static func inBundle() -> PythonBridge? {
        guard let resources = Bundle.main.resourcePath else { return nil }
        let python = resources + "/python/bin/python3.12"
        let repo = resources + "/editor"
        guard FileManager.default.isExecutableFile(atPath: python),
              FileManager.default.fileExists(atPath: repo + "/lawnotes.py") else { return nil }
        return PythonBridge(python: python, repo: repo, helpers: Bundle.main.bundlePath + "/Contents/Helpers", bundled: true)
    }

    /// Whether an editor is already open on this Mac (the Terminal product's, or another window's).
    func openEditor() -> OpenEditor? {
        guard let o = object(["running"]), o["running"] as? Bool == true else { return nil }
        return OpenEditor(pid: o["pid"] as? Int ?? 0, terminal: o["terminal"] as? String ?? "")
    }

    /// notesdir.resolve(): the first space's folder, and why it is that one.
    func notesFolder() -> (folder: String, source: String)? {
        guard let o = object(["where"]), let f = o["folder"] as? String else { return nil }
        return (f, o["source"] as? String ?? "")
    }

    func check(_ folder: String) -> FolderVerdict {
        guard let o = object(["clean", folder]) else { return FolderVerdict(ok: false, text: "Law Notes' own checker did not answer") }
        if o["ok"] as? Bool == true { return FolderVerdict(ok: true, text: o["path"] as? String ?? folder) }
        return FolderVerdict(ok: false, text: o["reason"] as? String ?? "not a usable notes folder")
    }

    /// notesdir.record(): what the `lawnotes` command, the editor and the updater all read.
    func record(_ folder: String) -> FolderVerdict {
        guard let o = object(["record", folder]) else { return FolderVerdict(ok: false, text: "Law Notes' own checker did not answer") }
        if o["ok"] as? Bool == true { return FolderVerdict(ok: true, text: o["path"] as? String ?? folder) }
        return FolderVerdict(ok: false, text: o["reason"] as? String ?? "could not record the folder")
    }

    func listing(of folder: String) -> Listing? {
        guard let data = run(["tree", folder], folder: folder) else { return nil }
        return try? JSONDecoder().decode(Listing.self, from: data)
    }
}

// MARK: - The spaces file

struct SavedTab: Codable, Equatable, Sendable {
    var path: String
    var pinned: Bool = false
}

struct SpaceEntry: Codable, Equatable, Sendable {
    var name: String
    var folder: String?       // nil: the first space, whose folder is whatever notesdir says
    var last: String?         // the note open there last, relative to its folder
    var tabs: [String]?       // the notes open in this window's tab strip, relative to its folder
    var savedTabs: [SavedTab]?
    var activeTab: String?
}

struct SpacesFile: Codable, Equatable, Sendable {
    var version = 1
    var selected: String?
    var spaces: [SpaceEntry] = []
}

struct Space: Equatable, Sendable {
    var name: String
    var folder: String
    var isPrimary: Bool
    var exists: Bool
    var last: String?
}

enum SpacesError: Error, CustomStringConvertible, Equatable {
    case badName(String)
    case duplicate(String)
    case unknown(String)
    case refused(String)
    case damaged(String)
    case unwritable(String)
    case primary(String)

    var description: String {
        switch self {
        case .badName(let why): return why
        case .duplicate(let n): return "there is already a space called “\(n)”"
        case .unknown(let n): return "there is no space called “\(n)”"
        case .refused(let why): return why
        case .damaged(let path): return "\(path) is damaged, so it is left alone; fix or delete it and try again"
        case .unwritable(let why): return "couldn't save the list of spaces: \(why)"
        case .primary(let why): return why
        }
    }
}

struct SpacesStore {
    static let maxNameLength = 200
    let configDirectory: String
    private(set) var primaryFolder: String
    private(set) var file = SpacesFile()
    private(set) var damaged = false
    private let defaultPrimaryName: String

    var path: String { configDirectory + "/spaces.json" }

    /// configDirectory is ~/.config/lawnotes; primaryFolder is what notesdir.resolve() gives.
    init(configDirectory: String, primaryFolder: String) {
        self.configDirectory = configDirectory
        self.primaryFolder = primaryFolder
        let base = (primaryFolder as NSString).lastPathComponent
        defaultPrimaryName = base.isEmpty ? "Notes" : base
        if let data = FileManager.default.contents(atPath: path) {
            if let f = try? JSONDecoder().decode(SpacesFile.self, from: data) { file = f } else { damaged = true }
        }
        normalise()
    }

    /// The first space always exists, is first, and is the only one without a folder of its own.
    private mutating func normalise() {
        var primary = file.spaces.first { $0.folder == nil }
        var others = file.spaces.filter { $0.folder != nil }
        var seen = Set<String>()
        others = others.filter { seen.insert($0.name).inserted }
        if primary == nil { primary = SpaceEntry(name: defaultPrimaryName, folder: nil, last: nil) }
        if others.contains(where: { $0.name == primary!.name }) { primary!.name = defaultPrimaryName + " (notes folder)" }
        file.spaces = [primary!] + others
        if let s = file.selected, !file.spaces.contains(where: { $0.name == s }) { file.selected = nil }
    }

    mutating func updatePrimaryFolder(_ folder: String) { primaryFolder = folder }

    var spaces: [Space] {
        file.spaces.map { e in
            let folder = e.folder ?? primaryFolder
            var isDir: ObjCBool = false
            let exists = FileManager.default.fileExists(atPath: folder, isDirectory: &isDir) && isDir.boolValue
            return Space(name: e.name, folder: folder, isPrimary: e.folder == nil, exists: exists, last: e.last)
        }
    }

    var selected: Space { spaces.first { $0.name == file.selected } ?? spaces[0] }

    func space(named name: String) throws -> Space {
        guard let s = spaces.first(where: { $0.name == name }) else { throw SpacesError.unknown(name) }
        return s
    }

    static func validName(_ raw: String) throws -> String {
        let name = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        if name.isEmpty { throw SpacesError.badName("a space needs a name") }
        if name.unicodeScalars.contains(where: { $0.value < 0x20 || (0x7f...0x9f).contains($0.value) }) {
            throw SpacesError.badName("a name can't contain control characters")
        }
        if name.count > maxNameLength { throw SpacesError.badName("a name can be at most \(maxNameLength) characters") }
        return name
    }

    // MARK: changes (each one saves; a damaged file is never overwritten)

    private mutating func commit() throws {
        if damaged { throw SpacesError.damaged(path) }
        let enc = JSONEncoder()
        enc.outputFormatting = [.prettyPrinted, .sortedKeys]
        do {
            try FileManager.default.createDirectory(atPath: configDirectory, withIntermediateDirectories: true)
            try enc.encode(file).write(to: URL(fileURLWithPath: path), options: .atomic)
        } catch {
            throw SpacesError.unwritable((error as NSError).localizedFailureReason ?? error.localizedDescription)
        }
    }

    /// Runs a change on a copy and keeps it only if it saved.
    private mutating func change(_ body: (inout SpacesFile) throws -> Void) throws {
        let before = file
        do {
            try body(&file)
            try commit()
        } catch {
            file = before
            throw error
        }
    }

    mutating func add(name raw: String, folder: String, using bridge: PythonBridge) throws {
        let name = try Self.validName(raw)
        if file.spaces.contains(where: { $0.name == name }) { throw SpacesError.duplicate(name) }
        let verdict = bridge.check(folder)
        if !verdict.ok { throw SpacesError.refused(verdict.text) }
        try change { $0.spaces.append(SpaceEntry(name: name, folder: verdict.text, last: nil)) }
    }

    mutating func rename(_ old: String, to raw: String) throws {
        let name = try Self.validName(raw)
        guard let i = file.spaces.firstIndex(where: { $0.name == old }) else { throw SpacesError.unknown(old) }
        if name != old, file.spaces.contains(where: { $0.name == name }) { throw SpacesError.duplicate(name) }
        try change {
            $0.spaces[i].name = name
            if $0.selected == old { $0.selected = name }
        }
    }

    mutating func remove(_ name: String) throws {
        guard let i = file.spaces.firstIndex(where: { $0.name == name }) else { throw SpacesError.unknown(name) }
        if file.spaces[i].folder == nil { throw SpacesError.primary("the first space is your notes folder and can't be removed") }
        try change {
            $0.spaces.remove(at: i)    // only the entry: no file is touched
            if $0.selected == name { $0.selected = nil }
        }
    }

    /// Move a space to a new position (0 is the first space's, which stays first).
    mutating func move(_ name: String, to index: Int) throws {
        guard let i = file.spaces.firstIndex(where: { $0.name == name }) else { throw SpacesError.unknown(name) }
        if i == 0 { throw SpacesError.primary("the first space stays first") }
        let target = min(max(index, 1), file.spaces.count - 1)
        try change {
            let e = $0.spaces.remove(at: i)
            $0.spaces.insert(e, at: target)
        }
    }

    mutating func select(_ name: String) throws {
        guard file.spaces.contains(where: { $0.name == name }) else { throw SpacesError.unknown(name) }
        if file.selected == name { return }
        try change { $0.selected = name }
    }

    /// What the tab strip held for a space (relative paths), for the next launch.
    func savedTabs(_ name: String) -> (paths: [String], active: String?) {
        let e = file.spaces.first { $0.name == name }
        if let saved = e?.savedTabs, !saved.isEmpty {
            return (saved.map(\.path), e?.activeTab)
        }
        return (e?.tabs ?? [], e?.activeTab)
    }

    func savedTabEntries(_ name: String) -> (entries: [SavedTab], active: String?) {
        let e = file.spaces.first { $0.name == name }
        if let saved = e?.savedTabs, !saved.isEmpty {
            return (saved, e?.activeTab)
        }
        return ((e?.tabs ?? []).map { SavedTab(path: $0, pinned: false) }, e?.activeTab)
    }

    mutating func setTabs(_ name: String, paths: [String], active: String?) throws {
        try setSavedTabs(name, entries: paths.map { SavedTab(path: $0, pinned: false) }, active: active)
    }

    mutating func setSavedTabs(_ name: String, entries: [SavedTab], active: String?) throws {
        guard let i = file.spaces.firstIndex(where: { $0.name == name }) else { throw SpacesError.unknown(name) }
        let paths = entries.map(\.path)
        let hasPinned = entries.contains(where: \.pinned)
        let targetSaved: [SavedTab]? = (!entries.isEmpty && hasPinned) ? entries : nil
        if (file.spaces[i].tabs ?? []) == paths && file.spaces[i].savedTabs == targetSaved && file.spaces[i].activeTab == active { return }
        try change {
            $0.spaces[i].tabs = paths.isEmpty ? nil : paths
            $0.spaces[i].savedTabs = targetSaved
            $0.spaces[i].activeTab = active
        }
    }

    mutating func setLast(_ name: String, note: String?) throws {
        guard let i = file.spaces.firstIndex(where: { $0.name == name }) else { throw SpacesError.unknown(name) }
        if file.spaces[i].last == note { return }
        try change { $0.spaces[i].last = note }
    }
}

// MARK: - What two spaces must not share

/// The editor keeps one version history per Mac, in one git store that follows whichever notes folder is
/// open; two folders in one store would record each other's notes as deleted. Each extra folder gets its own.
func historyPath(for space: Space, primaryFolder: String, environment: [String: String]) -> String? {
    if space.isPrimary || (space.folder as NSString).standardizingPath == (primaryFolder as NSString).standardizingPath { return nil }
    let configured = environment["LAWNOTES_HISTORY"] ?? "~/Library/Application Support/lawnotes/history.git"
    let home = environment["HOME"] ?? NSHomeDirectory()
    let full = configured.hasPrefix("~") ? home + configured.dropFirst() : configured
    var hash: UInt64 = 0xcbf29ce484222325   // FNV-1a over the folder, so the name is stable
    for b in (space.folder as NSString).standardizingPath.utf8 { hash = (hash ^ UInt64(b)) &* 0x100000001b3 }
    let dir = (full as NSString).deletingLastPathComponent
    return dir + "/history-" + String(hash, radix: 16) + ".git"
}

func configDirectory(environment: [String: String]) -> String {
    (environment["HOME"] ?? NSHomeDirectory()) + "/.config/lawnotes"
}
