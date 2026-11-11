// Law Notes in its own native window: the editor runs on a pseudo-terminal and this draws it.
// Prototype, not wired into the installer. Build: swiftc -O -swift-version 6 app/window.swift -o window
//
//   window <program> [args...]       open the window and run the program in it
//   window --render COLS ROWS        headless: terminal bytes on stdin, final grid on stdout
//          [--attrs] [--chunk N] [--splits STEP]
//   window --keys                    headless: key names on stdin, the bytes each would send
//   window --run COLS ROWS <program> headless: run a program on a pty, script on stdin
//
// Layers, kept apart: 1 screen model (no AppKit), 2 key encoding (pure), 3 process on a pty,
// 4 view and menus (AppKit), 5 command line.
import AppKit
import Foundation

// MARK: - 1. Screen model

enum Color: Equatable, Sendable {
    case `default`
    case indexed(UInt8)
    case rgb(UInt8, UInt8, UInt8)
}

struct Attrs: OptionSet, Sendable {
    let rawValue: UInt8
    static let bold = Attrs(rawValue: 1)
    static let dim = Attrs(rawValue: 2)
    static let italic = Attrs(rawValue: 4)
    static let underline = Attrs(rawValue: 8)
    static let reverse = Attrs(rawValue: 16)
    static let strike = Attrs(rawValue: 32)
}

struct Pen: Equatable, Sendable {
    var fg = Color.default
    var bg = Color.default
    var attrs: Attrs = []
}

struct Cell: Equatable, Sendable {
    var text = ""          // empty is a blank; a base character plus any combining marks
    var width: UInt8 = 1   // 2: first half of a wide character; 0: its second half
    var pen = Pen()
}

enum CursorShape: Sendable { case block, underline, bar }
enum MouseMode: Int, Comparable, Sendable {
    case off, press, drag, any
    static func < (a: MouseMode, b: MouseMode) -> Bool { a.rawValue < b.rawValue }
}

struct Frame: Sendable {
    var cells: [Cell]
    var cols: Int
    var rows: Int
    var x: Int
    var y: Int
    var cursorVisible: Bool
    var cursorShape: CursorShape
}

enum Palette {
    static let defaultForeground: UInt32 = 0xffd7d7   // the editor's NERV text and background (xterm 224, 52)
    static let defaultBackground: UInt32 = 0x5f0000
    static let cursor: UInt32 = 0xff8700
    private static let base: [UInt32] = [
        0x000000, 0xcd0000, 0x00cd00, 0xcdcd00, 0x0000ee, 0xcd00cd, 0x00cdcd, 0xe5e5e5,
        0x7f7f7f, 0xff0000, 0x00ff00, 0xffff00, 0x5c5cff, 0xff00ff, 0x00ffff, 0xffffff,
    ]
    static func rgb(index i: Int) -> UInt32 {
        if i < 16 { return base[i] }
        if i < 232 {
            let n = i - 16
            let level = [0, 95, 135, 175, 215, 255]
            return UInt32(level[n / 36]) << 16 | UInt32(level[(n / 6) % 6]) << 8 | UInt32(level[n % 6])
        }
        let g = UInt32(8 + 10 * (i - 232))
        return g << 16 | g << 8 | g
    }
}

@MainActor
final class Terminal {
    struct Modes {
        var appCursor = false, autowrap = true, origin = false, insert = false
        var cursorVisible = true, bracketedPaste = false, sgrMouse = false, sync = false
        var mouse1000 = false, mouse1002 = false, mouse1003 = false
        var mouse: MouseMode { mouse1003 ? .any : mouse1002 ? .drag : mouse1000 ? .press : .off }
    }
    private struct Saved {
        var x = 0, y = 0, wrapPending = false, origin = false
        var pen = Pen()
    }
    private enum State { case ground, escape, escapeInter, csi, string, stringEsc }

    private(set) var cols: Int
    private(set) var rows: Int
    private(set) var cells: [Cell]
    private(set) var x = 0
    private(set) var y = 0
    private(set) var modes = Modes()
    private(set) var cursorShape = CursorShape.block
    private(set) var inAlternateScreen = false
    private(set) var frozen: Frame?
    private(set) var frozenSince = Date.distantPast
    var replies: [UInt8] = []     // answers to CSI 6n, CSI c: the owner sends them to the program
    var onBell: (() -> Void)?

    private var stash: [Cell] = []   // the main screen while the alternate one is shown
    private var pen = Pen()
    private var saved = Saved()
    private var wrapPending = false
    private var top = 0
    private var bottom: Int
    private var tabs: [Bool]
    private var state = State.ground
    private var paramBytes: [UInt8] = []
    private var inter: [UInt8] = []
    private var utf8Need = 0, utf8Acc: UInt32 = 0, utf8Min: UInt32 = 0
    private var lastPrinted: Unicode.Scalar?

    init(cols: Int, rows: Int) {
        self.cols = max(1, cols)
        self.rows = max(1, rows)
        self.cells = Array(repeating: Cell(), count: self.cols * self.rows)
        self.bottom = self.rows - 1
        self.tabs = Terminal.defaultTabs(self.cols)
    }

    private static func defaultTabs(_ n: Int) -> [Bool] { (0..<n).map { $0 % 8 == 0 && $0 > 0 } }

    /// What to draw: the frame held back while the program is mid-update (mode 2026), else the live screen.
    var display: Frame { frozen ?? liveFrame }
    var liveFrame: Frame {
        Frame(cells: cells, cols: cols, rows: rows, x: x, y: y, cursorVisible: modes.cursorVisible, cursorShape: cursorShape)
    }
    func expireSync() { frozen = nil }

    // MARK: input

    func feed(_ bytes: [UInt8]) {
        for b in bytes { step(b) }
    }

    private func step(_ b: UInt8) {
        switch state {
        case .ground: ground(b)
        case .escape: escape(b)
        case .escapeInter:
            if b >= 0x20 && b <= 0x2f { inter.append(b) }
            else if b >= 0x30 && b <= 0x7e {
                if inter.first == 0x23 && b == 0x38 { // ESC # 8: fill with E
                    for i in cells.indices { cells[i] = Cell(text: "E", width: 1, pen: Pen()) }
                }
                state = .ground
            } else if b == 0x1b { state = .escape } else if b < 0x20 { control(b) } else { state = .ground }
        case .csi: csi(b)
        case .string:
            if b == 0x07 || b == 0x18 || b == 0x1a { state = .ground } else if b == 0x1b { state = .stringEsc }
        case .stringEsc:
            if b == 0x5c { state = .ground } else { state = .escape; escape(b) }
        }
    }

    private func ground(_ b: UInt8) {
        if utf8Need > 0 {
            if b & 0xc0 == 0x80 {
                utf8Acc = utf8Acc << 6 | UInt32(b & 0x3f)
                utf8Need -= 1
                if utf8Need == 0 {
                    if utf8Acc >= utf8Min, let s = Unicode.Scalar(utf8Acc) { put(s) } else { put("\u{fffd}") }
                }
                return
            }
            utf8Need = 0
            put("\u{fffd}")   // cut short: show it, then read this byte afresh
        }
        switch b {
        case 0x00...0x1f: control(b)
        case 0x20...0x7e: put(Unicode.Scalar(b))
        case 0x7f: break
        case 0xc2...0xdf: utf8Need = 1; utf8Acc = UInt32(b & 0x1f); utf8Min = 0x80
        case 0xe0...0xef: utf8Need = 2; utf8Acc = UInt32(b & 0x0f); utf8Min = 0x800
        case 0xf0...0xf4: utf8Need = 3; utf8Acc = UInt32(b & 0x07); utf8Min = 0x10000
        default: put("\u{fffd}")
        }
    }

