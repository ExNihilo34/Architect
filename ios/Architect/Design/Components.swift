import SwiftUI

/// A one-pixel divider in the border colour.
struct Hairline: View {
    @Environment(\.displayScale) private var displayScale
    var color: Color = Theme.border

    var body: some View {
        Rectangle()
            .fill(color)
            .frame(height: 1 / max(displayScale, 1))
            .accessibilityHidden(true)
    }
}

/// A small solid status dot.
struct StatusDot: View {
    var color: Color
    var size: CGFloat = 6

    var body: some View {
        Circle()
            .fill(color)
            .frame(width: size, height: size)
            .accessibilityHidden(true)
    }
}

/// A dot that pulses gently (used for "generating" and for the end of a streaming reply).
struct PulsingDot: View {
    var color: Color = Theme.accent
    var size: CGFloat = 8
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30.0, paused: reduceMotion)) { timeline in
            Circle()
                .fill(color)
                .frame(width: size, height: size)
                .opacity(PulsingDot.opacity(at: timeline.date, reduceMotion: reduceMotion))
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }

    static func opacity(at date: Date, reduceMotion: Bool) -> Double {
        if reduceMotion { return 1 }
        let phase = date.timeIntervalSinceReferenceDate * 2 * Double.pi / 1.4
        return 0.35 + 0.65 * (0.5 + 0.5 * sin(phase))
    }
}

/// Text that breathes softly while something is in progress (e.g. "Thinking…").
struct ShimmerText: View {
    let text: String
    var active: Bool
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30.0, paused: !active || reduceMotion)) { timeline in
            Text(text)
                .opacity(ShimmerText.opacity(at: timeline.date, active: active && !reduceMotion))
        }
    }

    static func opacity(at date: Date, active: Bool) -> Double {
        if !active { return 1 }
        let phase = date.timeIntervalSinceReferenceDate * 2 * Double.pi / 1.8
        return 0.55 + 0.45 * (0.5 + 0.5 * sin(phase))
    }
}

/// A slim 2 pt progress bar.
struct ProgressLine: View {
    var value: Double
    var color: Color = Theme.warning

    var body: some View {
        GeometryReader { proxy in
            ZStack(alignment: .leading) {
                Capsule().fill(Theme.active)
                Capsule()
                    .fill(color)
                    .frame(width: proxy.size.width * CGFloat(max(0, min(1, value))))
            }
        }
        .frame(height: 2)
        .animation(Theme.Motion.menu, value: value)
        .accessibilityElement()
        .accessibilityValue(Text("\(Int((max(0, min(1, value)) * 100).rounded())) percent"))
    }
}

/// Full-width primary button: accent fill, dark text.
struct PrimaryButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var isEnabled

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.body.weight(.semibold))
            .foregroundStyle(isEnabled ? Theme.onAccent : Theme.textTertiary)
            .multilineTextAlignment(.center)
            .padding(.horizontal, Theme.Space.md)
            .padding(.vertical, Theme.Space.sm)
            .frame(maxWidth: .infinity, minHeight: 50)
            .background(
                RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                    .fill(PrimaryButtonStyle.fill(enabled: isEnabled, pressed: configuration.isPressed))
            )
            .contentShape(RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
            .animation(Theme.Motion.quick, value: configuration.isPressed)
    }

    static func fill(enabled: Bool, pressed: Bool) -> Color {
        if !enabled { return Theme.active }
        return pressed ? Theme.accentPressed : Theme.accent
    }
}

/// Full-width secondary button: surface fill with a hairline border.
struct SecondaryButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var isEnabled

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.body.weight(.medium))
            .foregroundStyle(isEnabled ? Theme.text : Theme.textTertiary)
            .multilineTextAlignment(.center)
            .padding(.horizontal, Theme.Space.md)
            .padding(.vertical, Theme.Space.sm)
            .frame(maxWidth: .infinity, minHeight: 50)
            .background(
                RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                    .fill(configuration.isPressed ? Theme.surfaceRaised : Theme.surface)
            )
            .overlay(
                RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                    .strokeBorder(configuration.isPressed ? Theme.borderStrong : Theme.border, lineWidth: 1)
            )
            .contentShape(RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
            .animation(Theme.Motion.quick, value: configuration.isPressed)
    }
}

/// A plain row that shows the pressed fill while touched.
struct RowButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .background(configuration.isPressed ? Theme.active : Color.clear)
            .contentShape(Rectangle())
    }
}

