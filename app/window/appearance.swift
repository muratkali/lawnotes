// Appearance decisions that need no AppKit, so they can be tested headless (`window --appearance`).
import Foundation

func resolvedRGB(_ c: Color, fallback: UInt32) -> UInt32 {
    switch c {
    case .default: return fallback
    case .indexed(let i): return Palette.rgb(index: Int(i))
    case .rgb(let r, let g, let b): return UInt32(r) << 16 | UInt32(g) << 8 | UInt32(b)
    }
}

/// Does this cell count as the editor's plain background, which may be drawn see-through? The editor paints
/// its theme background explicitly on nearly every cell (xterm colour 52 for NERV), so "default" means the
/// terminal default or the same colour as the background of the screen's first cell (the notes background),
/// never a reversed cell (its background is the text colour) and never a cell with some other background
/// (selections, status bars, highlights), which stay fully opaque.
func isPlainBackground(_ pen: Pen, base: UInt32) -> Bool {
    if pen.attrs.contains(.reverse) { return false }
    if pen.bg == .default { return true }
    return resolvedRGB(pen.bg, fallback: Palette.defaultBackground) == base
}

/// Is this background dark enough that the text on it must be light? (Rec. 709 luma.)
func isDarkBackground(_ rgb: UInt32) -> Bool {
    let r = Double((rgb >> 16) & 0xff), g = Double((rgb >> 8) & 0xff), b = Double(rgb & 0xff)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b < 128
}

/// Mix two colours: `t` of `a`, the rest of `b`.
func blend(_ a: UInt32, _ b: UInt32, _ t: Double) -> UInt32 {
    func channel(_ shift: UInt32) -> UInt32 {
        let v = Double((a >> shift) & 0xff) * t + Double((b >> shift) & 0xff) * (1 - t)
        return UInt32(min(255, max(0, v.rounded())))
    }
    return channel(16) << 16 | channel(8) << 8 | channel(0)
}

/// The frame around the card (title strip, gutters, sidebar): the notes background pulled 30% towards black, so it
/// is a little darker than the card whatever the theme, light ones included.
func surroundColour(of notes: UInt32) -> UInt32 { blend(notes, 0x000000, 0.7) }

/// The thin line round the card: the surround, lightened.
func hairlineColour(of notes: UInt32) -> UInt32 { blend(0xffffff, surroundColour(of: notes), 0.18) }

struct Transparency: Equatable, Sendable {
    static let lowest = 0.60
    static let highest = 0.95
    static let step = 0.05
    static let standard = 0.85

    var enabled = false
    var opacity = Transparency.standard

    static func clamp(_ v: Double) -> Double {
        let stepped = (min(max(v, lowest), highest) / step).rounded() * step
        return (min(max(stepped, lowest), highest) * 100).rounded() / 100
    }

    /// More transparent means a lower background opacity.
    var canIncreaseTransparency: Bool { opacity > Self.lowest + 0.001 }
    var canDecreaseTransparency: Bool { opacity < Self.highest - 0.001 }
    mutating func moreTransparent() { opacity = Self.clamp(opacity - Self.step) }
    mutating func lessTransparent() { opacity = Self.clamp(opacity + Self.step) }

    /// The background opacity to draw with: 1 (opaque) when off, when the system asks for reduced
    /// transparency, or in full screen, where there is nothing behind the window.
    func effective(reduceTransparency: Bool, fullScreen: Bool) -> Double {
        (enabled && !reduceTransparency && !fullScreen) ? Self.clamp(opacity) : 1
    }
}