    private func control(_ b: UInt8) {
        switch b {
        case 0x07: onBell?()
        case 0x08: wrapPending = false; if x > 0 { x -= 1 }
        case 0x09: wrapPending = false; x = nextTab(from: x)
        case 0x0a, 0x0b, 0x0c: wrapPending = false; index()
        case 0x0d: wrapPending = false; x = 0
        case 0x1b: state = .escape
        case 0x18, 0x1a: state = .ground
        default: break
        }
    }

    private func escape(_ b: UInt8) {
        switch b {
        case 0x1b: break
        case 0x00...0x1a, 0x1c...0x1f: control(b); if b == 0x18 || b == 0x1a { state = .ground }
        case 0x5b: paramBytes = []; inter = []; state = .csi
        case 0x5d, 0x50, 0x58, 0x5e, 0x5f: state = .string
        case 0x20...0x2f: inter = [b]; state = .escapeInter
        default:
            state = .ground
            switch b {
            case 0x37: saveCursor()
            case 0x38: restoreCursor()
            case 0x44: wrapPending = false; index()
            case 0x45: wrapPending = false; x = 0; index()
            case 0x4d: wrapPending = false; reverseIndex()
            case 0x48: if x < cols { tabs[x] = true }
            case 0x63: reset()
            default: break   // = > \ and the rest
            }
        }
    }

    private func csi(_ b: UInt8) {
        switch b {
        case 0x30...0x3f: if paramBytes.count < 128 { paramBytes.append(b) }
        case 0x20...0x2f: inter.append(b)
        case 0x40...0x7e: state = .ground; dispatchCSI(b)
        case 0x1b: state = .escape
        case 0x18, 0x1a: state = .ground
        case 0x00...0x1f: control(b)
        default: state = .ground
        }
    }

    // MARK: sequences

    private func parseParams(_ raw: ArraySlice<UInt8>) -> [[Int]] {
        guard !raw.isEmpty else { return [] }
        var out: [[Int]] = []
        var sub: [Int] = []
        var cur: Int?
        for c in raw {
            switch c {
            case 0x30...0x39: cur = min((cur ?? 0) * 10 + Int(c - 0x30), 1_000_000)
            case 0x3a: sub.append(cur ?? -1); cur = nil
            case 0x3b: sub.append(cur ?? -1); out.append(sub); sub = []; cur = nil
            default: break
            }
        }
        sub.append(cur ?? -1)
        out.append(sub)
        return out
    }

    private func dispatchCSI(_ final: UInt8) {
        var raw = paramBytes[...]
        var marker: UInt8 = 0
        if let f = raw.first, f >= 0x3c && f <= 0x3f { marker = f; raw = raw.dropFirst() }
        let p = parseParams(raw)
        // number i, with 0 and "missing" both meaning def
        func n(_ i: Int, _ def: Int = 1) -> Int {
            guard i < p.count, let v = p[i].first, v > 0 else { return def }
            return v
        }
        func exact(_ i: Int, _ def: Int = 0) -> Int {
            guard i < p.count, let v = p[i].first, v >= 0 else { return def }
            return v
        }
        let space = inter == [0x20]
        if !inter.isEmpty && !space && !(inter == [0x24] && marker == 0x3f) { return }

        if marker == 0x3f {   // DEC private
            switch final {
            case 0x68, 0x6c:   // h l
                for param in p { setPrivateMode(param.first ?? -1, final == 0x68) }
            case 0x70 where inter == [0x24]:   // DECRQM
                let code = exact(0)
                let known: [Int: Bool] = [1: modes.appCursor, 6: modes.origin, 7: modes.autowrap, 25: modes.cursorVisible,
                                          1000: modes.mouse1000, 1002: modes.mouse1002, 1003: modes.mouse1003,
                                          1006: modes.sgrMouse, 1049: inAlternateScreen, 2004: modes.bracketedPaste,
                                          2026: modes.sync]
                let status = known[code].map { $0 ? 1 : 2 } ?? 0
                reply("\u{1b}[?\(code);\(status)$y")
            default: break
            }
            return
        }
        if marker == 0x3e {   // CSI > ...
            if final == 0x63 { reply("\u{1b}[>0;0;0c") }   // secondary device attributes
            return                                        // modifyOtherKeys and the rest: nothing to do
        }
        if marker != 0 { return }
        if space { if final == 0x71 { setCursorStyle(exact(0)) }; return }

        switch final {
        case 0x41: wrapPending = false; y = max(y >= top ? top : 0, y - n(0))   // A
        case 0x42: wrapPending = false; y = min(y <= bottom ? bottom : rows - 1, y + n(0))
        case 0x43, 0x61: wrapPending = false; x = min(cols - 1, x + n(0))
        case 0x44: wrapPending = false; x = max(0, x - n(0))
        case 0x45: wrapPending = false; x = 0; y = min(y <= bottom ? bottom : rows - 1, y + n(0))
        case 0x46: wrapPending = false; x = 0; y = max(y >= top ? top : 0, y - n(0))
        case 0x47, 0x60: wrapPending = false; x = min(cols - 1, n(0) - 1)       // G `
        case 0x48, 0x66: moveTo(row: n(0) - 1, col: n(1) - 1)                    // H f
        case 0x64: moveTo(row: n(0) - 1, col: x)                                 // d
        case 0x65: wrapPending = false; y = min(rows - 1, y + n(0))              // e
        case 0x49: wrapPending = false; for _ in 0..<n(0) { x = nextTab(from: x) }   // I
        case 0x5a: wrapPending = false; for _ in 0..<n(0) { x = prevTab(from: x) }   // Z
        case 0x4a: eraseDisplay(exact(0))
        case 0x4b: eraseLine(exact(0))
        case 0x58: wrapPending = false; eraseCells(y, x, min(cols, x + n(0)))   // X
        case 0x40: wrapPending = false; insertBlank(n(0))                        // @
        case 0x50: wrapPending = false; deleteCells(n(0))                        // P
        case 0x4c: insertLines(n(0))                                              // L
        case 0x4d: deleteLines(n(0))                                              // M
        case 0x53: if p.count <= 1 { scrollUp(n(0)) }                             // S
        case 0x54: if p.count <= 1 { scrollDown(n(0)) }                           // T
        case 0x62: if let last = lastPrinted { for _ in 0..<min(n(0), 4096) { put(last) } }   // b
        case 0x6d: sgr(p)
        case 0x72: setScrollRegion(n(0), p.count > 1 ? n(1, rows) : rows)         // r
        case 0x73: saveCursor()
        case 0x75: restoreCursor()
        case 0x6e:   // n
            if exact(0) == 5 { reply("\u{1b}[0n") }
            if exact(0) == 6 { reply("\u{1b}[\(y + 1 - (modes.origin ? top : 0));\(x + 1)R") }
        case 0x63: if exact(0) == 0 { reply("\u{1b}[?1;2c") }   // c
        case 0x68, 0x6c:   // h l
            for param in p where param.first == 4 { modes.insert = final == 0x68 }
        case 0x67: // g
            if exact(0) == 0, x < cols { tabs[x] = false } else if exact(0) == 3 { tabs = Array(repeating: false, count: cols) }
        default: break
        }
    }

    private func reply(_ s: String) { replies.append(contentsOf: Array(s.utf8)) }

    private func setCursorStyle(_ n: Int) {
        switch n {
        case 3, 4: cursorShape = .underline
        case 5, 6: cursorShape = .bar
        default: cursorShape = .block
        }
    }

    private func setPrivateMode(_ code: Int, _ on: Bool) {
        switch code {
        case 1: modes.appCursor = on
        case 6: modes.origin = on; moveTo(row: 0, col: 0)
        case 7: modes.autowrap = on
        case 25: modes.cursorVisible = on
        case 47, 1047: setAlternateScreen(on, saveCursor: false)
        case 1049: setAlternateScreen(on, saveCursor: true)
        case 1000: modes.mouse1000 = on
        case 1002: modes.mouse1002 = on
        case 1003: modes.mouse1003 = on
        case 1006: modes.sgrMouse = on
        case 2004: modes.bracketedPaste = on
        case 2026:
            modes.sync = on
            if on { if frozen == nil { frozen = liveFrame; frozenSince = Date() } } else { frozen = nil }
        default: break   // blink, focus reporting, reverse video and the rest
        }
    }

