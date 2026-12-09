import SwiftUI

/// The very faint falling-glyph background of the Connect screen: sparse columns of half-width
/// katakana and digits drifting slowly downward in the accent colour at very low alpha, faded out
/// behind the centre so text stays perfectly clean. At most 24 fps; paused under Reduce Motion.
struct GlyphRainView: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private static let glyphs: [String] = Array("ｱｲｳｴｵｶｷｸｹｺｻｼｽｾｿﾀﾁﾂﾃﾄﾅﾆﾇﾈﾊﾋﾌﾍﾎﾏﾐﾑﾒﾓﾔﾕﾖﾗﾘﾙﾚﾛﾜ0123456789").map { String($0) }
    private static let cell: CGFloat = 20

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 24.0, paused: reduceMotion)) { timeline in
            let time = timeline.date.timeIntervalSinceReferenceDate
            Canvas { context, size in
                GlyphRainView.draw(in: &context, size: size, time: time)
            } symbols: {
                ForEach(0..<GlyphRainView.glyphs.count, id: \.self) { index in
                    Text(GlyphRainView.glyphs[index])
                        .font(.system(size: 14, weight: .regular, design: .monospaced))
                        .foregroundColor(Theme.accent)
                        .tag(index)
                }
            }
        }
        .opacity(0.3)
        .mask {
            RadialGradient(
                gradient: Gradient(stops: [
                    Gradient.Stop(color: Color.black.opacity(0), location: 0),
                    Gradient.Stop(color: Color.black.opacity(0), location: 0.32),
                    Gradient.Stop(color: Color.black, location: 1),
                ]),
                center: .center,
                startRadius: 0,
                endRadius: 520
            )
        }
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }

    private static func draw(in context: inout GraphicsContext, size: CGSize, time: Double) {
        let columns = Int(size.width / cell) + 1
        let rows = Int(size.height / cell) + 2
        guard columns > 0, rows > 0 else { return }

        for column in 0..<columns {
            let seed = hash(column)
            // Only about 40% of the columns carry a drop at any time.
            if seed % 100 >= 40 { continue }

            let speed = 1.6 + Double(seed % 7) * 0.35 // cells per second
            let trail = 7 + seed % 9
            let span = Double(rows + trail + 8 + seed % 14)
            let head = (time * speed + Double(seed % 97)).truncatingRemainder(dividingBy: span)
            let headRow = Int(head)
            let x = CGFloat(column) * cell + cell / 2

            for step in 0..<trail {
                let row = headRow - step
                if row < 0 || row >= rows { continue }
                let fade = 1.0 - Double(step) / Double(trail)
                let alpha = step == 0 ? 0.6 : 0.34 * fade
                let flicker = Int(time * 1.5) &+ step
                let glyphIndex = hash(column &* 31 &+ row &* 17 &+ flicker) % glyphs.count
                guard let symbol = context.resolveSymbol(id: glyphIndex) else { continue }
                var layer = context
                layer.opacity = alpha
                layer.draw(symbol, at: CGPoint(x: x, y: CGFloat(row) * cell + cell / 2), anchor: .center)
            }
        }
    }

    /// A small, stable integer hash (splitmix64).
    private static func hash(_ value: Int) -> Int {
        var x = UInt64(bitPattern: Int64(value)) &+ 0x9E37_79B9_7F4A_7C15
        x = (x ^ (x >> 30)) &* 0xBF58_476D_1CE4_E5B9
        x = (x ^ (x >> 27)) &* 0x94D0_49BB_1331_11EB
        x = x ^ (x >> 31)
        return Int(x % 1_000_003)
    }
}
