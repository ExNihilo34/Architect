import SwiftUI

/// The voice conversation panel (Architect 2.2), in the message box's place while talking: the
/// microphone switch, the circle, what is happening (and what was heard), and End. The same as the
/// web app's panel. The circle is a ring while Architect listens, filled while the person talks or
/// Architect speaks (its size follows the voice), breathing while Architect writes, grey while the
/// microphone is paused. Hands-free: tap it to send now or to interrupt. Push to talk: hold it.
struct TalkPanel: View {
    @Environment(AppModel.self) private var app
    let talk: TalkController

    var body: some View {
        HStack(spacing: Theme.Space.sm) {
            if talk.push {
                // (Nothing to pause: the microphone listens only while the circle is held.)
                Color.clear.frame(width: 44, height: 44)
            } else {
                Button {
                    talk.toggleMute()
                } label: {
                    Image(systemName: talk.muted ? "mic.slash.fill" : "mic.fill")
                        .font(.body.weight(Theme.iconWeight))
                        .foregroundStyle(talk.muted ? Theme.danger : Theme.textSecondary)
                        .frame(width: 44, height: 44)
                        .background(Circle().fill(talk.muted ? Theme.danger.opacity(0.16) : Theme.active))
                        .contentShape(Circle())
                }
                .buttonStyle(.plain)
                .disabled(talk.phase == .starting)
                .accessibilityLabel(talk.muted ? TalkRules.Words.unmute : TalkRules.Words.mute)
                .accessibilityAddTraits(talk.muted ? .isSelected : [])
            }
            TalkOrb(talk: talk)
            VStack(alignment: .leading, spacing: 2) {
                Text(talk.title)
                    .font(.subheadline.weight(.medium))
                    .foregroundStyle(Theme.text)
                    .lineLimit(1)
                Text(talk.hint)
                    .font(.footnote)
                    .foregroundStyle(Theme.textSecondary)
                    .lineLimit(2, reservesSpace: true)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .accessibilityElement(children: .combine)
            .accessibilityAddTraits(.updatesFrequently)
            Button {
                talk.end()
            } label: {
                Image(systemName: "xmark")
                    .font(.body.weight(Theme.iconWeight))
                    .foregroundStyle(Theme.textSecondary)
                    .frame(width: 44, height: 44)
                    .background(Circle().fill(Theme.active))
                    .contentShape(Circle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(TalkRules.Words.end)
        }
        .padding(Theme.Space.sm)
        .frame(minHeight: 88)
        .background(
            RoundedRectangle(cornerRadius: Theme.Radius.composer, style: .continuous)
                .fill(Theme.surface)
        )
        .overlay(
            RoundedRectangle(cornerRadius: Theme.Radius.composer, style: .continuous)
                .strokeBorder(Theme.accent.opacity(0.35), lineWidth: 1)
        )
        .shadow(color: Color.black.opacity(0.25), radius: 10, x: 0, y: 4)
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Voice conversation")
        // The voice was switched off, or a part went missing, while talking: the conversation ends.
        .onChange(of: TalkRules.talkAction(features: app.features, voice: app.status?.voice, speech: app.status?.speech)) { _, action in
            let message = app.status?.speech?.message ?? ""
            talk.statusChanged(action: action, message: message.isEmpty ? (app.status?.voice?.message ?? "") : message)
        }
    }
}

/// The circle in the middle of the panel.
private struct TalkOrb: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    let talk: TalkController
    @State private var breathing = false

    private var filled: Bool {
        switch talk.phase {
        case .hearing, .speaking, .writing, .thinking: return true
        default: return false
        }
    }

    private var breathes: Bool {
        talk.phase == .starting || talk.phase == .writing || talk.phase == .thinking
    }

    private var haloOpacity: Double {
        switch talk.phase {
        case .paused: return 0
        case .hearing, .speaking: return 1
        default: return talk.holding ? 1 : 0.6
        }
    }

    private var ringColor: Color {
        switch talk.phase {
        case .starting: return Theme.borderStrong
        case .paused: return Theme.textTertiary
        default: return Theme.accent
        }
    }

    var body: some View {
        let scale = reduceMotion ? 1 : TalkRules.orbScale(talk.level)
        ZStack {
            Circle()
                .fill(Theme.accentSubtle)
                .padding(2)
                .opacity(haloOpacity)
                .scaleEffect(talk.push && talk.holding ? 1.12 : 1)
            Circle()
                .fill(filled ? Theme.accent : Color.clear)
                .overlay(
                    Circle().strokeBorder(filled ? Color.clear : ringColor, lineWidth: 3)
                )
                .frame(width: 34, height: 34)
                .scaleEffect(scale)
                .opacity(breathes && breathing && !reduceMotion ? 0.45 : 1)
        }
        .frame(width: 56, height: 56)
        .contentShape(Circle())
        .animation(.easeOut(duration: 0.12), value: talk.level)
        .animation(Theme.Motion.drawer, value: talk.phase)
        .animation(Theme.Motion.drawer, value: talk.holding)
        .onAppear { breathe() }
        .onChange(of: breathes) { _, _ in breathe() }
        .modifier(OrbGesture(talk: talk))
        .accessibilityElement()
        .accessibilityLabel(talk.orbLabel)
        .accessibilityAddTraits(.isButton)
        .accessibilityAction {
            if talk.push {
                // VoiceOver: a double tap starts a turn, another ends it.
                if talk.holding { talk.holdUp() } else { talk.holdDown() }
            } else {
                talk.orbTapped()
            }
        }
    }

    /// The gentle fade in and out while Architect writes (none with Reduce Motion).
    private func breathe() {
        guard breathes && !reduceMotion else {
            withAnimation(.easeInOut(duration: 0.2)) { breathing = false }
            return
        }
        breathing = false
        withAnimation(.easeInOut(duration: 0.8).repeatForever(autoreverses: true)) {
            breathing = true
        }
    }
}

/// Hands-free: a tap. Push to talk: held down while talking.
private struct OrbGesture: ViewModifier {
    let talk: TalkController

    func body(content: Content) -> some View {
        if talk.push {
            content.gesture(
                DragGesture(minimumDistance: 0)
                    .onChanged { _ in
                        if !talk.holding {
                            Haptics.selection()
                            talk.holdDown()
                        }
                    }
                    .onEnded { _ in
                        talk.holdUp()
                    }
            )
        } else {
            content.onTapGesture {
                talk.orbTapped()
            }
        }
    }
}

/// The sound-wave button in Send's place while the message box is empty: starts a voice
/// conversation (or first sets up what it needs).
struct TalkButton: View {
    @Environment(AppModel.self) private var app
    let tap: () -> Void

    private var installing: Bool {
        TalkRules.talkAction(features: app.features, voice: app.status?.voice, speech: app.status?.speech) == "wait"
    }

    var body: some View {
        Button(action: tap) {
            ZStack {
                Circle().fill(installing ? Theme.active : Theme.accent)
                Image(systemName: "waveform")
                    .font(.system(size: 15, weight: .semibold))
                    .foregroundStyle(installing ? Theme.textTertiary : Theme.onAccent)
            }
            .frame(width: 32, height: 32)
            .frame(width: 44, height: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(TalkRules.Words.talk)
    }
}
