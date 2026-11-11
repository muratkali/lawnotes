import Foundation

// MARK: - 2. Keys (pure: no AppKit, shared by the view and `--keys`)

struct Mods: OptionSet, Sendable {
    let rawValue: Int
    static let shift = Mods(rawValue: 1)
    static let option = Mods(rawValue: 2)
    static let control = Mods(rawValue: 4)
    static let command = Mods(rawValue: 8)
}

enum Key: Equatable, Sendable {
    case char(Unicode.Scalar)
    case up, down, left, right, home, end, pageUp, pageDown, forwardDelete
    case backspace, enter, tab, escape
    case function(Int)
}

struct Chord: Sendable {
    var key: Key
    var mods: Mods = []
}

enum Encoded: Equatable, Sendable {
    case bytes([UInt8])   // send these (empty: swallow the key)
    case text             // plain typing: leave it to the text input system, which handles dead keys and IMEs
    case paste            // paste the clipboard
}

private let ESC: UInt8 = 0x1b

/// Control-key byte for a character, as a terminal sends it.
private func controlByte(_ u: Unicode.Scalar) -> UInt8? {
    switch u.value {
    case 0x61...0x7a: return UInt8(u.value - 0x60)
    case 0x41...0x5a: return UInt8(u.value - 0x40)
    case 0x20, 0x40, 0x32: return 0
    case 0x5b, 0x33: return 0x1b
    case 0x5c, 0x34: return 0x1c
    case 0x5d, 0x35: return 0x1d
    case 0x5e, 0x36: return 0x1e
    case 0x5f, 0x2d, 0x2f, 0x37: return 0x1f
    case 0x38: return 0x7f
    default: return nil
    }
}

private func csiBytes(_ parts: String) -> [UInt8] { [ESC, 0x5b] + Array(parts.utf8) }

/// The Mac shortcuts, sent as the editor's own keys. Cmd+A has no editor command, so it is left out.
private func encodeCommand(_ chord: Chord) -> Encoded {
    let shift = chord.mods.contains(.shift)
    switch chord.key {
    case .char(let u):
        switch (Character(u).lowercased(), shift) {
        case ("s", false): return .bytes([0x13])               // save
        case ("f", false): return .bytes([0x06])               // find
        case ("g", false): return .bytes([ESC, 0x4f, 0x52])    // find again (F3)
        case ("z", false): return .bytes([0x1a])               // undo
        case ("z", true): return .bytes([0x19])                // redo
        case ("c", false): return .bytes([0x03])               // copy
        case ("x", false): return .bytes([0x18])               // cut
        case ("v", false): return .paste
        case ("w", false): return .bytes([ESC, 0x77])          // close pane (Option+W)
        case ("q", false): return .bytes([0x11])               // save and quit
        case ("n", false): return .bytes([0x0e])               // new note
        case ("o", false): return .bytes([0x0f])               // open note
        default: return .bytes([])
        }
    case .left: return .bytes([0x01])                          // start of line
    case .right: return .bytes([0x05])                         // end of line
    case .up: return .bytes(csiBytes("1;3A"))                  // top of the note
    case .down: return .bytes(csiBytes("1;3B"))                // bottom of the note
    default: return .bytes([])
    }
}

/// What xterm would send for a key; Option is Meta (Esc prefix) for letters and the editing keys, as the
/// Terminal profile did. Option with digits and symbols stays typing, so Option+3 still types # on a UK keyboard.
func encodeKey(_ chord: Chord, appCursor: Bool) -> Encoded {
    let mods = chord.mods
    if mods.contains(.command) { return encodeCommand(chord) }
    let shift = mods.contains(.shift), opt = mods.contains(.option), ctl = mods.contains(.control)
    let m = 1 + (shift ? 1 : 0) + (opt ? 2 : 0) + (ctl ? 4 : 0)
    func meta(_ b: [UInt8]) -> Encoded { .bytes(opt ? [ESC] + b : b) }
    func arrow(_ final: Character) -> Encoded {
        if m == 1 { return .bytes(appCursor ? [ESC, 0x4f] + Array(String(final).utf8) : csiBytes(String(final))) }
        return .bytes(csiBytes("1;\(m)\(final)"))
    }
    func tilde(_ n: Int) -> Encoded { .bytes(csiBytes(m == 1 ? "\(n)~" : "\(n);\(m)~")) }

    switch chord.key {
    case .up: return arrow("A")
    case .down: return arrow("B")
    case .right: return arrow("C")
    case .left: return arrow("D")
    case .home: return arrow("H")
    case .end: return arrow("F")
    case .pageUp: return tilde(5)
    case .pageDown: return tilde(6)
    case .forwardDelete: return tilde(3)
    case .function(let n):
        if (1...4).contains(n) {
            let f = Array("PQRS".utf8)[n - 1]
            return .bytes(m == 1 ? [ESC, 0x4f, f] : csiBytes("1;\(m)") + [f])
        }
        let codes = [5: 15, 6: 17, 7: 18, 8: 19, 9: 20, 10: 21, 11: 23, 12: 24]
        guard let code = codes[n] else { return .bytes([]) }
        return tilde(code)
    case .backspace: return meta([ctl ? 0x08 : 0x7f])
    case .enter:
        if opt { return .bytes([ESC, 0x0d]) }                       // Option+Enter: a new line under the same bullet
        return .bytes(shift ? csiBytes("13;2u") : [0x0d])           // Shift+Enter, as the profile maps it
    case .tab: return shift && !opt ? .bytes(csiBytes("Z")) : meta([0x09])
    case .escape: return meta([ESC])
    case .char(let u):
        if ctl {
            guard let b = controlByte(u) else { return .bytes([]) }
            return meta([b])
        }
        let isLetter = u.value < 0x80 && Character(u).isLetter
        if opt && isLetter {
            return .bytes([ESC] + Array((shift ? Character(u).uppercased() : String(Character(u))).utf8))
        }
        return .text
    }
}

