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
    /// The editor's report of the note its active pane shows (OSC 7 with a file URL): the absolute path, or "" when
    /// none is shown. Everything else in an OSC is swallowed.
    var onNoteReport: ((String) -> Void)?
    var onTabsReport: ((Data) -> Void)?
    var onOSCTooLong: (() -> Void)?
    private(set) var oscTooLongCount = 0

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
    private var oscBytes: [UInt8] = []
    private var inOSC = false, oscTooLong = false
    private static let oscLimit = 65536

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
            if b == 0x07 { endString(complete: true) }
            else if b == 0x18 || b == 0x1a { endString(complete: false) }
            else if b == 0x1b { state = .stringEsc }
            else if inOSC { if oscBytes.count < Self.oscLimit { oscBytes.append(b) } else { oscTooLong = true } }
        case .stringEsc:
            if b == 0x5c { endString(complete: true) } else { endString(complete: false); state = .escape; escape(b) }
        }
    }

    private func endString(complete: Bool) {
        state = .ground
        let wasOSC = inOSC
        let tooLong = oscTooLong
        let body = oscBytes
        inOSC = false; oscBytes = []; oscTooLong = false
        guard complete, wasOSC else { return }
        if tooLong {
            oscTooLongCount += 1
            onOSCTooLong?()
            return
        }
        oscCommand(body)
    }

    /// `7;file://HOST/percent-encoded/path`, `7;` for "no note", or `7770;<json>` for workspace tabs.
    private func oscCommand(_ body: [UInt8]) {
        if body.starts(with: [0x37, 0x37, 0x37, 0x30, 0x3b]) {
            let payload = Data(body.dropFirst(5))
            if !payload.isEmpty { onTabsReport?(payload) }
            return
        }
        guard body.count <= 8192, body.starts(with: [0x37, 0x3b]),
              let text = String(bytes: body.dropFirst(2), encoding: .utf8) else { return }
        if text.isEmpty { onNoteReport?(""); return }
        guard text.hasPrefix("file://"), let slash = text.dropFirst(7).firstIndex(of: "/"),
              let path = String(text[slash...]).removingPercentEncoding,
              !path.unicodeScalars.contains(where: { $0.value < 0x20 || $0.value == 0x7f }) else { return }
        onNoteReport?(path)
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
        case 0x5d, 0x50, 0x58, 0x5e, 0x5f:
            state = .string
            inOSC = b == 0x5d
            oscBytes = []
            oscTooLong = false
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