    private func setAlternateScreen(_ on: Bool, saveCursor save: Bool) {
        if on == inAlternateScreen { return }
        if on {
            if save { saveCursor() }
            stash = cells
            cells = Array(repeating: Cell(), count: cols * rows)
            inAlternateScreen = true
        } else {
            cells = stash
            stash = []
            inAlternateScreen = false
            if save { restoreCursor() }
        }
    }

    private func sgr(_ p: [[Int]]) {
        if p.isEmpty { pen = Pen(); return }
        var i = 0
        func color(_ list: [Int], _ next: inout Int) -> Color? {
            // 38;5;N and 38;2;R;G;B, or the colon forms 38:5:N and 38:2::R:G:B
            let args: [Int]
            if list.count > 1 { args = Array(list.dropFirst()) } else {
                guard next < p.count else { return nil }
                let kind = p[next].first ?? 0
                if kind == 5, next + 1 < p.count { args = [5, p[next + 1].first ?? 0]; next += 2 }
                else if kind == 2, next + 3 < p.count { args = [2] + (1...3).map { p[next + $0].first ?? 0 }; next += 4 }
                else { next = p.count; return nil }
            }
            func byte(_ v: Int) -> UInt8 { UInt8(clamping: max(0, v)) }
            if args.first == 5, args.count >= 2 { return .indexed(byte(args[1])) }
            if args.first == 2, args.count >= 4 { let c = Array(args.suffix(3)); return .rgb(byte(c[0]), byte(c[1]), byte(c[2])) }
            return nil
        }
        while i < p.count {
            let code = max(0, p[i].first ?? 0)
            i += 1
            switch code {
            case 0: pen = Pen()
            case 1: pen.attrs.insert(.bold)
            case 2: pen.attrs.insert(.dim)
            case 3: pen.attrs.insert(.italic)
            case 4: if p[i - 1].count > 1 && p[i - 1][1] == 0 { pen.attrs.remove(.underline) } else { pen.attrs.insert(.underline) }
            case 7: pen.attrs.insert(.reverse)
            case 9: pen.attrs.insert(.strike)
            case 21: pen.attrs.insert(.underline)
            case 22: pen.attrs.subtract([.bold, .dim])
            case 23: pen.attrs.remove(.italic)
            case 24: pen.attrs.remove(.underline)
            case 27: pen.attrs.remove(.reverse)
            case 29: pen.attrs.remove(.strike)
            case 30...37: pen.fg = .indexed(UInt8(code - 30))
            case 38: if let c = color(p[i - 1], &i) { pen.fg = c }
            case 39: pen.fg = .default
            case 40...47: pen.bg = .indexed(UInt8(code - 40))
            case 48: if let c = color(p[i - 1], &i) { pen.bg = c }
            case 49: pen.bg = .default
            case 90...97: pen.fg = .indexed(UInt8(code - 90 + 8))
            case 100...107: pen.bg = .indexed(UInt8(code - 100 + 8))
            default: break   // blink, hidden and the rest
            }
        }
    }

    // MARK: cursor and scrolling

    private func moveTo(row: Int, col: Int) {
        wrapPending = false
        let r = modes.origin ? min(max(top + row, top), bottom) : min(max(row, 0), rows - 1)
        y = r
        x = min(max(col, 0), cols - 1)
    }

    private func saveCursor() { saved = Saved(x: x, y: y, wrapPending: wrapPending, origin: modes.origin, pen: pen) }
    private func restoreCursor() {
        x = min(saved.x, cols - 1); y = min(saved.y, rows - 1)
        wrapPending = saved.wrapPending; modes.origin = saved.origin; pen = saved.pen
    }

    private func nextTab(from c: Int) -> Int {
        var i = c + 1
        while i < cols - 1 && !tabs[i] { i += 1 }
        return min(i, cols - 1)
    }
    private func prevTab(from c: Int) -> Int {
        var i = c - 1
        while i > 0 && !tabs[i] { i -= 1 }
        return max(i, 0)
    }

    private func setScrollRegion(_ t: Int, _ b: Int) {
        if t < b && b <= rows { top = t - 1; bottom = b - 1 } else { return }
        moveTo(row: 0, col: 0)
    }

    private func index() {
        if y == bottom { scrollUp(1) } else if y < rows - 1 { y += 1 }
    }
    private func reverseIndex() {
        if y == top { scrollDown(1) } else if y > 0 { y -= 1 }
    }

    private func blank() -> Cell { Cell(text: "", width: 1, pen: Pen(fg: .default, bg: pen.bg, attrs: [])) }

    private func blankRow(_ r: Int) {
        let b = blank()
        for c in 0..<cols { cells[r * cols + c] = b }
    }

    private func scrollUp(_ count: Int) {
        let k = min(count, bottom - top + 1)
        guard k > 0 else { return }
        if bottom - k >= top {
            for r in top...(bottom - k) { for c in 0..<cols { cells[r * cols + c] = cells[(r + k) * cols + c] } }
        }
        for r in (bottom - k + 1)...bottom { blankRow(r) }
    }
    private func scrollDown(_ count: Int) {
        let k = min(count, bottom - top + 1)
        guard k > 0 else { return }
        if bottom >= top + k {
            for r in stride(from: bottom, through: top + k, by: -1) { for c in 0..<cols { cells[r * cols + c] = cells[(r - k) * cols + c] } }
        }
        for r in top..<(top + k) { blankRow(r) }
    }
    private func insertLines(_ count: Int) {
        guard y >= top && y <= bottom else { return }
        let saveTop = top
        top = y
        scrollDown(count)
        top = saveTop
        x = 0; wrapPending = false
    }
    private func deleteLines(_ count: Int) {
        guard y >= top && y <= bottom else { return }
        let saveTop = top
        top = y
        scrollUp(count)
        top = saveTop
        x = 0; wrapPending = false
    }

    // MARK: cells

    /// Blank [from, to) on a row, never leaving half of a wide character behind.
    private func eraseCells(_ row: Int, _ from: Int, _ to: Int) {
        guard from < to else { return }
        let base = row * cols
        let b = blank()
        if from > 0 && cells[base + from].width == 0 { cells[base + from - 1] = b }
        if to < cols && cells[base + to - 1].width == 2 { cells[base + to] = b }
        for c in from..<to { cells[base + c] = b }
    }

    private func eraseLine(_ mode: Int) {
        switch mode {
        case 0: eraseCells(y, x, cols)
        case 1: eraseCells(y, 0, x + 1)
        case 2: eraseCells(y, 0, cols)
        default: break
        }
    }
    private func eraseDisplay(_ mode: Int) {
        switch mode {
        case 0:
            eraseCells(y, x, cols)
            if y + 1 < rows { for r in (y + 1)..<rows { eraseCells(r, 0, cols) } }
        case 1:
            for r in 0..<y { eraseCells(r, 0, cols) }
            eraseCells(y, 0, x + 1)
        case 2: for r in 0..<rows { eraseCells(r, 0, cols) }
        default: break   // 3 clears scrollback, which there is none of
        }
    }

    private func repairWide(_ row: Int) {
        let base = row * cols
        let b = blank()
        for c in 0..<cols {
            let w = cells[base + c].width
            if w == 0 && (c == 0 || cells[base + c - 1].width != 2) { cells[base + c] = b }
            if w == 2 && (c == cols - 1 || cells[base + c + 1].width != 0) { cells[base + c] = b }
        }
    }

