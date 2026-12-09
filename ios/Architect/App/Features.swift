import Foundation

/// What this PC's Architect can do, from `Status.features` (docs/API.md). The gate for everything
/// added in Architect 2.0: an Architect 1.0.x PC sends no `features`, and the app then looks and works as
/// it did. Never compare version numbers. Pure, so ArchitectTests can check the gates.
enum Features {
    static let tools = "tools"
    static let projects = "projects"
    static let screen = "screen"
    static let effort = "effort"
    static let queue = "queue"
    static let voice = "voice"
    /// Voice conversations and Architect's voice (Architect 2.2).
    static let talk = "talk"
    /// Message actions: edit and send again, versions, thumbs up or down, delete (Architect 2.2).
    static let messages = "messages"

    static func has(_ feature: String, in status: ArchitectStatus?) -> Bool {
        status?.features.contains(feature) ?? false
    }

    /// Architect is controlling the PC right now (the banner with Stop shows, sending waits). Only
    /// on a PC that lists "screen".
    static func screenRunning(_ status: ArchitectStatus?) -> Bool {
        has(screen, in: status) && status?.screen?.active == true
    }
}
