import UIKit

/// An image picked in the composer, ready to send.
struct ImageAttachment: Identifiable {
    let id = UUID()
    let dataURL: String
    let thumbnail: UIImage
}

/// The result of encoding a picked photo off the main thread (plain data only).
struct EncodedImage: Sendable {
    let dataURL: String
    let thumbnailData: Data
}

enum ImageEncoder {
    /// Downscales to at most `maxDimension` pixels on the long side (fixing orientation on the way)
    /// and encodes as a JPEG (quality 0.8) data URL, as the server expects.
    static func encode(_ data: Data, maxDimension: CGFloat = 1600) -> EncodedImage? {
        guard let image = UIImage(data: data) else { return nil }
        let scaled = render(image, maxDimension: maxDimension)
        guard let jpeg = scaled.jpegData(compressionQuality: 0.8) else { return nil }
        let url = "data:image/jpeg;base64," + jpeg.base64EncodedString()
        let thumbnail = render(scaled, maxDimension: 240).jpegData(compressionQuality: 0.85) ?? Data()
        return EncodedImage(dataURL: url, thumbnailData: thumbnail)
    }

    /// Builds the composer attachment from an encoded photo.
    static func attachment(from encoded: EncodedImage) -> ImageAttachment {
        let thumbnail = UIImage(data: encoded.thumbnailData) ?? UIImage()
        return ImageAttachment(dataURL: encoded.dataURL, thumbnail: thumbnail)
    }

    private static func render(_ image: UIImage, maxDimension: CGFloat) -> UIImage {
        let pixelWidth = image.size.width * image.scale
        let pixelHeight = image.size.height * image.scale
        let longest = max(pixelWidth, pixelHeight)
        guard longest > 0 else { return image }
        let ratio = min(1, maxDimension / longest)
        let target = CGSize(width: max(1, (pixelWidth * ratio).rounded()), height: max(1, (pixelHeight * ratio).rounded()))

        let format = UIGraphicsImageRendererFormat()
        format.scale = 1
        format.opaque = true
        let renderer = UIGraphicsImageRenderer(size: target, format: format)
        return renderer.image { context in
            UIColor.white.setFill()
            context.fill(CGRect(origin: .zero, size: target))
            image.draw(in: CGRect(origin: .zero, size: target))
        }
    }
}

/// Decodes `data:` image URLs from messages once and keeps them in memory.
final class ImageCache {
    static let shared = ImageCache()
    private let cache = NSCache<NSString, UIImage>()

    func image(for dataURL: String, key: String) -> UIImage? {
        let cacheKey = key as NSString
        if let cached = cache.object(forKey: cacheKey) { return cached }
        guard let comma = dataURL.firstIndex(of: ",") else { return nil }
        let encoded = String(dataURL[dataURL.index(after: comma)...])
        guard let data = Data(base64Encoded: encoded, options: .ignoreUnknownCharacters),
              let image = UIImage(data: data) else { return nil }
        cache.setObject(image, forKey: cacheKey)
        return image
    }
}