    private func insertBlank(_ count: Int) {
        let k = min(count, cols - x)
        guard k > 0 else { return }
        let base = y * cols
        if cols - 1 >= x + k { for c in stride(from: cols - 1, through: x + k, by: -1) { cells[base + c] = cells[base + c - k] } }
        let b = blank()
        for c in x..<(x + k) { cells[base + c] = b }
        repairWide(y)
    }
    private func deleteCells(_ count: Int) {
        let k = min(count, cols - x)
        guard k > 0 else { return }
        let base = y * cols
        if x < cols - k { for c in x..<(cols - k) { cells[base + c] = cells[base + c + k] } }
        let b = blank()
        for c in (cols - k)..<cols { cells[base + c] = b }
        repairWide(y)
    }

    /// A character landing on part of a wide one removes the rest of that wide one.
    private func clearHalves(_ row: Int, _ c: Int, _ w: Int) {
        let base = row * cols
        let b = blank()
        if c > 0 && cells[base + c].width == 0 { cells[base + c - 1] = b }
        let last = c + w - 1
        if last + 1 < cols && cells[base + last].width == 2 { cells[base + last + 1] = b }
    }

    static func width(of s: Unicode.Scalar) -> Int {
        let v = s.value
        if v < 0x300 { return 1 }
        switch s.properties.generalCategory {
        case .nonspacingMark, .enclosingMark, .format: return 0
        default: break
        }
        switch v {
        case 0x1100...0x115f, 0x2e80...0x303e, 0x3041...0x33ff, 0x3400...0x4dbf, 0x4e00...0x9fff, 0xa000...0xa4cf,
             0xac00...0xd7a3, 0xf900...0xfaff, 0xfe30...0xfe6f, 0xff00...0xff60, 0xffe0...0xffe6,
             0x1f300...0x1f64f, 0x1f900...0x1f9ff, 0x20000...0x3fffd:
            return 2
        default: return s.properties.isEmojiPresentation ? 2 : 1
        }
    }

    private func put(_ s: Unicode.Scalar) {
        let w = Terminal.width(of: s)
        if w == 0 { combine(s); return }
        lastPrinted = s
        if wrapPending {
            wrapPending = false
            if modes.autowrap { x = 0; index() }
        }
        if w == 2 && x == cols - 1 {
            guard modes.autowrap, cols >= 2 else { return }
            cells[y * cols + x] = blank()
            x = 0
            index()
        }
        if modes.insert { insertBlank(w) }
        clearHalves(y, x, w)
        let i = y * cols + x
        cells[i] = Cell(text: String(Character(s)), width: UInt8(w), pen: pen)
        if w == 2 { cells[i + 1] = Cell(text: "", width: 0, pen: pen) }
        x += w
        if x >= cols { x = cols - 1; wrapPending = modes.autowrap }
    }

    private func combine(_ s: Unicode.Scalar) {
        var col = wrapPending ? x : x - 1
        guard col >= 0 else { return }
        if cells[y * cols + col].width == 0 && col > 0 { col -= 1 }
        let i = y * cols + col
        if cells[i].text.isEmpty { cells[i].text = " " }
        cells[i].text.unicodeScalars.append(s)
    }

    // MARK: size and reset

    func resize(cols newCols: Int, rows newRows: Int) {
        let nc = max(1, newCols), nr = max(1, newRows)
        guard nc != cols || nr != rows else { return }
        func remap(_ old: [Cell]) -> [Cell] {
            var out = Array(repeating: Cell(), count: nc * nr)
            guard old.count == cols * rows else { return out }
            for r in 0..<min(rows, nr) { for c in 0..<min(cols, nc) { out[r * nc + c] = old[r * cols + c] } }
            return out
        }
        cells = remap(cells)
        if inAlternateScreen { stash = remap(stash) }
        cols = nc; rows = nr
        for r in 0..<rows { repairWide(r) }
        top = 0; bottom = rows - 1
        x = min(x, cols - 1); y = min(y, rows - 1)
        saved.x = min(saved.x, cols - 1); saved.y = min(saved.y, rows - 1)
        tabs = Terminal.defaultTabs(cols)
        if frozen != nil { frozen = liveFrame }
    }

    private func reset() {
        cells = Array(repeating: Cell(), count: cols * rows)
        stash = []; inAlternateScreen = false
        pen = Pen(); saved = Saved(); modes = Modes(); cursorShape = .block
        x = 0; y = 0; wrapPending = false; top = 0; bottom = rows - 1
        tabs = Terminal.defaultTabs(cols)
        frozen = nil; lastPrinted = nil
    }

    // MARK: text dumps for --render

    var cursorPosition: (row: Int, col: Int) { (y + 1, x + 1) }

    func text(row r: Int) -> String {
        var s = ""
        for c in 0..<cols {
            let cell = cells[r * cols + c]
            if cell.width == 0 { continue }
            s += cell.text.isEmpty ? " " : cell.text
        }
        while s.hasSuffix(" ") { s.removeLast() }
        return s
    }

    func attributeRuns(row r: Int) -> [String] {
        func name(_ c: Color) -> String {
            switch c {
            case .default: return "default"
            case .indexed(let i): return String(i)
            case .rgb(let R, let G, let B): return String(format: "#%02x%02x%02x", R, G, B)
            }
        }
        func flags(_ a: Attrs) -> String {
            var s = ""
            if a.contains(.bold) { s += "b" }
            if a.contains(.italic) { s += "i" }
            if a.contains(.reverse) { s += "r" }
            if a.contains(.underline) { s += "u" }
            if a.contains(.dim) { s += "d" }
            if a.contains(.strike) { s += "s" }
            return s.isEmpty ? "-" : s
        }
        var out: [String] = []
        var start = 0
        for c in 1...cols {
            if c == cols || cells[r * cols + c].pen != cells[r * cols + start].pen {
                let pen = cells[r * cols + start].pen
                out.append("A \(r + 1) \(start + 1)-\(c) fg=\(name(pen.fg)) bg=\(name(pen.bg)) flags=\(flags(pen.attrs))")
                start = c
            }
        }
        return out
    }
}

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

// MARK: - 3. The editor on a pseudo-terminal

enum PTYEvent: Sendable {
    case output(Data)
    case exited(Int32)
}

struct PTYError: Error, CustomStringConvertible {
    var description: String
}

@MainActor
final class PTYSession {
    let events: AsyncStream<PTYEvent>
    private let master: Int32
    private let pid: pid_t
    private let writes = DispatchQueue(label: "lawnotes.pty.write")

    private init(master: Int32, pid: pid_t, events: AsyncStream<PTYEvent>) {
        self.master = master
        self.pid = pid
        self.events = events
    }

    private static func find(_ program: String) -> String? {
        if program.contains("/") { return access(program, X_OK) == 0 ? program : nil }
        let path = ProcessInfo.processInfo.environment["PATH"] ?? "/usr/bin:/bin"
        for dir in path.split(separator: ":") {
            let candidate = "\(dir)/\(program)"
            if access(candidate, X_OK) == 0 { return candidate }
        }
        return nil
    }

