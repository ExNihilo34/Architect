import AVFoundation
import SwiftUI
import VisionKit

/// First launch / after signing out: pair this iPhone with Architect on the PC.
struct ConnectView: View {
    @Environment(AppModel.self) private var app
    @State private var address = ""
    @State private var code = ""
    @State private var isWorking = false
    @State private var errorText: String? = nil
    @State private var showScanner = false
    @FocusState private var focusedField: Field?

    enum Field: Hashable {
        case address
        case code
    }

    var body: some View {
        ZStack {
            Theme.bg.ignoresSafeArea()
            GlyphRainView().ignoresSafeArea()
            GeometryReader { proxy in
                ScrollView {
                    content
                        .frame(maxWidth: 380)
                        .padding(.horizontal, Theme.Space.xl)
                        .padding(.vertical, Theme.Space.xxxl)
                        .frame(maxWidth: .infinity, minHeight: proxy.size.height)
                }
                .scrollBounceBehavior(.basedOnSize)
                .scrollDismissesKeyboard(.interactively)
            }
        }
        .onAppear {
            if address.isEmpty {
                address = app.serverAddress
            }
            if errorText == nil {
                errorText = app.connectNotice
            }
        }
        .fullScreenCover(isPresented: $showScanner) {
            ScannerScreen { payload in
                showScanner = false
                handleScan(payload)
            }
        }
    }

    private var content: some View {
        VStack(spacing: 0) {
            header
                .padding(.bottom, Theme.Space.xxl)
            fields
            if let errorText {
                ErrorLine(text: errorText)
                    .padding(.top, Theme.Space.sm)
                    .transition(.opacity)
            }
            actions
                .padding(.top, Theme.Space.xl)
            Text("Don't have a code? On your PC, open Architect → Settings → Connect iPhone.")
                .font(.footnote)
                .foregroundStyle(Theme.textTertiary)
                .multilineTextAlignment(.center)
                .padding(.top, Theme.Space.xl)
        }
        .animation(Theme.Motion.menu, value: errorText)
    }

