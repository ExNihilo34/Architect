import SwiftUI
import UIKit

extension Color {
    /// Creates a colour from a 0xRRGGBB value in the sRGB colour space.
    init(hex: UInt32, opacity: Double = 1) {
        let red = Double((hex >> 16) & 0xFF) / 255.0
        let green = Double((hex >> 8) & 0xFF) / 255.0
        let blue = Double(hex & 0xFF) / 255.0
        self.init(.sRGB, red: red, green: green, blue: blue, opacity: opacity)
    }
}

/// Architect's design tokens (docs/dev/WEB_UI.md, "Design tokens"). Shared with the web app.
/// Use nothing else for colour, spacing, radii or motion.
enum Theme {
    // MARK: Surfaces

    static let bg = Color(hex: 0x0D0F0E)
    static let sidebar = Color(hex: 0x111412)
    static let surface = Color(hex: 0x161A17)
    static let surfaceRaised = Color(hex: 0x1B201C)
    static let codeBg = Color(hex: 0x0A0C0B)

    // MARK: Fills and lines

    static let hover = Color(hex: 0xFFFFFF, opacity: 0.05)
    static let active = Color(hex: 0xFFFFFF, opacity: 0.08)
    /// Hairlines and card borders. With Increase Contrast on it becomes `borderStrong`.
    static let border = contrastAware(UIColor(white: 1, alpha: 0.08), increased: UIColor(white: 1, alpha: 0.14))
    static let borderStrong = Color(hex: 0xFFFFFF, opacity: 0.14)

    // MARK: Text

    static let text = Color(hex: 0xE8ECE9)
    static let textSecondary = Color(hex: 0xA7B0AA)
    /// Placeholders, timestamps, section labels. With Increase Contrast on it becomes `textSecondary`.
    static let textTertiary = contrastAware(rgb(0x828D86), increased: rgb(0xA7B0AA))

    // MARK: Accent and states

    static let accent = Color(hex: 0x3DD68C)
    static let accentHover = Color(hex: 0x5FE0A2)
    static let accentPressed = Color(hex: 0x2FBF7A)
    static let accentSubtle = Color(hex: 0x3DD68C, opacity: 0.12)
    static let onAccent = Color(hex: 0x06140D)
    static let warning = Color(hex: 0xE5B454)
    static let danger = Color(hex: 0xF07A72)

    /// The 4 pt spacing grid.
    enum Space {
        static let xxs: CGFloat = 4
        static let xs: CGFloat = 8
        static let sm: CGFloat = 12
        static let md: CGFloat = 16
        static let lg: CGFloat = 20
        static let xl: CGFloat = 24
        static let xxl: CGFloat = 32
        static let xxxl: CGFloat = 48
        static let huge: CGFloat = 64
    }

    /// Corner radii.
    enum Radius {
        static let small: CGFloat = 6
        static let row: CGFloat = 8
        static let card: CGFloat = 12
        static let dialog: CGFloat = 16
        static let bubble: CGFloat = 18
        static let composer: CGFloat = 22
    }

    /// Motion: one easing curve, three durations.
    enum Motion {
        static let quick = Animation.timingCurve(0.2, 0, 0, 1, duration: 0.12)
        static let menu = Animation.timingCurve(0.2, 0, 0, 1, duration: 0.16)
        static let drawer = Animation.timingCurve(0.2, 0, 0, 1, duration: 0.22)
    }

    /// Fonts. Everything is the system font with Dynamic Type; monospace only for the wordmark,
    /// metadata (stats, quant/size labels), code and the pairing code.
    enum Typeface {
        static let wordmark = Font.system(size: 15, weight: .medium, design: .monospaced)
        static let meta = Font.system(.caption, design: .monospaced)
        static let code = Font.system(.footnote, design: .monospaced)
        static let inlineCode = Font.system(.callout, design: .monospaced)
        static let greeting = Font.system(.title, design: .default, weight: .medium)
        static let greetingGlyph = Font.system(.title, design: .monospaced, weight: .regular)
        static let pairingCode = Font.system(.body, design: .monospaced, weight: .medium)
    }

    /// Size of SF Symbols in toolbars and icon buttons. One weight everywhere: .medium.
    static let iconWeight: Font.Weight = .medium

    // MARK: Increase Contrast

    /// A colour that follows Settings → Accessibility → Display & Text Size → Increase Contrast
    /// (the web app's `prefers-contrast: more`). Resolved by the system for every view, so each
    /// use of the token picks it up without reading the environment itself.
    private static func contrastAware(_ normal: UIColor, increased: UIColor) -> Color {
        Color(uiColor: UIColor { traits in
            traits.accessibilityContrast == .high ? increased : normal
        })
    }

    private static func rgb(_ hex: UInt32) -> UIColor {
        UIColor(
            red: CGFloat((hex >> 16) & 0xFF) / 255.0,
            green: CGFloat((hex >> 8) & 0xFF) / 255.0,
            blue: CGFloat(hex & 0xFF) / 255.0,
            alpha: 1
        )
    }
}