    static func start(program: String, arguments: [String], cols: Int, rows: Int) throws -> PTYSession {
        guard let path = find(program) else { throw PTYError(description: "cannot find \(program)") }
        var env = ProcessInfo.processInfo.environment
        env["TERM"] = "xterm-256color"
        env["TERM_PROGRAM"] = "LawNotesWindow"
        env["COLORTERM"] = nil
        // A window opened from the Finder has no locale; the editor and curses need UTF-8.
        let locale = (env["LC_ALL"] ?? env["LC_CTYPE"] ?? env["LANG"] ?? "").uppercased()
        if !locale.contains("UTF-8") && !locale.contains("UTF8") {
            env["LANG"] = "en_GB.UTF-8"
            env["LC_ALL"] = nil
            env["LC_CTYPE"] = nil
        }
        // Everything the child needs is built before the fork: afterwards only execve is safe.
        let cPath = strdup(path)
        let argv: [UnsafeMutablePointer<CChar>?] = ([program] + arguments).map { strdup($0) } + [nil]
        let envp: [UnsafeMutablePointer<CChar>?] = env.map { strdup("\($0.key)=\($0.value)") } + [nil]
        var size = winsize(ws_row: UInt16(rows), ws_col: UInt16(cols), ws_xpixel: 0, ws_ypixel: 0)
        var master: Int32 = -1
        let pid = forkpty(&master, nil, nil, &size)
        if pid < 0 { throw PTYError(description: "forkpty failed: \(String(cString: strerror(errno)))") }
        if pid == 0 {
            signal(SIGPIPE, SIG_DFL)
            var none = sigset_t()
            sigemptyset(&none)
            sigprocmask(SIG_SETMASK, &none, nil)
            for fd in Int32(3)..<256 { close(fd) }
            execve(cPath, argv, envp)
            _exit(127)
        }
        var t = termios()
        if tcgetattr(master, &t) == 0 { t.c_iflag |= tcflag_t(IUTF8); tcsetattr(master, TCSANOW, &t) }

        let (stream, continuation) = AsyncStream<PTYEvent>.makeStream()
        let fd = master
        DispatchQueue.global(qos: .userInteractive).async {
            var buffer = [UInt8](repeating: 0, count: 65536)
            while true {
                let n = read(fd, &buffer, buffer.count)
                if n > 0 { continuation.yield(.output(Data(buffer[0..<n]))) } else if n < 0 && errno == EINTR { continue } else { break }
            }
        }
        DispatchQueue.global(qos: .userInitiated).async {
            var status: Int32 = 0
            while waitpid(pid, &status, 0) < 0 && errno == EINTR {}
            usleep(150_000)   // let the last output be read first
            continuation.yield(.exited(status))
            continuation.finish()
        }
        return PTYSession(master: master, pid: pid, events: stream)
    }

    func send(_ bytes: [UInt8]) {
        guard !bytes.isEmpty else { return }
        let fd = master
        writes.async {
            var offset = 0
            while offset < bytes.count {
                let n = bytes.withUnsafeBytes { Darwin.write(fd, $0.baseAddress! + offset, bytes.count - offset) }
                if n > 0 { offset += n } else if n < 0 && (errno == EINTR || errno == EAGAIN) { continue } else { break }
            }
        }
    }

    func resize(cols: Int, rows: Int) {
        var size = winsize(ws_row: UInt16(rows), ws_col: UInt16(cols), ws_xpixel: 0, ws_ypixel: 0)
        _ = ioctl(master, UInt(TIOCSWINSZ), &size)   // the kernel sends the editor SIGWINCH
    }

    /// What closing a terminal does: the editor saves the note and exits on SIGHUP.
    func hangUp() { kill(pid, SIGHUP) }
    func kill9() { kill(pid, SIGKILL) }
}

// MARK: - 4. View and menus

private func nsColor(_ rgb: UInt32) -> NSColor {
    NSColor(srgbRed: CGFloat((rgb >> 16) & 0xff) / 255, green: CGFloat((rgb >> 8) & 0xff) / 255,
            blue: CGFloat(rgb & 0xff) / 255, alpha: 1)
}

private func resolvedRGB(_ c: Color, fallback: UInt32) -> UInt32 {
    switch c {
    case .default: return fallback
    case .indexed(let i): return Palette.rgb(index: Int(i))
    case .rgb(let r, let g, let b): return UInt32(r) << 16 | UInt32(g) << 8 | UInt32(b)
    }
}

private func blend(_ a: UInt32, _ b: UInt32, _ t: Double) -> UInt32 {   // t of a, the rest of b
    func ch(_ s: UInt32) -> Double { Double((a >> s) & 0xff) * t + Double((b >> s) & 0xff) * (1 - t) }
    return UInt32(ch(16)) << 16 | UInt32(ch(8)) << 8 | UInt32(ch(0))
}

@MainActor
final class TerminalView: NSView, @preconcurrency NSTextInputClient {
    static let defaultSize: CGFloat = 15
    let terminal: Terminal
    var onBytes: ([UInt8]) -> Void = { _ in }
    var onGridResize: (Int, Int) -> Void = { _, _ in }
    private(set) var fontSize: CGFloat
    private var fonts: (regular: NSFont, bold: NSFont, italic: NSFont, boldItalic: NSFont, slant: Bool)
    private(set) var cell = CGSize(width: 9, height: 18)
    private let pad: CGFloat = 8
    private var marked = ""
    private var lastReported: (Int, Int)?
    private var wheelRemainder: CGFloat = 0
    private var syncWatch: DispatchWorkItem?
    private var colours: [UInt32: NSColor] = [:]

    init(terminal: Terminal) {
        self.terminal = terminal
        let saved = UserDefaults.standard.double(forKey: "fontSize")
        fontSize = saved >= 8 && saved <= 48 ? CGFloat(saved) : TerminalView.defaultSize
        fonts = TerminalView.makeFonts(fontSize)
        super.init(frame: NSRect(x: 0, y: 0, width: 800, height: 600))
        measure()
    }
    required init?(coder: NSCoder) { fatalError("not used") }

    override var isFlipped: Bool { true }
    override var acceptsFirstResponder: Bool { true }
    override var isOpaque: Bool { true }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    private static func makeFonts(_ size: CGFloat) -> (NSFont, NSFont, NSFont, NSFont, Bool) {
        let regular = NSFont(name: "SFMono-Regular", size: size) ?? NSFont(name: "Menlo-Regular", size: size)
            ?? NSFont.monospacedSystemFont(ofSize: size, weight: .regular)
        let bold = NSFontManager.shared.convert(regular, toHaveTrait: .boldFontMask)
        let italic = NSFontManager.shared.convert(regular, toHaveTrait: .italicFontMask)
        let boldItalic = NSFontManager.shared.convert(bold, toHaveTrait: .italicFontMask)
        let hasItalic = italic.fontDescriptor.symbolicTraits.contains(.italic)
        return (regular, bold, hasItalic ? italic : regular, hasItalic ? boldItalic : bold, !hasItalic)
    }

    private func measure() {
        let f = fonts.regular
        let w = ("MMMMMMMMMM" as NSString).size(withAttributes: [.font: f]).width / 10
        cell = CGSize(width: w, height: ceil(f.ascender - f.descender + f.leading))
    }

    func setFontSize(_ size: CGFloat) {
        fontSize = min(48, max(8, size))
        UserDefaults.standard.set(Double(fontSize), forKey: "fontSize")
        fonts = TerminalView.makeFonts(fontSize)
        measure()
        window?.contentResizeIncrements = cell
        updateGrid()
        needsDisplay = true
    }

    func gridSize(for size: NSSize) -> (cols: Int, rows: Int) {
        (max(2, Int((size.width - 2 * pad) / cell.width)), max(1, Int((size.height - 2 * pad) / cell.height)))
    }

    override func setFrameSize(_ newSize: NSSize) {
        super.setFrameSize(newSize)
        updateGrid()
    }

    private func updateGrid() {
        let g = gridSize(for: bounds.size)
        if g.cols != terminal.cols || g.rows != terminal.rows {
            terminal.resize(cols: g.cols, rows: g.rows)
            onGridResize(g.cols, g.rows)
        }
        needsDisplay = true
    }

