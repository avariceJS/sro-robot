import Foundation
import Vision

let mode = CommandLine.arguments[1]
for path in CommandLine.arguments.dropFirst(2) {
    let request = VNRecognizeTextRequest()
    request.recognitionLanguages = ["ru-RU", "en-US"]
    request.recognitionLevel = .accurate
    try VNImageRequestHandler(url: URL(fileURLWithPath: path)).perform([request])
    let rows = (request.results ?? []).enumerated().compactMap { index, row
        -> (Int, VNRecognizedTextObservation, VNRecognizedText)? in
        guard let candidate = row.topCandidates(1).first else { return nil }
        return (index, row, candidate)
    }
    if mode == "layout" {
        let boxes = rows.compactMap { _, row, candidate -> String? in
            let rect = row.boundingBox
            guard candidate.string.count >= 12, rect.width > 0.025 else { return nil }
            return "\(Double(rect.minX)) \(Double(rect.maxX)) \(Double(rect.midY))"
        }
        print(boxes.joined(separator: "\n"), terminator: "\u{000c}")
        continue
    }
    let midpoint = rows.sorted {
        let a = $0.1.boundingBox.midY, b = $1.1.boundingBox.midY
        return a == b ? $0.0 < $1.0 : a > b
    }
    let text = midpoint.compactMap { _, row, candidate -> String? in
        let reading = candidate.string
        if mode == "titles" {
            guard row.boundingBox.midY >= 0.52,
                  reading.filter({ $0.isLetter }).lowercased() == "определение" else { return nil }
            return String(Double(row.boundingBox.midX))
        }
        return reading
    }.joined(separator: "\n")
    print(text, terminator: "\u{000c}")
    if mode == "page" {
        // Different line lengths change the enclosing midpoint on a skewed page.
        // Compare each oriented baseline at the same left margin. This keeps
        // centered headings and short fragments from crossing adjacent lines.
        var margin: [(Int, CGFloat, String)] = []
        for (index, row, candidate) in rows {
            let range = candidate.string.startIndex..<candidate.string.endIndex
            var y = row.boundingBox.midY
            if let box = try? candidate.boundingBox(for: range), box.bottomLeft.y.isFinite {
                y = box.bottomLeft.y
                let dx = box.bottomRight.x - box.bottomLeft.x
                let slope = dx > 0.05 ? (box.bottomRight.y - box.bottomLeft.y) / dx : 0
                if slope.isFinite && abs(slope) <= 0.25 {
                    y -= slope * box.bottomLeft.x
                }
            }
            margin.append((index, y, candidate.string))
        }
        margin.sort { a, b in a.1 == b.1 ? a.0 < b.0 : a.1 > b.1 }
        print(margin.map { $0.2 }.joined(separator: "\n"), terminator: "\u{000c}")
    }
}
