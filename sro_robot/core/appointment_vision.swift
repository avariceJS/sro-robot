import Foundation
import Vision

let requestMode = CommandLine.arguments[1]
let withWords = requestMode.hasSuffix("-words")
let mode = withWords ? String(requestMode.dropLast(6)) : requestMode

// Preserve the two existing reading orders. Index the tokens once per
// observation, including placeholders for words without reliable geometry.
func wordBoxes(_ candidate: VNRecognizedText) -> [[Any]] {
    let text = candidate.string
    return text.split(whereSeparator: { $0.isWhitespace }).map { token -> [Any] in
        let range = token.startIndex..<token.endIndex
        guard let box = try? candidate.boundingBox(for: range) else { return [String(token)] }
        let rect = box.boundingBox
        guard rect.minX >= 0, rect.maxX <= 1, rect.minY >= 0, rect.maxY <= 1,
              rect.width > 0, rect.height > 0 else { return [String(token)] }
        return [String(token), Double(rect.minX), Double(1 - rect.maxY), Double(rect.width), Double(rect.height)]
    }
}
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
    if mode == "caption-date" {
        // Restrict the isolated line to the docket row's vicinity and above
        // the first judge/body clause. Other dates in the act cannot qualify.
        let cases = rows.filter { _, row, text in
            row.boundingBox.midY >= 0.53 && text.string.range(
                of: #"(?i)(?:[АA]\s?\d{1,2}|СИП)\s?[-–—]\s?\d{1,7}\s?/\s?\d{4}"#,
                options: .regularExpression) != nil
        }
        let body = rows.filter { _, _, text in
            text.string.range(of: #"(?i)судья|рассмотрев|ознакомившись|в составе"#,
                              options: .regularExpression) != nil
        }.map { $0.1.boundingBox.midY }.max()
        if cases.count == 1, let body = body {
            let docket = cases[0].1.boundingBox.midY
            for (_, row, text) in rows where row.boundingBox.midY > body
                    && abs(row.boundingBox.midY - docket) < 0.12 {
                if text.string.range(of: #"(?i)января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря"#,
                                     options: .regularExpression) != nil {
                    let r = row.boundingBox
                    print("\(Double(r.minX)) \(Double(1-r.maxY)) \(Double(r.maxX)) \(Double(1-r.minY))")
                }
            }
        }
        continue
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
    if mode == "case-boxes" {
        // Token geometry follows the recognized glyphs, including a sloped
        // baseline; the enclosing row rectangle would also include its label.
        let pattern = #"\b(?:[АA]\s?\d{1,2}|СИП)\s?[-–—]\s?\d{1,7}\s?/\s?\d{4}\b"#
        let regex = try NSRegularExpression(pattern: pattern, options: [.caseInsensitive])
        var boxes: [[String: Any]] = []
        for (_, row, candidate) in rows where row.boundingBox.midY >= 0.60 {
            let text = candidate.string
            for match in regex.matches(in: text, range: NSRange(text.startIndex..., in: text)) {
                guard let range = Range(match.range, in: text),
                      let box = try? candidate.boundingBox(for: range) else { continue }
                // Pillow QUAD uses top-origin TL, BL, BR, TR points.
                let quad = [box.topLeft, box.bottomLeft, box.bottomRight, box.topRight].map {
                    [Double($0.x), Double(1 - $0.y)]
                }
                guard quad.flatMap({ $0 }).allSatisfy({ $0.isFinite && $0 >= 0 && $0 <= 1 }) else { continue }
                boxes.append(["text": String(text[range]), "quad": quad])
            }
        }
        let data = try JSONSerialization.data(withJSONObject: boxes, options: [.sortedKeys])
        print(String(decoding: data, as: UTF8.self), terminator: "\u{000c}")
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
    let words = withWords ? Dictionary(uniqueKeysWithValues: rows.map { ($0.0, wordBoxes($0.2)) }) : [:]
    func emit(_ reading: String, _ indices: [Int]) {
        print(reading, terminator: "\u{000c}")
        if withWords {
            let tokens = indices.flatMap { words[$0] ?? [] }
            let data = try? JSONSerialization.data(withJSONObject: tokens)
            print(data.map { String(decoding: $0, as: UTF8.self) } ?? "[]", terminator: "\u{000c}")
        }
    }
    emit(text, midpoint.map { $0.0 })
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
        emit(margin.map { $0.2 }.joined(separator: "\n"), margin.map { $0.0 })
    }
}