    /// New output arrived. While the program is mid-update (mode 2026) the old frame stays up, for at most a second.
    func terminalChanged() {
        syncWatch?.cancel()
        if terminal.frozen != nil {
            let work = DispatchWorkItem { [weak self] in
                MainActor.assumeIsolated {
                    guard let self else { return }
                    self.terminal.expireSync()
                    self.needsDisplay = true
                }
            }
            syncWatch = work
            DispatchQueue.main.asyncAfter(deadline: .now() + 1, execute: work)
        } else {
            needsDisplay = true
        }
    }

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        guard let window else { return }
        window.contentResizeIncrements = cell
        for name in [NSWindow.didBecomeKeyNotification, NSWindow.didResignKeyNotification] {
            NotificationCenter.default.addObserver(forName: name, object: window, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.needsDisplay = true }
            }
        }
    }

    // MARK: drawing

    private func colour(_ rgb: UInt32) -> NSColor {
        if let c = colours[rgb] { return c }
        let c = nsColor(rgb)
        colours[rgb] = c
        return c
    }

    private func cellColours(_ pen: Pen) -> (fg: UInt32, bg: UInt32) {
        var fg = resolvedRGB(pen.fg, fallback: Palette.defaultForeground)
        var bg = resolvedRGB(pen.bg, fallback: Palette.defaultBackground)
        if pen.attrs.contains(.reverse) { swap(&fg, &bg) }
        if pen.attrs.contains(.dim) { fg = blend(fg, bg, 0.6) }
        return (fg, bg)
    }

    override func draw(_ dirtyRect: NSRect) {
        let f = terminal.display
        let cw = cell.width, ch = cell.height
        func bgAt(_ r: Int, _ c: Int) -> UInt32 { cellColours(f.cells[r * f.cols + c].pen).bg }

        // the border takes the colour of the cells beside it, so no mismatched frame shows
        let first = bgAt(0, 0)
        window?.backgroundColor = colour(first)
        colour(first).setFill()
        bounds.fill()
        let right = pad + CGFloat(f.cols) * cw
        for r in 0..<f.rows {
            let y = pad + CGFloat(r) * ch
            colour(bgAt(r, 0)).setFill()
            NSRect(x: 0, y: y, width: pad, height: ch).fill()
            colour(bgAt(r, f.cols - 1)).setFill()
            NSRect(x: right, y: y, width: bounds.width - right, height: ch).fill()
        }
        let bottomY = pad + CGFloat(f.rows) * ch
        colour(bgAt(f.rows - 1, 0)).setFill()
        NSRect(x: 0, y: bottomY, width: bounds.width, height: bounds.height - bottomY).fill()

        for r in 0..<f.rows {
            let y = pad + CGFloat(r) * ch
            if y + ch < dirtyRect.minY || y > dirtyRect.maxY { continue }
            var c = 0
            while c < f.cols {   // backgrounds, merged along the row
                let bg = bgAt(r, c)
                var e = c + 1
                while e < f.cols && bgAt(r, e) == bg { e += 1 }
                colour(bg).setFill()
                NSRect(x: pad + CGFloat(c) * cw, y: y, width: CGFloat(e - c) * cw, height: ch).fill()
                c = e
            }
            drawText(f, row: r, y: y)
        }
        drawCursor(f)
    }

    private func attributes(_ pen: Pen, fg: UInt32) -> [NSAttributedString.Key: Any] {
        let bold = pen.attrs.contains(.bold), italic = pen.attrs.contains(.italic)
        let font = bold ? (italic ? fonts.boldItalic : fonts.bold) : (italic ? fonts.italic : fonts.regular)
        var a: [NSAttributedString.Key: Any] = [.font: font, .foregroundColor: colour(fg), .ligature: 0]
        if italic && fonts.slant { a[.obliqueness] = 0.2 }
        return a
    }

    private func drawText(_ f: Frame, row r: Int, y: CGFloat) {
        let cw = cell.width
        var c = 0
        var run = "", runStart = 0
        var runKey: (UInt32, UInt8)?
        var runPen = Pen()
        func flush() {
            if let key = runKey, run.contains(where: { $0 != " " }) {
                (run as NSString).draw(at: NSPoint(x: pad + CGFloat(runStart) * cw, y: y), withAttributes: attributes(runPen, fg: key.0))
            }
            run = ""; runKey = nil
        }
        while c < f.cols {
            let cellValue = f.cells[r * f.cols + c]
            if cellValue.width == 0 { c += 1; continue }
            let fg = cellColours(cellValue.pen).fg
            let x = pad + CGFloat(c) * cw
            let span = CGFloat(cellValue.width) * cw
            if cellValue.pen.attrs.contains(.underline) {
                colour(fg).setFill()
                NSRect(x: x, y: y + cell.height - 2, width: span, height: 1).fill()
            }
            if cellValue.pen.attrs.contains(.strike) {
                colour(fg).setFill()
                NSRect(x: x, y: y + cell.height / 2, width: span, height: 1).fill()
            }
            let plain = cellValue.width == 1 && cellValue.text.utf8.count <= 1
            let key = (fg, cellValue.pen.attrs.intersection([.bold, .italic]).rawValue)
            if plain {
                if runKey == nil || runKey! != key { flush(); runKey = key; runStart = c; runPen = cellValue.pen }
                run += cellValue.text.isEmpty ? " " : cellValue.text
            } else {
                flush()
                if !cellValue.text.isEmpty {
                    // drawn on its own, so a wider or narrower glyph can't shift the cells after it
                    (cellValue.text as NSString).draw(at: NSPoint(x: x, y: y), withAttributes: attributes(cellValue.pen, fg: fg))
                }
            }
            c += Int(cellValue.width)
        }
        flush()
    }

    private func drawCursor(_ f: Frame) {
        guard f.cursorVisible, f.x < f.cols, f.y < f.rows else { return }
        let rect = NSRect(x: pad + CGFloat(f.x) * cell.width, y: pad + CGFloat(f.y) * cell.height, width: cell.width, height: cell.height)
        colour(Palette.cursor).setFill()
        colour(Palette.cursor).setStroke()
        if !marked.isEmpty {
            let a: [NSAttributedString.Key: Any] = [.font: fonts.regular, .foregroundColor: colour(Palette.defaultForeground),
                                                   .underlineStyle: NSUnderlineStyle.single.rawValue]
            let size = (marked as NSString).size(withAttributes: a)
            colour(Palette.defaultBackground).setFill()
            NSRect(x: rect.minX, y: rect.minY, width: size.width, height: cell.height).fill()
            (marked as NSString).draw(at: rect.origin, withAttributes: a)
            return
        }
        if !(window?.isKeyWindow ?? false) { NSBezierPath(rect: rect.insetBy(dx: 0.5, dy: 0.5)).stroke(); return }
        switch f.cursorShape {
        case .block:
            rect.fill()
            let cellValue = f.cells[f.y * f.cols + f.x]
            if !cellValue.text.isEmpty && cellValue.text != " " {
                let bg = cellColours(cellValue.pen).bg
                (cellValue.text as NSString).draw(at: rect.origin, withAttributes: attributes(cellValue.pen, fg: bg))
            }
        case .underline: NSRect(x: rect.minX, y: rect.maxY - 2, width: rect.width, height: 2).fill()
        case .bar: NSRect(x: rect.minX, y: rect.minY, width: 2, height: rect.height).fill()
        }
    }

    // MARK: keyboard

    func perform(_ chord: Chord) {
        switch encodeKey(chord, appCursor: terminal.modes.appCursor) {
        case .bytes(let b): onBytes(b)
        case .paste: paste()
        case .text: break
        }
    }

    func paste() {
        guard let s = NSPasteboard.general.string(forType: .string), !s.isEmpty else { return }
        onBytes(pasteBytes(s, bracketed: terminal.modes.bracketedPaste))
    }

    private func chord(for event: NSEvent) -> Chord? {
        var mods: Mods = []
        let f = event.modifierFlags
        if f.contains(.shift) { mods.insert(.shift) }
        if f.contains(.option) { mods.insert(.option) }
        if f.contains(.control) { mods.insert(.control) }
        if f.contains(.command) { mods.insert(.command) }
        let named: [UInt16: Key] = [
            126: .up, 125: .down, 123: .left, 124: .right, 115: .home, 119: .end, 116: .pageUp, 121: .pageDown,
            117: .forwardDelete, 51: .backspace, 36: .enter, 76: .enter, 48: .tab, 53: .escape,
            122: .function(1), 120: .function(2), 99: .function(3), 118: .function(4), 96: .function(5),
            97: .function(6), 98: .function(7), 100: .function(8), 101: .function(9), 109: .function(10),
            103: .function(11), 111: .function(12),
        ]
        if let k = named[event.keyCode] { return Chord(key: k, mods: mods) }
        guard let u = event.charactersIgnoringModifiers?.unicodeScalars.first else { return nil }
        if u.value >= 0xf700 && u.value <= 0xf8ff { return nil }   // a function key we don't map
        return Chord(key: .char(u), mods: mods)
    }

    override func keyDown(with event: NSEvent) {
        if hasMarkedText() { interpretKeyEvents([event]); return }
        guard let chord = chord(for: event) else { return }
        switch encodeKey(chord, appCursor: terminal.modes.appCursor) {
        case .bytes(let b): onBytes(b)
        case .paste: paste()
        case .text: interpretKeyEvents([event])
        }
    }

    override func doCommand(by selector: Selector) {}   // keys the text system would beep at

    func insertText(_ string: Any, replacementRange: NSRange) {
        let s = (string as? NSAttributedString)?.string ?? (string as? String) ?? ""
        marked = ""
        needsDisplay = true
        onBytes(Array(s.utf8))
    }
    func setMarkedText(_ string: Any, selectedRange: NSRange, replacementRange: NSRange) {
        marked = (string as? NSAttributedString)?.string ?? (string as? String) ?? ""
        needsDisplay = true
    }
    func unmarkText() { marked = ""; needsDisplay = true }
    func selectedRange() -> NSRange { NSRange(location: NSNotFound, length: 0) }
    func markedRange() -> NSRange { marked.isEmpty ? NSRange(location: NSNotFound, length: 0) : NSRange(location: 0, length: marked.utf16.count) }
    func hasMarkedText() -> Bool { !marked.isEmpty }
    func attributedSubstring(forProposedRange range: NSRange, actualRange: NSRangePointer?) -> NSAttributedString? { nil }
    func validAttributesForMarkedText() -> [NSAttributedString.Key] { [] }
    func characterIndex(for point: NSPoint) -> Int { 0 }
    func firstRect(forCharacterRange range: NSRange, actualRange: NSRangePointer?) -> NSRect {
        let f = terminal.liveFrame
        let local = NSRect(x: pad + CGFloat(f.x) * cell.width, y: pad + CGFloat(f.y) * cell.height, width: cell.width, height: cell.height)
        guard let window else { return local }
        return window.convertToScreen(convert(local, to: nil))
    }

    // MARK: mouse (only when the editor has asked for it)

    private func gridCell(_ event: NSEvent) -> (col: Int, row: Int) {
        let p = convert(event.locationInWindow, from: nil)
        return (min(max(Int((p.x - pad) / cell.width), 0), terminal.cols - 1), min(max(Int((p.y - pad) / cell.height), 0), terminal.rows - 1))
    }

    private func reportMouse(_ event: NSEvent, button: Int, pressed: Bool, motion: Bool = false) {
        let m = terminal.modes
        guard m.mouse != .off else { return }
        if motion && m.mouse < .drag { return }
        let (col, row) = gridCell(event)
        if motion, let last = lastReported, last == (col, row) { return }
        lastReported = (col, row)
        var code = button
        if event.modifierFlags.contains(.shift) { code += 4 }
        if event.modifierFlags.contains(.option) { code += 8 }
        if event.modifierFlags.contains(.control) { code += 16 }
        if motion { code += 32 }
        onBytes(mouseBytes(button: code, col: col, row: row, pressed: pressed, sgr: m.sgrMouse))
    }

    override func mouseDown(with event: NSEvent) { lastReported = nil; reportMouse(event, button: 0, pressed: true) }
    override func mouseUp(with event: NSEvent) { reportMouse(event, button: 0, pressed: false) }
    override func mouseDragged(with event: NSEvent) { reportMouse(event, button: 0, pressed: true, motion: true) }
    override func rightMouseDown(with event: NSEvent) { lastReported = nil; reportMouse(event, button: 2, pressed: true) }
    override func rightMouseUp(with event: NSEvent) { reportMouse(event, button: 2, pressed: false) }
    override func rightMouseDragged(with event: NSEvent) { reportMouse(event, button: 2, pressed: true, motion: true) }
    override func otherMouseDown(with event: NSEvent) { lastReported = nil; reportMouse(event, button: 1, pressed: true) }
    override func otherMouseUp(with event: NSEvent) { reportMouse(event, button: 1, pressed: false) }
    override func otherMouseDragged(with event: NSEvent) { reportMouse(event, button: 1, pressed: true, motion: true) }

    override func scrollWheel(with event: NSEvent) {
        guard terminal.modes.mouse != .off else { return }
        wheelRemainder += event.hasPreciseScrollingDeltas ? event.scrollingDeltaY / cell.height : event.scrollingDeltaY
        let whole = Int(wheelRemainder)
        wheelRemainder -= CGFloat(whole)
        for _ in 0..<min(abs(whole), 20) { reportMouse(event, button: whole > 0 ? 64 : 65, pressed: true) }
    }
}

