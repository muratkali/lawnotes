// Is there a newer Mac app? The decision is pure (Foundation only, headless-testable); the fetch is one quiet GET.
// The app takes exactly two things from the answer: a version number and a minimum macOS. Never a URL, text or
// command: the download page below is compiled in.
import Foundation

enum UpdateSite {
    static let manifestURL = URL(string: "https://raw.githubusercontent.com/muratkali/lawnotes/main/mac/latest.json")!
    static let downloadPage = URL(string: "https://tryversal.com/lawnotes")!
    static let maxManifestBytes = 4096
    static let interval: TimeInterval = 24 * 3600
}

/// "1.10.0" as [1, 10, 0]. Only ASCII digits, 1 to 6 per part, and a part count the caller names; anything else is nil.
func parseNumericVersion(_ text: String, parts: ClosedRange<Int>) -> [Int]? {
    let pieces = text.split(separator: ".", omittingEmptySubsequences: false)
    guard parts.contains(pieces.count) else { return nil }
    var numbers: [Int] = []
    for piece in pieces {
        guard (1...6).contains(piece.utf8.count), piece.utf8.allSatisfy({ $0 >= 0x30 && $0 <= 0x39 }),
              let n = Int(piece) else { return nil }
        numbers.append(n)
    }
    return numbers
}

/// -1, 0 or 1; a missing part counts as zero (so macOS 13 equals 13.0).
func compareVersions(_ a: [Int], _ b: [Int]) -> Int {
    for i in 0..<max(a.count, b.count) {
        let x = i < a.count ? a[i] : 0, y = i < b.count ? b[i] : 0
        if x != y { return x < y ? -1 : 1 }
    }
    return 0
}

enum NotNewer: String, Equatable, Sendable {
    case sameOrOlder = "same-or-older"
    case needsNewerMacOS = "needs-newer-macos"
    case skipped
}

enum UpdateDecision: Equatable, Sendable {
    case newer(String)
    case notNewer(NotNewer)
    case unusable
}

/// Decide from the manifest's bytes. `skipped` is a version the user chose to ignore (nil for a manual check).
/// Anything that is not a small JSON object with an `X.Y.Z` "version" (and, if present, a numeric
/// "minimum_macos" as `X.Y` or `X.Y.Z`) is `.unusable`. Unknown keys are ignored.
func decideUpdate(manifest: Data, current: String, macOS: String, skipped: String?) -> UpdateDecision {
    guard manifest.count <= UpdateSite.maxManifestBytes,
          let current = parseNumericVersion(current, parts: 3...3),
          let system = parseNumericVersion(macOS, parts: 2...3),
          let object = try? JSONSerialization.jsonObject(with: manifest),
          let dictionary = object as? [String: Any],
          let versionText = dictionary["version"] as? String,
          let version = parseNumericVersion(versionText, parts: 3...3)
    else { return .unusable }
    var minimum: [Int] = []
    if let raw = dictionary["minimum_macos"] {
        guard let text = raw as? String, let parsed = parseNumericVersion(text, parts: 2...3) else { return .unusable }
        minimum = parsed
    }
    guard compareVersions(version, current) > 0 else { return .notNewer(.sameOrOlder) }
    guard compareVersions(system, minimum) >= 0 else { return .notNewer(.needsNewerMacOS) }
    let shown = version.map(String.init).joined(separator: ".")
    if let skipped, let s = parseNumericVersion(skipped, parts: 3...3), compareVersions(s, version) == 0 {
        return .notNewer(.skipped)
    }
    return .newer(shown)
}

/// Whether the quiet check may run now: switched on (a missing preference means on), no LAWNOTES_NO_UPDATE, and
/// at least a day since the last attempt (a clock set back counts as due).
func automaticCheckDue(preference: Bool?, environmentOff: Bool, lastCheck: Date?, now: Date) -> Bool {
    if environmentOff || preference == false { return false }
    guard let lastCheck else { return true }
    let age = now.timeIntervalSince(lastCheck)
    return age < 0 || age >= UpdateSite.interval
}

/// One GET of the manifest: ephemeral session, no cookies, no cache, no credentials, no headers of ours, 10 seconds,
/// at most 4 KB read. nil on any failure.
func fetchManifest() async -> Data? {
    let configuration = URLSessionConfiguration.ephemeral
    configuration.httpCookieStorage = nil
    configuration.httpShouldSetCookies = false
    configuration.urlCache = nil
    configuration.urlCredentialStorage = nil
    configuration.requestCachePolicy = .reloadIgnoringLocalAndRemoteCacheData
    configuration.timeoutIntervalForRequest = 10
    configuration.timeoutIntervalForResource = 10
    configuration.waitsForConnectivity = false
    let session = URLSession(configuration: configuration)
    defer { session.finishTasksAndInvalidate() }
    var request = URLRequest(url: UpdateSite.manifestURL, cachePolicy: .reloadIgnoringLocalAndRemoteCacheData, timeoutInterval: 10)
    request.httpMethod = "GET"
    request.httpShouldHandleCookies = false
    do {
        let (bytes, response) = try await session.bytes(for: request)
        guard let http = response as? HTTPURLResponse, http.statusCode == 200,
              http.expectedContentLength <= Int64(UpdateSite.maxManifestBytes) else { return nil }
        var data = Data()
        for try await byte in bytes {
            data.append(byte)
            if data.count > UpdateSite.maxManifestBytes { return nil }
        }
        return data
    } catch {
        return nil
    }
}

// MARK: - Headless commands (they never touch the network or the window server)

private func decisionLine(_ value: [String: Any]) -> String {
    let data = (try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys])) ?? Data("null".utf8)
    return String(decoding: data, as: UTF8.self)
}

/// `--update-check CURRENT [MACOS] [--skipped VERSION]`: manifest bytes on stdin, the decision as JSON.
func updateCheckCommand(arguments: [String]) {
    var rest = arguments
    var skipped: String?
    if let i = rest.firstIndex(of: "--skipped"), i + 1 < rest.count {
        skipped = rest[i + 1]
        rest.removeSubrange(i...(i + 1))
    }
    guard let current = rest.first, rest.count <= 2 else { fail("usage: window --update-check CURRENT [MACOS] [--skipped VERSION]") }
    let macOS = rest.count == 2 ? rest[1] : "99.0"
    let decision = decideUpdate(manifest: readStandardInput(), current: current, macOS: macOS, skipped: skipped)
    switch decision {
    case .newer(let v): print(decisionLine(["decision": "newer", "version": v]))
    case .notNewer(let why): print(decisionLine(["decision": "not-newer", "reason": why.rawValue]))
    case .unusable: print(decisionLine(["decision": "unusable"]))
    }
}

/// `--update-due AGE_SECONDS|never [--pref true|false] [--env]`: prints true or false.
func updateDueCommand(arguments: [String]) {
    guard let age = arguments.first else { fail("usage: window --update-due AGE_SECONDS|never [--pref true|false] [--env]") }
    let now = Date(timeIntervalSince1970: 2_000_000_000)
    var last: Date?
    if age != "never" {
        guard let seconds = Double(age) else { fail("AGE_SECONDS must be a number or never") }
        last = now.addingTimeInterval(-seconds)
    }
    var preference: Bool?
    if let i = arguments.firstIndex(of: "--pref"), i + 1 < arguments.count { preference = arguments[i + 1] == "true" }
    print(automaticCheckDue(preference: preference, environmentOff: arguments.contains("--env"), lastCheck: last, now: now))
}
