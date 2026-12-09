import SwiftUI

/// Architect's mark: a thin round ring with one short vertical "falling glyph" stroke, right of
/// centre, that enters through the top of the ring and fades out before the middle. Same geometry
/// as packaging/make_icons.py (MarkStyle) and architect/web/icons/favicon.svg.
struct LogoMark: View {
    var size: CGFloat = 28
    var color: Color = Theme.accent

    var body: some View {
        Canvas { context, canvasSize in
            LogoMark.draw(in: &context, size: canvasSize, color: color)
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }

    /// Geometry relative to the ring's outer diameter D.
    private struct Style {
        let ring: CGFloat       // ring stroke width / D
        let glyph: CGFloat      // glyph stroke width / ring stroke width
        let offset: CGFloat     // glyph x right of the ring centre / D
        let overshoot: CGFloat  // how far the glyph starts above the ring's top centreline / D
        let reach: CGFloat      // where the fade ends, relative to the ring centre / D (negative: above)
    }

    private static let full = Style(ring: 0.095, glyph: 0.7, offset: 0.142, overshoot: 0.064, reach: -0.13)
    private static let small = Style(ring: 0.12, glyph: 0.7, offset: 0.142, overshoot: 0.07, reach: -0.1)
    private static let tiny = Style(ring: 0.14, glyph: 0.8, offset: 0.142, overshoot: 0.07, reach: -0.06)

    /// Draws the mark centred in a square of `size`.
    static func draw(in context: inout GraphicsContext, size: CGSize, color: Color) {
        let side = min(size.width, size.height)
        let style: Style = side <= 18 ? tiny : (side < 32 ? small : full)

        // The mark is (D/2 + r + overshoot*D + g/2) tall; fit that height to the square.
        let ringW = style.ring
        let radiusRatio = (1 - ringW) / 2
        let glyphW = ringW * style.glyph
        let heightRatio = 0.5 + radiusRatio + style.overshoot + glyphW / 2
        let diameter = side / heightRatio
        let ringWidth = ringW * diameter
        let radius = radiusRatio * diameter
        let glyphWidth = glyphW * diameter
        let topExtent = radius + style.overshoot * diameter + glyphWidth / 2
        let markHeight = topExtent + diameter / 2
        let centerX = size.width / 2
        let centerY = (size.height - markHeight) / 2 + topExtent

        // Ring.
        let ringRect = CGRect(x: centerX - radius, y: centerY - radius, width: radius * 2, height: radius * 2)
        context.stroke(Path(ellipseIn: ringRect), with: .color(color), lineWidth: ringWidth)

        // Falling glyph: solid until it crosses the ring's centreline, then fading out.
        let glyphX = centerX + style.offset * diameter
        let glyphTop = centerY - radius - style.overshoot * diameter - glyphWidth / 2
        let glyphBottom = centerY + style.reach * diameter
        let length = glyphBottom - glyphTop
        guard length > 0 else { return }
        let dx = glyphX - centerX
        let crossY = centerY - (max(0, radius * radius - dx * dx)).squareRoot()
        let solidUntil = max(0, min(1, (crossY - glyphTop) / length))
        let fadeMid = solidUntil + (1 - solidUntil) * 0.5
        let gradient = Gradient(stops: [
            Gradient.Stop(color: color, location: 0),
            Gradient.Stop(color: color, location: solidUntil),
            Gradient.Stop(color: color.opacity(0.43), location: fadeMid),
            Gradient.Stop(color: color.opacity(0), location: 1),
        ])
        let glyphRect = CGRect(x: glyphX - glyphWidth / 2, y: glyphTop, width: glyphWidth, height: length)
        context.fill(
            Path(roundedRect: glyphRect, cornerRadius: glyphWidth / 2),
            with: .linearGradient(
                gradient,
                startPoint: CGPoint(x: glyphX, y: glyphTop),
                endPoint: CGPoint(x: glyphX, y: glyphBottom)
            )
        )
    }
}

/// The mark plus the "Architect" wordmark in the monospace face.
struct BrandLockup: View {
    var body: some View {
        HStack(spacing: Theme.Space.xs) {
            LogoMark(size: 18)
            Text("Architect")
                .font(Theme.Typeface.wordmark)
                .tracking(0.3)
                .foregroundStyle(Theme.text)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Architect")
    }
}