    private var header: some View {
        VStack(spacing: Theme.Space.md) {
            LogoMark(size: 44)
            Text("Connect to Architect")
                .font(.title2.weight(.semibold))
                .foregroundStyle(Theme.text)
            Text("Enter your PC's address and the pairing code shown in Architect, or scan the QR code.")
                .font(.subheadline)
                .foregroundStyle(Theme.textSecondary)
                .multilineTextAlignment(.center)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private var fields: some View {
        VStack(spacing: 0) {
            FieldRow(label: "Server address") {
                TextField(
                    "Server address",
                    text: $address,
                    prompt: Text(verbatim: "https://your-pc.tailnet.ts.net").foregroundColor(Theme.textTertiary)
                )
                .keyboardType(.URL)
                .textContentType(.URL)
                .textInputAutocapitalization(.never)
                .autocorrectionDisabled()
                .submitLabel(.next)
                .focused($focusedField, equals: .address)
                .onSubmit { focusedField = .code }
            }
            Hairline()
                .padding(.leading, 14)
            FieldRow(label: "Pairing code") {
                TextField(
                    "Pairing code",
                    text: $code,
                    prompt: Text(verbatim: "ABCD-EFGH").foregroundColor(Theme.textTertiary)
                )
                .font(Theme.Typeface.pairingCode)
                .textInputAutocapitalization(.characters)
                .autocorrectionDisabled()
                .submitLabel(.go)
                .focused($focusedField, equals: .code)
                .onSubmit(connect)
                .onChange(of: code) { _, newValue in
                    let formatted = ServerAddress.formatCode(newValue)
                    if formatted != newValue {
                        code = formatted
                    }
                }
            }
        }
        .background(
            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                .fill(Theme.surface)
        )
        .overlay(
            RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                .strokeBorder(focusedField == nil ? Theme.border : Theme.borderStrong, lineWidth: 1)
        )
        .animation(Theme.Motion.quick, value: focusedField)
    }

    private var actions: some View {
        VStack(spacing: Theme.Space.sm) {
            Button(action: connect) {
                ZStack {
                    Text("Connect")
                        .opacity(isWorking ? 0 : 1)
                    if isWorking {
                        ProgressView()
                            .tint(Theme.onAccent)
                    }
                }
            }
            .buttonStyle(PrimaryButtonStyle())
            .disabled(!canConnect || isWorking)

            if DataScannerViewController.isSupported {
                Button(action: openScanner) {
                    Label("Scan QR code", systemImage: "qrcode.viewfinder")
                        .fontWeight(.medium)
                }
                .buttonStyle(SecondaryButtonStyle())
                .disabled(isWorking)
            }
        }
    }

    private var canConnect: Bool {
        !address.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && code.count == 9
    }

    // MARK: Actions

    private func connect() {
        guard canConnect, !isWorking else { return }
        focusedField = nil
        errorText = nil
        isWorking = true
        let address = self.address
        let code = self.code
        Task { @MainActor in
            do {
                try await app.pair(address: address, code: code)
            } catch {
                errorText = ConnectView.message(for: error)
                Haptics.error()
            }
            isWorking = false
        }
    }

    private func openScanner() {
        focusedField = nil
        Task { @MainActor in
            let granted = await CameraAccess.request()
            if granted && DataScannerViewController.isAvailable {
                showScanner = true
            } else {
                errorText = "Architect can't use the camera. Turn it on in the Settings app → Architect → Camera, or type the code instead."
            }
        }
    }

    private func handleScan(_ payload: String) {
        let parsed = ServerAddress.parsePairing(payload)
        if parsed.server == nil && parsed.code == nil {
            errorText = "That QR code isn't from Architect. On your PC, open Architect → Settings → Connect iPhone and scan the code there."
            return
        }
        if let server = parsed.server {
            address = ServerAddress.normalize(server)?.absoluteString ?? server
        }
        if let scannedCode = parsed.code {
            code = scannedCode
        }
        errorText = nil
        if canConnect {
            connect()
        } else {
            focusedField = address.isEmpty ? .address : .code
        }
    }

    /// Friendly text for pairing failures.
    static func message(for error: Error) -> String {
        guard let apiError = error as? APIError else {
            return APIError.unreachable.errorDescription ?? ""
        }
        switch apiError {
        // 403 is not a wrong code (that is 400): the PC refused the request for another reason
        // and says which, so its own message is shown (the default below).
        case .server(let status, _) where status == 400 || status == 404 || status == 410:
            return "That code didn't work or expired. Make a new one in Architect → Settings → Connect iPhone."
        case .server(429, _):
            return "Too many tries. Wait a few minutes, then try again."
        case .unauthorized:
            return "That code didn't work or expired. Make a new one in Architect → Settings → Connect iPhone."
        case .invalidResponse:
            return "That address answered, but it isn't Architect. Check the address in Architect → Settings → Connect iPhone."
        default:
            return apiError.errorDescription ?? ""
        }
    }
}

/// A labelled input inside the grouped field card.
private struct FieldRow<Content: View>: View {
    let label: String
    @ViewBuilder var content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: Theme.Space.xxs) {
            Text(label)
                .font(.caption.weight(.medium))
                .foregroundStyle(Theme.textTertiary)
            content
                .font(.body)
                .foregroundStyle(Theme.text)
                .tint(Theme.accent)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

/// An inline error: danger icon plus one plain sentence.
struct ErrorLine: View {
    let text: String

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: Theme.Space.xs) {
            Image(systemName: "exclamationmark.circle.fill")
                .font(.footnote.weight(Theme.iconWeight))
                .foregroundStyle(Theme.danger)
            Text(text)
                .font(.footnote)
                .foregroundStyle(Theme.textSecondary)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
        }
        .accessibilityElement(children: .combine)
    }
}

enum CameraAccess {
    static func request() async -> Bool {
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized:
            return true
        case .notDetermined:
            return await AVCaptureDevice.requestAccess(for: .video)
        default:
            return false
        }
    }
}