@MainActor
final class AppController: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private let program: String
    private let arguments: [String]
    private var window: NSWindow?
    private var view: TerminalView?
    private var session: PTYSession?
    private var terminal: Terminal?
    private var editorExited = false
    private var escalation: DispatchWorkItem?

    init(program: String, arguments: [String]) {
        self.program = program
        self.arguments = arguments
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()
        let terminal = Terminal(cols: 100, rows: 45)
        let view = TerminalView(terminal: terminal)
        self.terminal = terminal
        self.view = view
        let w = view.cell.width * 100 + 16, h = view.cell.height * 45 + 16
        let visible = NSScreen.main?.visibleFrame.size ?? NSSize(width: 1400, height: 900)
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: min(w, visible.width), height: min(h, visible.height - 40)),
                              styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "Law Notes"
        window.delegate = self
        window.contentView = view
        window.center()
        window.contentResizeIncrements = view.cell
        self.window = window
        let grid = view.gridSize(for: window.contentLayoutRect.size)
        terminal.resize(cols: grid.cols, rows: grid.rows)

        do {
            let session = try PTYSession.start(program: program, arguments: arguments, cols: terminal.cols, rows: terminal.rows)
            self.session = session
            view.onBytes = { [weak session] in session?.send($0) }
            view.onGridResize = { [weak session] cols, rows in session?.resize(cols: cols, rows: rows) }
            terminal.onBell = { NSSound.beep() }
            let events = session.events
            Task { @MainActor [weak self] in
                for await event in events { self?.handle(event) }
            }
        } catch {
            let alert = NSAlert()
            alert.messageText = "Law Notes could not start"
            alert.informativeText = "\(error)"
            alert.runModal()
            editorExited = true
            NSApp.terminate(nil)
            return
        }
        window.makeKeyAndOrderFront(nil)
        window.makeFirstResponder(view)
        NSApp.activate()
    }

    private func handle(_ event: PTYEvent) {
        switch event {
        case .output(let data):
            guard let terminal, let view else { return }
            terminal.feed([UInt8](data))
            if !terminal.replies.isEmpty { session?.send(terminal.replies); terminal.replies = [] }
            view.terminalChanged()
        case .exited:
            editorExited = true
            escalation?.cancel()
            window?.delegate = nil
            window?.close()
            NSApp.terminate(nil)
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if editorExited || session == nil { return .terminateNow }
        hangUpEditor()
        return .terminateCancel
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if editorExited { return true }
        hangUpEditor()
        return false
    }

    /// Closing the window is hanging up: the editor saves the note on SIGHUP and exits, and then the app quits.
    private func hangUpEditor() {
        guard let session, escalation == nil else { return }
        session.hangUp()
        let work = DispatchWorkItem { [weak self] in
            MainActor.assumeIsolated {   // the editor did not leave within 15 seconds
                self?.session?.kill9()
                self?.editorExited = true
                NSApp.terminate(nil)
            }
        }
        escalation = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 15, execute: work)
    }

    /// Cmd+Q is the editor's own ^Q (save and quit); if it is busy in a prompt and stays, hang up instead.
    @objc func quitEditor(_ sender: Any?) {
        guard let view, session != nil else { NSApp.terminate(nil); return }
        view.perform(Chord(key: .char("q"), mods: .command))
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
            MainActor.assumeIsolated { if self?.editorExited == false { self?.hangUpEditor() } }
        }
    }

    @objc func sendShortcut(_ sender: NSMenuItem) {
        guard let spec = sender.representedObject as? String, let chord = parseChord(spec) else { return }
        view?.perform(chord)
    }
    @objc func bigger(_ sender: Any?) { if let v = view { v.setFontSize(v.fontSize + 1) } }
    @objc func smaller(_ sender: Any?) { if let v = view { v.setFontSize(v.fontSize - 1) } }
    @objc func actualSize(_ sender: Any?) { view?.setFontSize(TerminalView.defaultSize) }
    @objc func about(_ sender: Any?) {
        NSApp.orderFrontStandardAboutPanel(options: [
            .applicationName: "Law Notes",
            .credits: NSAttributedString(string: "A native window for the Law Notes editor (prototype)."),
        ])
    }

    private func buildMenu() {
        let bar = NSMenu()
        func add(_ menu: NSMenu, _ title: String, _ action: Selector, _ key: String = "",
                 _ mods: NSEvent.ModifierFlags = .command, shortcut: String? = nil) {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: key)
            item.keyEquivalentModifierMask = mods
            item.target = self
            item.representedObject = shortcut
            menu.addItem(item)
        }
        func submenu(_ title: String) -> NSMenu {
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            let menu = NSMenu(title: title)
            item.submenu = menu
            bar.addItem(item)
            return menu
        }
        let app = submenu("Law Notes")
        add(app, "About Law Notes", #selector(about(_:)))
        app.addItem(.separator())
        app.addItem(NSMenuItem(title: "Hide Law Notes", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h"))
        app.addItem(.separator())
        add(app, "Quit Law Notes", #selector(quitEditor(_:)), "q")

        let file = submenu("File")
        add(file, "New Note", #selector(sendShortcut(_:)), "n", shortcut: "cmd+n")
        add(file, "Open Note…", #selector(sendShortcut(_:)), "o", shortcut: "cmd+o")
        add(file, "Save", #selector(sendShortcut(_:)), "s", shortcut: "cmd+s")
        file.addItem(.separator())
        add(file, "Close Pane", #selector(sendShortcut(_:)), "w", shortcut: "cmd+w")

        let edit = submenu("Edit")
        add(edit, "Undo", #selector(sendShortcut(_:)), "z", shortcut: "cmd+z")
        add(edit, "Redo", #selector(sendShortcut(_:)), "z", [.command, .shift], shortcut: "cmd+shift+z")
        edit.addItem(.separator())
        add(edit, "Cut", #selector(sendShortcut(_:)), "x", shortcut: "cmd+x")
        add(edit, "Copy", #selector(sendShortcut(_:)), "c", shortcut: "cmd+c")
        add(edit, "Paste", #selector(sendShortcut(_:)), "v", shortcut: "cmd+v")
        edit.addItem(.separator())
        add(edit, "Find…", #selector(sendShortcut(_:)), "f", shortcut: "cmd+f")
        add(edit, "Find Next", #selector(sendShortcut(_:)), "g", shortcut: "cmd+g")

        let viewMenu = submenu("View")
        add(viewMenu, "Bigger", #selector(bigger(_:)), "+")
        add(viewMenu, "Smaller", #selector(smaller(_:)), "-")
        add(viewMenu, "Actual Size", #selector(actualSize(_:)), "0")
        viewMenu.addItem(.separator())
        let full = NSMenuItem(title: "Enter Full Screen", action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        full.keyEquivalentModifierMask = [.command, .control]
        viewMenu.addItem(full)

        let help = submenu("Help")
        add(help, "Law Notes Help", #selector(sendShortcut(_:)), "?", shortcut: "ctrl+g")
        NSApp.mainMenu = bar
        NSApp.helpMenu = help
    }
}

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
    var attrs = false, chunk = 0, splitStep = 0
    var i = 2
    while i < arguments.count {
        switch arguments[i] {
        case "--attrs": attrs = true
        case "--chunk": i += 1; chunk = i < arguments.count ? Int(arguments[i]) ?? 0 : 0
        case "--splits": i += 1; splitStep = i < arguments.count ? Int(arguments[i]) ?? 0 : 0
        default: fail("unknown option \(arguments[i])")
        }
        i += 1
    }
    let bytes = [UInt8](readStandardInput())
    func run(_ pieces: [ArraySlice<UInt8>]) -> String {
        let t = Terminal(cols: cols, rows: rows)
        for p in pieces { t.feed(Array(p)) }
        return dump(t, attrs: true)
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
    if chunk > 0 {
        for start in stride(from: 0, to: bytes.count, by: chunk) { t.feed(Array(bytes[start..<min(start + chunk, bytes.count)])) }
    } else {
        t.feed(bytes)
    }
    print(dump(t, attrs: attrs))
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
/// `resize COLS ROWS`, `hup`. Prints the final screen, then `exit STATUS` (or `running`).
@MainActor
func runHeadless(arguments: [String]) async {
    guard arguments.count >= 3, let cols = Int(arguments[0]), let rows = Int(arguments[1]) else {
        fail("usage: window --run COLS ROWS program [args...]")
    }
    let script = String(decoding: readStandardInput(), as: UTF8.self).split(separator: "\n").map(String.init)
    let terminal = Terminal(cols: cols, rows: rows)
    let session: PTYSession
    do {
        session = try PTYSession.start(program: arguments[2], arguments: Array(arguments.dropFirst(3)), cols: cols, rows: rows)
    } catch { fail("\(error)") }
    var status: Int32?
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
    try? await Task.sleep(for: .milliseconds(300))
    for line in script {
        let word = line.split(separator: " ", maxSplits: 1).map(String.init)
        guard let command = word.first else { continue }
        let rest = word.count > 1 ? word[1] : ""
        switch command {
        case "wait": try? await Task.sleep(for: .milliseconds(Int(rest) ?? 100))
        case "send": session.send(unescape(rest))
        case "key":
            if let chord = parseChord(rest), case .bytes(let b) = encodeKey(chord, appCursor: terminal.modes.appCursor) { session.send(b) }
        case "resize":
            let n = rest.split(separator: " ").compactMap { Int($0) }
            if n.count == 2 { terminal.resize(cols: n[0], rows: n[1]); session.resize(cols: n[0], rows: n[1]) }
        case "hup": session.hangUp()
        default: break
        }
    }
    for _ in 0..<200 where status == nil { try? await Task.sleep(for: .milliseconds(50)) }
    try? await Task.sleep(for: .milliseconds(100))
    print(dump(terminal, attrs: false))
    print(status.map { "exit \($0)" } ?? "running")
    if status == nil { session.kill9() }
    reader.cancel()
}

let arguments = Array(CommandLine.arguments.dropFirst())
switch arguments.first {
case nil, "-h", "--help":
    print("usage: window <program> [args...]\n       window --render COLS ROWS [--attrs] [--chunk N] [--splits STEP]\n       window --keys\n       window --run COLS ROWS <program> [args...]")
case "--render": render(arguments: Array(arguments.dropFirst()))
case "--keys": keys()
case "--run": await runHeadless(arguments: Array(arguments.dropFirst()))
default:
    ProcessInfo.processInfo.processName = "Law Notes"
    let app = NSApplication.shared
    let controller = AppController(program: arguments[0], arguments: Array(arguments.dropFirst()))
    app.setActivationPolicy(.regular)
    app.delegate = controller
    app.run()
}
