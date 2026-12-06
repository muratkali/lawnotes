import AppKit
import Foundation

// MARK: - 4. View and menus

private func nsColor(_ rgb: UInt32) -> NSColor {
    NSColor(srgbRed: CGFloat((rgb >> 16) & 0xff) / 255, green: CGFloat((rgb >> 8) & 0xff) / 255,
            blue: CGFloat(rgb & 0xff) / 255, alpha: 1)
}

@MainActor
final class TerminalView: NSView, @preconcurrency NSTextInputClient {
    static let defaultSize: CGFloat = 15
    let terminal: Terminal
    var onBytes: ([UInt8]) -> Void = { _ in }
    var onGridResize: (Int, Int) -> Void = { _, _ in }
    /// Control+Tab and Control+Shift+Tab: show the next or previous note tab (+1 or -1).
    var onTabStep: (Int) -> Void = { _ in }
    /// Cmd+1..9: switch directly to the tab at index (8 means last tab).
    var onSelectTabIndex: (Int) -> Void = { _ in }
    /// Cmd+Shift+P: open or toggle the native command palette.
    var onCommandPalette: () -> Void = {}
    /// The notes background colour, told whenever it changes (a new theme), so the sidebar can match it.
    var onBackground: (UInt32) -> Void = { _ in }
    private var reportedBackground: UInt32?
    private(set) var fontSize: CGFloat
    private var fonts: (regular: NSFont, bold: NSFont, italic: NSFont, boldItalic: NSFont, slant: Bool)
    private(set) var cell = CGSize(width: 9, height: 18)
    private let pad: CGFloat = 12     // inside the card's rounded corners (radius 10), so no corner ever clips a cell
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
    override var isOpaque: Bool { backgroundOpacity >= 1 }

    /// 1: opaque. Less: the editor's plain background is drawn that opaque, over whatever is behind the window.
    private(set) var backgroundOpacity = 1.0
    func setBackgroundOpacity(_ value: Double) {
        guard value != backgroundOpacity else { return }
        backgroundOpacity = value
        needsDisplay = true
    }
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
        }
        needsDisplay = true   // draw uses the held frame while one is held, so this is always right
    }

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        guard let window else { return }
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
        let base = bgAt(0, 0)   // the notes background
        if base != reportedBackground {
            reportedBackground = base
            DispatchQueue.main.async { [weak self] in
                MainActor.assumeIsolated { self?.onBackground(base) }
            }
        }
        // a background colour as drawn: the plain background may be see-through, anything else never is
        func fillColour(_ r: Int, _ c: Int) -> NSColor {
            let plain = backgroundOpacity < 1 && isPlainBackground(f.cells[r * f.cols + c].pen, base: base)
            return colour(bgAt(r, c)).withAlphaComponent(plain ? backgroundOpacity : 1)
        }
        let context = NSGraphicsContext.current
        context?.compositingOperation = .copy   // replace what is there, so overlapping fills don't add up

        fillColour(0, 0).setFill()
        bounds.fill()
        let right = pad + CGFloat(f.cols) * cw
        for r in 0..<f.rows {
            let y = pad + CGFloat(r) * ch
            fillColour(r, 0).setFill()
            NSRect(x: 0, y: y, width: pad, height: ch).fill()
            fillColour(r, f.cols - 1).setFill()
            NSRect(x: right, y: y, width: bounds.width - right, height: ch).fill()
        }
        let bottomY = pad + CGFloat(f.rows) * ch
        fillColour(f.rows - 1, 0).setFill()
        NSRect(x: 0, y: bottomY, width: bounds.width, height: bounds.height - bottomY).fill()

        for r in 0..<f.rows {
            let y = pad + CGFloat(r) * ch
            if y + ch < dirtyRect.minY || y > dirtyRect.maxY { continue }
            var c = 0
            while c < f.cols {   // backgrounds, merged along the row
                let bg = bgAt(r, c), colourHere = fillColour(r, c)
                var e = c + 1
                while e < f.cols && bgAt(r, e) == bg && fillColour(r, e) == colourHere { e += 1 }
                colourHere.setFill()
                NSRect(x: pad + CGFloat(c) * cw, y: y, width: CGFloat(e - c) * cw, height: ch).fill()
                c = e
            }
        }
        context?.compositingOperation = .sourceOver   // text, cursor and decorations are always fully opaque
        for r in 0..<f.rows {
            let y = pad + CGFloat(r) * ch
            if y + ch < dirtyRect.minY || y > dirtyRect.maxY { continue }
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

    /// Control+Tab / Control+Shift+Tab step through the note tabs (tried as a key equivalent first, and as a plain key).
    private func tabStep(_ event: NSEvent) -> Bool {
        let mods = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
        guard event.keyCode == 48, mods.contains(.control), mods.isDisjoint(with: [.command, .option]) else { return false }
        onTabStep(mods.contains(.shift) ? -1 : 1)
        return true
    }

    override func performKeyEquivalent(with event: NSEvent) -> Bool {
        let mods = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
        if mods == [.command, .shift], event.charactersIgnoringModifiers?.lowercased() == "p" {
            onCommandPalette()
            return true
        }
        if mods == [.command], let chars = event.charactersIgnoringModifiers, chars.count == 1,
           let d = Int(chars), (1...9).contains(d) {
            onSelectTabIndex(d - 1)
            return true
        }
        return tabStep(event) || super.performKeyEquivalent(with: event)
    }

    override func keyDown(with event: NSEvent) {
        if tabStep(event) { return }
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

