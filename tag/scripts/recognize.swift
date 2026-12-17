import Foundation
import Vision
import CoreGraphics

// Raw grayscale frames arrive on stdin. Keep observations in memory only.
let width = 512, height = 288
let input = FileHandle.standardInput
while let bytes = try input.read(upToCount: width * height), !bytes.isEmpty {
    var data = bytes
    while data.count < width * height {
        guard let more = try input.read(upToCount: width * height - data.count), !more.isEmpty else {exit(2)}
        data.append(more)
    }
    try autoreleasepool {
        guard let provider = CGDataProvider(data: data as CFData),
              let image = CGImage(width: width, height: height, bitsPerComponent: 8, bitsPerPixel: 8,
                 bytesPerRow: width, space: CGColorSpaceCreateDeviceGray(), bitmapInfo: CGBitmapInfo(rawValue: 0),
                 provider: provider, decode: nil, shouldInterpolate: false, intent: .defaultIntent) else {exit(3)}
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = CommandLine.arguments.contains("--accurate") ? .accurate : .fast
        request.usesLanguageCorrection = false
        request.minimumTextHeight = 0.024
        try VNImageRequestHandler(cgImage:image).perform([request])
        var lines = [String]()
        for result in request.results ?? [] {
            if let text = result.topCandidates(1).first, text.confidence >= 0.25 {
                lines.append(text.string)
            }
        }
        let encoded = try JSONEncoder().encode(lines)
        print(String(decoding:encoded,as:UTF8.self))
    }
}