/// "opt+x", "shift+opt+left", "cmd+s", "f5", "ctrl+g": the names `--keys` and the menus use.
func parseChord(_ spec: String) -> Chord? {
    var parts = spec.split(separator: "+", omittingEmptySubsequences: false).map(String.init)
    if spec.hasSuffix("+") && parts.count >= 2 { parts = Array(parts.dropLast(2)) + ["+"] }   // "cmd++"
    guard let name = parts.last, !name.isEmpty else { return nil }
    var mods: Mods = []
    for m in parts.dropLast() {
        switch m.lowercased() {
        case "shift": mods.insert(.shift)
        case "opt", "option", "alt": mods.insert(.option)
        case "ctrl", "control": mods.insert(.control)
        case "cmd", "command": mods.insert(.command)
        default: return nil
        }
    }
    let named: [String: Key] = [
        "up": .up, "down": .down, "left": .left, "right": .right, "home": .home, "end": .end,
        "pageup": .pageUp, "pgup": .pageUp, "pagedown": .pageDown, "pgdn": .pageDown,
        "delete": .forwardDelete, "backspace": .backspace, "enter": .enter, "return": .enter,
        "tab": .tab, "esc": .escape, "escape": .escape, "space": .char(" "),
    ]
    if let k = named[name.lowercased()] { return Chord(key: k, mods: mods) }
    if name.lowercased().hasPrefix("f"), let n = Int(name.dropFirst()), (1...12).contains(n) {
        return Chord(key: .function(n), mods: mods)
    }
    let scalars = Array(name.unicodeScalars)
    guard scalars.count == 1 else { return nil }
    return Chord(key: .char(scalars[0]), mods: mods)
}

/// The bytes for pasted text: wrapped in bracketed paste when the editor turned that on.
func pasteBytes(_ text: String, bracketed: Bool) -> [UInt8] {
    if bracketed {
        let safe = text.replacingOccurrences(of: "\u{1b}[201~", with: "")   // the text must not end the paste early
        return csiBytes("200~") + Array(safe.utf8) + csiBytes("201~")
    }
    let lines = text.replacingOccurrences(of: "\r\n", with: "\r").replacingOccurrences(of: "\n", with: "\r")
    return Array(lines.utf8)
}

/// A mouse report: SGR (1006) when the editor asked for it, else the old X10 form.
func mouseBytes(button: Int, col: Int, row: Int, pressed: Bool, sgr: Bool) -> [UInt8] {
    if sgr { return csiBytes("<\(button);\(col + 1);\(row + 1)\(pressed ? "M" : "m")") }
    let b = pressed ? button : 3
    func clamp(_ v: Int) -> UInt8 { UInt8(min(255, 32 + v)) }
    return [ESC, 0x5b, 0x4d, clamp(b), clamp(col + 1), clamp(row + 1)]
}

func escapedASCII(_ bytes: [UInt8]) -> String {
    var s = ""
    for b in bytes {
        switch b {
        case 0x0d: s += "\\r"
        case 0x0a: s += "\\n"
        case 0x09: s += "\\t"
        case 0x5c: s += "\\\\"
        case 0x20...0x7e: s.unicodeScalars.append(Unicode.Scalar(b))
        default: s += String(format: "\\x%02x", b)
        }
    }
    return s
}

