import SwiftUI

/// Small formatters for metadata lines.
enum Format {
    static func bytes(_ value: Int64) -> String {
        guard value > 0 else { return "" }
        return ByteCountFormatter.string(fromByteCount: value, countStyle: .file)
    }

    /// "42 tok/s · 1,204 tokens · Gemma 4 12B"
    static func stats(for message: ChatMessage) -> String {
        var parts: [String] = []
        if let stats = message.stats {
            if let speed = stats.tokensPerSecond, speed > 0 {
                parts.append(String(format: "%.0f tok/s", speed))
            }
            if let tokens = stats.completionTokens, tokens > 0 {
                parts.append(tokens == 1 ? "1 token" : "\(tokens.formatted()) tokens")
            }
        }
        if !message.modelName.isEmpty {
            parts.append(message.modelName)
        }
        return parts.joined(separator: " · ")
    }

    /// "Thought for 12 s"
    static func thinkingTitle(for message: ChatMessage) -> String {
        if let milliseconds = message.stats?.thinkingMs, milliseconds > 0 {
            let seconds = max(1, Int((Double(milliseconds) / 1000).rounded()))
            return "Thought for \(seconds) s"
        }
        return "Thought for a moment"
    }

    /// "Q4_K_M · 7.3 GB"
    static func modelDetail(_ model: AIModel) -> String {
        var parts: [String] = []
        if !model.quant.isEmpty { parts.append(model.quant) }
        let size = bytes(model.sizeBytes)
        if !size.isEmpty { parts.append(size) }
        return parts.joined(separator: " · ")
    }

    static func fitColor(_ fit: String) -> Color {
        switch fit {
        case "gpu":
            return Theme.accent
        case "partial", "cpu":
            return Theme.warning
        case "too-big":
            return Theme.danger
        default:
            return Theme.textTertiary
        }
    }

    static func starTitle(_ starred: Bool) -> String {
        starred ? "Unstar" : "Star"
    }

    static func starIcon(_ starred: Bool) -> String {
        starred ? "star.slash" : "star"
    }

    static func percent(_ value: Double) -> String {
        "\(Int((max(0, min(1, value)) * 100).rounded()))%"
    }
}
