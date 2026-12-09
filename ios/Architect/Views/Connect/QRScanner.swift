import SwiftUI
import Vision
import VisionKit

/// Full-screen camera view that reads the pairing QR code shown by Architect on the PC.
struct ScannerScreen: View {
    var onResult: (String) -> Void
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            QRScannerView(onFound: onResult)
                .ignoresSafeArea()
            VStack(spacing: 0) {
                HStack {
                    Spacer()
                    Button {
                        dismiss()
                    } label: {
                        Image(systemName: "xmark")
                            .font(.subheadline.weight(Theme.iconWeight))
                            .imageScale(.medium)
                            .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
                            .foregroundStyle(Theme.text)
                            .frame(width: 36, height: 36)
                            .background(Circle().fill(Theme.surfaceRaised.opacity(0.9)))
                            .frame(width: 44, height: 44)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Cancel")
                }
                .padding(.horizontal, Theme.Space.sm)
                .padding(.top, Theme.Space.xxs)
                Spacer()
                Text("Point your camera at the QR code in Architect → Settings → Connect iPhone on your PC.")
                    .font(.subheadline)
                    .foregroundStyle(Theme.text)
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, Theme.Space.md)
                    .padding(.vertical, Theme.Space.sm)
                    .background(
                        RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                            .fill(Theme.surfaceRaised.opacity(0.92))
                    )
                    .padding(.horizontal, Theme.Space.xl)
                    .padding(.bottom, Theme.Space.xxl)
            }
        }
        .preferredColorScheme(.dark)
    }
}

/// VisionKit's data scanner, limited to QR codes. Only presented when
/// `DataScannerViewController.isSupported && DataScannerViewController.isAvailable`.
struct QRScannerView: UIViewControllerRepresentable {
    var onFound: (String) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(onFound: onFound)
    }

    func makeUIViewController(context: Context) -> DataScannerViewController {
        let scanner = DataScannerViewController(
            recognizedDataTypes: [.barcode(symbologies: [.qr])],
            isHighlightingEnabled: true
        )
        scanner.delegate = context.coordinator
        return scanner
    }

    func updateUIViewController(_ scanner: DataScannerViewController, context: Context) {
        if !scanner.isScanning {
            try? scanner.startScanning()
        }
    }

    static func dismantleUIViewController(_ scanner: DataScannerViewController, coordinator: Coordinator) {
        scanner.stopScanning()
    }

    @MainActor
    final class Coordinator: NSObject, DataScannerViewControllerDelegate {
        private let onFound: (String) -> Void
        private var delivered = false

        init(onFound: @escaping (String) -> Void) {
            self.onFound = onFound
        }

        func dataScanner(_ dataScanner: DataScannerViewController, didAdd addedItems: [RecognizedItem], allItems: [RecognizedItem]) {
            for item in addedItems {
                deliver(item)
            }
        }

        func dataScanner(_ dataScanner: DataScannerViewController, didTapOn item: RecognizedItem) {
            deliver(item)
        }

        private func deliver(_ item: RecognizedItem) {
            guard !delivered else { return }
            if case .barcode(let barcode) = item, let payload = barcode.payloadStringValue, !payload.isEmpty {
                delivered = true
                Haptics.selection()
                onFound(payload)
            }
        }
    }
}