/// A quiet round icon button (no fill until pressed), 44 pt touch target. The symbol follows
/// Dynamic Type up to the size that still fits its 32 pt pressed circle.
struct IconButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var isEnabled

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.callout.weight(Theme.iconWeight))
            .imageScale(.medium)
            .dynamicTypeSize(...DynamicTypeSize.accessibility1)
            .foregroundStyle(isEnabled ? Theme.textSecondary : Theme.textTertiary.opacity(0.6))
            .frame(width: 32, height: 32)
            .background(Circle().fill(configuration.isPressed ? Theme.active : Color.clear))
            .frame(width: 44, height: 44)
            .contentShape(Rectangle())
    }
}

/// A button in a toast ("Undo").
struct ToastAction {
    let label: String
    let run: @MainActor () -> Void
}

/// A transient message shown at the top of the screen.
struct ToastMessage: Identifiable, Equatable {
    let id = UUID()
    let text: String
    let icon: String
    let isError: Bool
    var action: ToastAction? = nil

    static func == (lhs: ToastMessage, rhs: ToastMessage) -> Bool {
        lhs.id == rhs.id
    }
}

struct ToastView: View {
    let toast: ToastMessage
    var onAction: () -> Void = {}

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.xs) {
            Image(systemName: toast.icon)
                .font(.subheadline.weight(Theme.iconWeight))
                .foregroundStyle(toast.isError ? Theme.danger : Theme.accent)
            Text(toast.text)
                .font(.subheadline)
                .foregroundStyle(Theme.text)
                .multilineTextAlignment(.leading)
                .fixedSize(horizontal: false, vertical: true)
            if let action = toast.action {
                Spacer(minLength: Theme.Space.xs)
                Button(action: onAction) {
                    Text(action.label)
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(Theme.accent)
                        .padding(.horizontal, Theme.Space.xs)
                        .frame(minHeight: 44)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .background(
            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                .fill(Theme.surfaceRaised)
        )
        .overlay(
            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                .strokeBorder(Theme.border, lineWidth: 1)
        )
        .shadow(color: Color.black.opacity(0.45), radius: 16, x: 0, y: 12)
        .shadow(color: Color.black.opacity(0.3), radius: 3, x: 0, y: 2)
        .padding(.horizontal, Theme.Space.xl)
        .accessibilityElement(children: toast.action == nil ? .combine : .contain)
    }
}

/// Shows the app's toast at the top of whatever is frontmost. Applied to the main screen and to
/// every sheet, because a sheet covers anything drawn underneath it; `isActive` keeps the main
/// screen's copy hidden while a sheet is up, so only one toast is ever visible.
struct ToastHost: ViewModifier {
    /// Just below a sheet's navigation bar, so the toast never covers its Done button.
    static let sheetTopPadding: CGFloat = 60

    @Environment(AppModel.self) private var app
    var topPadding: CGFloat = ToastHost.sheetTopPadding
    var isActive = true

    func body(content: Content) -> some View {
        content.overlay(alignment: .top) {
            ZStack {
                if isActive, let toast = app.toast {
                    ToastView(toast: toast) { app.runToastAction() }
                        .padding(.top, topPadding)
                        .transition(.move(edge: .top).combined(with: .opacity))
                        .onTapGesture { app.dismissToast() }
                        .id(toast.id)
                }
            }
            .animation(Theme.Motion.drawer, value: app.toast)
        }
    }
}

/// A loading placeholder bar with a soft breathing animation.
struct SkeletonBar: View {
    var width: CGFloat? = nil
    var height: CGFloat = 12
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 20.0, paused: reduceMotion)) { timeline in
            RoundedRectangle(cornerRadius: Theme.Radius.small, style: .continuous)
                .fill(Theme.surface)
                .opacity(SkeletonBar.opacity(at: timeline.date, reduceMotion: reduceMotion))
        }
        .frame(width: width, height: height)
        .frame(maxWidth: width == nil ? CGFloat.infinity : width, alignment: .leading)
        .accessibilityHidden(true)
    }

    static func opacity(at date: Date, reduceMotion: Bool) -> Double {
        if reduceMotion { return 1 }
        let phase = date.timeIntervalSinceReferenceDate * 2 * Double.pi / 1.6
        return 0.6 + 0.4 * (0.5 + 0.5 * sin(phase))
    }
}
