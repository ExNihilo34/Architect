import SwiftUI

/// While Architect controls the PC's screen (Status.screen.active, PCs that list "screen"): a banner
/// under the navigation bar with Stop. The phone only watches and stops a run; it can never switch
/// screen control on, start a run or approve an action.
struct ScreenBanner: View {
    @Environment(AppModel.self) private var app
    @State private var stopping = false

    static let text = "Architect is controlling the PC."
    /// The line under the message box while a run is going on (sending waits for it).
    static let composerLine = "Architect is controlling the PC. You can send again when it has finished."

    var body: some View {
        HStack(spacing: Theme.Space.sm) {
            Image(systemName: "display")
                .font(.subheadline.weight(Theme.iconWeight))
                .foregroundStyle(Theme.warning)
                .accessibilityHidden(true)
            Text(ScreenBanner.text)
                .font(.subheadline)
                .foregroundStyle(Theme.text)
                .lineLimit(2)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: Theme.Space.xs)
            Button {
                stop()
            } label: {
                Text("Stop")
                    .font(.subheadline.weight(.medium))
                    .foregroundStyle(stopping ? Theme.textTertiary : Theme.text)
                    .padding(.horizontal, Theme.Space.sm)
                    .frame(minHeight: 32)
                    .background(
                        RoundedRectangle(cornerRadius: Theme.Radius.row, style: .continuous)
                            .fill(Theme.surface)
                    )
                    .overlay(
                        RoundedRectangle(cornerRadius: Theme.Radius.row, style: .continuous)
                            .strokeBorder(Theme.borderStrong, lineWidth: 1)
                    )
                    // 32 pt button, 44 pt touch area.
                    .frame(minHeight: 44)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(stopping)
            .accessibilityLabel("Stop screen control")
        }
        .padding(.leading, Theme.Space.md)
        .padding(.trailing, Theme.Space.sm)
        .frame(minHeight: 44)
        .background(Theme.surfaceRaised)
        .overlay(alignment: .bottom) { Hairline() }
        .accessibilityElement(children: .contain)
    }

    private func stop() {
        guard !stopping else { return }
        stopping = true
        Task { @MainActor in
            await app.stopScreen()
            stopping = false
        }
    }
}
