import Foundation
import Vision

let mode = CommandLine.arguments[1]
for path in CommandLine.arguments.dropFirst(2) {
    let request = VNRecognizeTextRequest()
    request.recognitionLanguages = ["ru-RU", "en-US"]
    request.recognitionLevel = .accurate
    try VNImageRequestHandler(url: URL(fileURLWithPath: path)).perform([request])
    let rows = (request.results ?? []).sorted { $0.boundingBox.midY > $1.boundingBox.midY }
    let text = rows.compactMap { row -> String? in
        guard let reading = row.topCandidates(1).first?.string else { return nil }
        if mode == "titles" {
            guard row.boundingBox.midY >= 0.52,
                  reading.filter({ $0.isLetter }).lowercased() == "определение" else { return nil }
            return String(Double(row.boundingBox.midX))
        }
        return reading
    }.joined(separator: "\n")
    print(text, terminator: "\u{000c}")
}
