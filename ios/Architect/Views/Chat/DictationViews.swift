import SwiftUI

/// The microphone in the composer (Architect 2.2). While the PC downloads voice typing, a thin ring
/// around it shows how far it got.
struct MicButton: View {
    let voice: VoiceStatus?
    let tap: () -> Void

    var body: some View {
        Button(action: tap) {
            ZStack {
                if voice?.state == "installing" {
                    Circle()
                        .stroke(Theme.border, lineWidth: 2)
                        .frame(width: 26, height: 26)
                    Circle()
                        .trim(from: 0, to: max(0.03, min(1, voice?.progress ?? 0)))
                        .stroke(Theme.accent, style: StrokeStyle(lineWidth: 2, lineCap: .round))
                        .rotationEffect(.degrees(-90))
                        .frame(width: 26, height: 26)
                }
                Image(systemName: "mic")
            }
        }
        .buttonStyle(IconButtonStyle())
        .accessibilityLabel(VoiceText.micLabel)
        .accessibilityValue(voice?.state == "installing" ? VoiceText.installing(voice?.progress ?? 0) : "")
        .accessibilityHint("Talk instead of typing. Your PC turns it into text.")
    }
}

/// Replaces the composer's bottom row while someone talks: ✕ drops the words, the bars move with
/// the voice, ✓ keeps the text in the box and the arrow keeps it and sends.
struct DictationBar: View {
    let dictation: DictationController
    let canSend: Bool
    let cancel: () -> Void
    let done: () -> Void
    let send: () -> Void
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    var body: some View {
        HStack(spacing: Theme.Space.xxs) {
            Button(action: cancel) {
                Image(systemName: "xmark")
            }
            .buttonStyle(IconButtonStyle())
            .accessibilityLabel("Cancel voice typing")

            HStack(spacing: Theme.Space.xs) {
                Circle()
                    .fill(dictation.phase == .listening ? Theme.accent : Theme.textTertiary)
                    .frame(width: 8, height: 8)
                    .accessibilityHidden(true)
                wave
                Text(label)
                    .font(.caption)
                    .foregroundStyle(Theme.textSecondary)
                    .lineLimit(1)
                    .layoutPriority(1)
                Text(VoiceText.clock(dictation.seconds))
                    .font(Theme.Typeface.meta)
                    .monospacedDigit()
                    .foregroundStyle(Theme.textTertiary)
            }
            .frame(maxWidth: .infinity)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("\(label) \(VoiceText.clock(dictation.seconds))")

            Button(action: done) {
                Image(systemName: "checkmark")
            }
            .buttonStyle(IconButtonStyle())
            .disabled(dictation.phase == .finishing)
            .accessibilityLabel("Done, keep the text")

            Button(action: send) {
                ZStack {
                    Circle().fill(canSend ? Theme.accent : Theme.active)
                    Image(systemName: "arrow.up")
                        .font(.system(size: 15, weight: Theme.iconWeight))
                        .foregroundStyle(canSend ? Theme.onAccent : Theme.textTertiary)
                }
                .frame(width: 32, height: 32)
                .frame(width: 44, height: 44)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(!canSend || dictation.phase == .finishing)
            .accessibilityLabel("Send")
        }
    }

    private var label: String {
        switch dictation.phase {
        case .starting: return VoiceText.starting
        case .finishing: return VoiceText.finishing
        default: return dictation.waitingForPC ? VoiceText.loadingModel : VoiceText.listening
        }
    }

    private var wave: some View {
        HStack(alignment: .center, spacing: 2) {
            ForEach(Array(dictation.levels.suffix(20).enumerated()), id: \.offset) { _, level in
                Capsule()
                    .fill(Theme.accent.opacity(0.85))
                    .frame(width: 2, height: 3 + CGFloat(level) * 17)
            }
        }
        .frame(height: 20)
        .animation(reduceMotion ? nil : .linear(duration: 0.05), value: dictation.levels)
        .accessibilityHidden(true)
    }
}
