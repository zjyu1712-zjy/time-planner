import Foundation
import CoreFoundation
import CryptoKit

typealias JSON = [String: Any]
let null = NSNull()
let gregorian = Calendar(identifier: .gregorian)

struct BridgeError: Error {
    let code: String
    let message: String
    var details: JSON
    init(_ code: String, _ message: String, _ details: JSON = [:]) {
        self.code = code
        self.message = message
        self.details = details
    }
}

func validString(_ value: Any?) -> Bool {
    guard let value = value as? String else { return false }
    return !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
}

func integer(_ value: Any?, in range: ClosedRange<Int>) -> Bool {
    guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
          let integer = Int(exactly: number.doubleValue) else { return false }
    return range.contains(integer)
}

func boolean(_ value: Any?) -> Bool {
    guard let number = value as? NSNumber else { return false }
    return CFGetTypeID(number) == CFBooleanGetTypeID()
}

func parseDay(_ input: String) -> DateComponents? {
    guard input.range(of: #"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"#, options: .regularExpression) != nil else {
        return nil
    }
    let parts = input.split(separator: "-").compactMap { Int($0) }
    guard parts.count == 3, parts[0] > 0 else { return nil }
    let components = DateComponents(calendar: gregorian, year: parts[0], month: parts[1], day: parts[2])
    return components.isValidDate ? components : nil
}

private let preciseISO: ISO8601DateFormatter = {
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    return formatter
}()

private let wholeISO = ISO8601DateFormatter()

func parseInstant(_ input: String) -> Date? {
    let input = input.uppercased()
    let expression = #"^[0-9]{4}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,9})?(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])$"#
    guard input.range(of: expression, options: .regularExpression) != nil,
          parseDay(String(input.prefix(10))) != nil else { return nil }
    return input.contains(".") ? preciseISO.date(from: input) : wholeISO.date(from: input)
}

func instant(_ date: Date) -> String { preciseISO.string(from: date) }

func day(_ components: DateComponents) -> String? {
    guard let year = components.year, let month = components.month, let day = components.day else { return nil }
    let value = String(format: "%04d-%02d-%02d", year, month, day)
    return parseDay(value) == nil ? nil : value
}

func offsetZone(_ date: String) -> TimeZone {
    let suffix = date.suffix(6)
    if let sign = suffix.first, sign == "+" || sign == "-",
       let hour = Int(suffix.dropFirst().prefix(2)), let minute = Int(suffix.suffix(2)),
       let zone = TimeZone(secondsFromGMT: (sign == "-" ? -1 : 1) * (hour * 3600 + minute * 60)) {
        return zone
    }
    return TimeZone(secondsFromGMT: 0)!
}

func encoded(_ object: JSON) throws -> Data {
    try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys, .withoutEscapingSlashes])
}

func fingerprint(_ fields: JSON) -> String {
    // Callers supply only JSON scalar, array, and dictionary values.
    SHA256.hash(data: try! encoded(fields)).map { String(format: "%02x", $0) }.joined()
}

enum MetadataKind: Equatable { case task, block, event }

private let metadataStart = "\n[time-planner]\n"
private let metadataEnd = "\n[/time-planner]"

func withMetadata(_ text: String, _ metadata: JSON) -> String {
    text + metadataStart + String(decoding: try! encoded(metadata), as: UTF8.self) + metadataEnd
}

private func metadataKind(_ fields: JSON) -> MetadataKind? {
    if fields["kind"] as? String == "standalone_event" {
        guard validString(fields["event_id"]), fields["task_id"] == nil, fields["block_id"] == nil,
              let start = (fields["saved_start"] as? String).flatMap(parseInstant),
              let end = (fields["saved_end"] as? String).flatMap(parseInstant), start < end else { return nil }
        return .event
    }
    guard validString(fields["task_id"]), fields["event_id"] == nil, fields["kind"] == nil else { return nil }
    if fields["block_id"] != nil {
        guard validString(fields["block_id"]), boolean(fields["locked"]),
              let start = (fields["saved_start"] as? String).flatMap(parseInstant),
              let end = (fields["saved_end"] as? String).flatMap(parseInstant), start < end else { return nil }
        return .block
    }
    guard fields["saved_start"] == nil, fields["saved_end"] == nil,
          fields["splittable"].map(boolean) ?? true,
          ["estimate_minutes", "remaining_minutes"].allSatisfy({
              fields[$0] == nil || fields[$0] is NSNull || integer(fields[$0], in: 0...Int.max)
          }) else { return nil }
    return .task
}

func splitNotes(_ notes: String, kind: MetadataKind) -> (text: String, metadata: JSON?) {
    var limit = notes.endIndex
    while let start = notes.range(of: metadataStart, options: .backwards, range: notes.startIndex..<limit) {
        limit = start.lowerBound
        guard let end = notes.range(of: metadataEnd, range: start.upperBound..<notes.endIndex),
              let object = try? JSONSerialization.jsonObject(with: Data(notes[start.upperBound..<end.lowerBound].utf8)),
              let fields = object as? JSON, let actualKind = metadataKind(fields) else { continue }
        // The last valid envelope owns the item. Do not reinterpret literal older examples
        // in user notes as task/block ownership when the item is a standalone event.
        guard actualKind == kind else { return (notes, nil) }
        return (String(notes[..<start.lowerBound]) + notes[end.upperBound...], fields)
    }
    return (notes, nil)
}

func mutationStatus(exists: Bool, identical: Bool, expected: String?, current: String?,
                    nativeID: String? = nil) -> String? {
    if exists && identical { return "unchanged" }
    if !exists { return expected == nil && nativeID == nil ? "created" : nil }
    return expected != nil && expected == current ? "updated" : nil
}

func validRange(_ fields: JSON) -> (Date, Date)? {
    guard let start = (fields["start"] as? String).flatMap(parseInstant),
          let end = (fields["end"] as? String).flatMap(parseInstant), start < end else { return nil }
    return (start, end)
}

func validateRequest(_ request: JSON) throws {
    func fail(_ field: String) -> BridgeError { BridgeError("invalid_request", "Invalid or missing \(field).") }
    func only(_ fields: JSON, _ names: [String]) throws {
        if let unknown = Set(fields.keys).subtracting(names).sorted().first { throw fail(unknown) }
    }
    func optional(_ fields: JSON, _ keys: [String], _ valid: (Any?) -> Bool) throws {
        for key in keys where fields[key] != nil && !valid(fields[key]) { throw fail(key) }
    }

    let action = request["action"] as? String
    switch action {
    case "doctor", "authorize", "setup", "authorize-calendar", "setup-calendar":
        try only(request, ["action"])
    case "calendar-snapshot", "calendar-apply":
        if let ids = request["calendar_ids"], !(ids is NSNull) {
            guard let ids = ids as? [String], ids.allSatisfy({ validString($0) }) else { throw fail("calendar_ids") }
        }
        if action == "calendar-snapshot" {
            try only(request, ["action", "start", "end", "calendar_ids"])
            guard validRange(request) != nil else { throw fail("calendar snapshot time range") }
        } else {
            try only(request, ["action", "operation", "expected_plan_calendar_id", "calendar_ids"])
            guard validString(request["expected_plan_calendar_id"]), let operation = request["operation"] as? JSON else {
                throw fail("calendar identity or operation")
            }
            try validateStandaloneOperation(operation)
        }
    case "snapshot", "apply":
        if let ids = request["calendar_ids"], !(ids is NSNull) {
            guard let ids = ids as? [String], ids.allSatisfy({ validString($0) }) else { throw fail("calendar_ids") }
        }
        if action == "snapshot" {
            try only(request, ["action", "start", "end", "calendar_ids"])
            guard validRange(request) != nil else { throw fail("snapshot time range") }
            return
        }
        try only(request, ["action", "operations", "calendar_ids", "task_fingerprints",
                           "expected_task_list_id", "expected_plan_calendar_id"])
        try optional(request, ["expected_task_list_id", "expected_plan_calendar_id"], validString)
        if let rawFingerprints = request["task_fingerprints"] {
            guard let fingerprints = rawFingerprints as? [String: String],
                  fingerprints.allSatisfy({ validString($0.key) && validString($0.value) }) else {
                throw fail("task_fingerprints")
            }
        }
        guard let operations = request["operations"] as? [JSON] else { throw fail("operations") }
        let common = ["op", "id", "expected_fingerprint"]
        var taskIDs = Set<String>()
        var blockIDs = Set<String>()
        for op in operations {
            try optional(op, ["id", "expected_fingerprint"], validString)
            switch op["op"] as? String {
            case "upsert_task", "complete_task":
                guard let id = op["task_id"] as? String, validString(id), taskIDs.insert(id).inserted else {
                    throw fail("missing or duplicate task_id")
                }
                if op["op"] as? String == "complete_task" {
                    try only(op, common + ["task_id"])
                    continue
                }
                try only(op, common + ["task_id", "title", "notes", "due", "due_date", "priority",
                                       "estimate_minutes", "remaining_minutes", "splittable", "completed"])
                try optional(op, ["title"], validString)
                try optional(op, ["notes"]) { $0 is String || $0 is NSNull }
                try optional(op, ["due"]) { $0 is NSNull || ($0 as? String).flatMap(parseInstant) != nil }
                try optional(op, ["due_date"]) { $0 is NSNull || ($0 as? String).flatMap(parseDay) != nil }
                guard !(op["due"] is String && op["due_date"] is String) else { throw fail("due/due_date") }
                try optional(op, ["priority"]) { integer($0, in: 0...9) }
                try optional(op, ["estimate_minutes", "remaining_minutes"]) { $0 is NSNull || integer($0, in: 0...Int.max) }
                try optional(op, ["splittable", "completed"], boolean)
            case "upsert_block", "delete_block":
                guard let id = op["block_id"] as? String, validString(id), blockIDs.insert(id).inserted else {
                    throw fail("missing or duplicate block_id")
                }
                if op["op"] as? String == "delete_block" {
                    try only(op, common + ["block_id"])
                    continue
                }
                try only(op, common + ["block_id", "task_id", "title", "start", "end", "alarm_minutes", "locked"])
                guard validString(op["task_id"]), validString(op["title"]), validRange(op) != nil else {
                    throw fail("block task_id, title or time range")
                }
                try optional(op, ["locked"], boolean)
                try optional(op, ["alarm_minutes"]) { integer($0, in: 0...Int.max) }
            default:
                throw fail("operation")
            }
        }
    default:
        throw fail("action")
    }
}

let taskFieldKeys = ["title", "notes", "due", "due_date", "priority", "estimate_minutes",
                     "remaining_minutes", "splittable", "completed"]

func mergedTaskFields(_ original: JSON, op: JSON) -> JSON {
    var fields = original
    for key in taskFieldKeys {
        guard let value = op[key] else { continue }
        fields[key] = key == "notes" && value is NSNull ? "" : value
    }
    if let due = (op["due"] as? String).flatMap(parseInstant) {
        fields["due"] = instant(due)
        fields["due_date"] = null
    } else if op["due_date"] is String {
        fields["due"] = null
    }
    if op["op"] as? String == "complete_task" { fields["completed"] = true }
    return fields
}

func overlap(_ start: Date, _ end: Date, _ otherStart: Date, _ otherEnd: Date) -> Bool {
    start < otherEnd && otherStart < end
}

func movedOrLocked(_ metadata: JSON, start: Date, end: Date) -> Bool {
    metadata["locked"] as? Bool == true ||
    (metadata["saved_start"] as? String).flatMap(parseInstant).map(instant) != instant(start) ||
    (metadata["saved_end"] as? String).flatMap(parseInstant).map(instant) != instant(end)
}

func canWriteBlock(start: Date, alarmMinutes: Int, now: Date) -> Bool {
    start.addingTimeInterval(-60 * Double(alarmMinutes)) > now
}

func sameFields(_ lhs: JSON, _ rhs: JSON, keys: [String]) -> Bool {
    let selected = Set(keys)
    return fingerprint(lhs.filter { selected.contains($0.key) }) == fingerprint(rhs.filter { selected.contains($0.key) })
}

func blockWriteOrder(_ ids: [String], prerequisites: [String: Set<String>]) -> [String]? {
    var pending = ids
    var written = Set<String>()
    var order: [String] = []
    // Prefer original request order whenever multiple writes are ready.
    while !pending.isEmpty {
        guard let next = pending.firstIndex(where: { prerequisites[$0]?.isSubset(of: written) ?? true }) else {
            return nil
        }
        let id = pending.remove(at: next)
        order.append(id)
        written.insert(id)
    }
    return order
}


let standaloneMutableFields = ["title", "start", "end", "notes", "location", "timezone", "alarm_minutes"]

func validateStandaloneOperation(_ operation: JSON) throws {
    func invalid(_ field: String) -> BridgeError { BridgeError("invalid_request", "Invalid standalone event \(field).") }
    let op = operation["op"] as? String
    guard ["create_event", "update_event", "delete_event"].contains(op), validString(operation["event_id"]) else {
        throw invalid("operation or event_id")
    }
    let common = ["op", "event_id", "id"] + (op == "create_event" ? [] : ["expected_fingerprint"])
    let allowed = common + (op == "delete_event" ? [] : standaloneMutableFields)
    guard Set(operation.keys).isSubset(of: Set(allowed)) else { throw invalid("unknown fields") }
    if let id = operation["id"], !validString(id) { throw invalid("id") }
    if op != "create_event" {
        guard validString(operation["id"]), validString(operation["expected_fingerprint"]) else {
            throw invalid("id or expected_fingerprint")
        }
    }
    if op == "delete_event" { return }
    if op == "create_event" {
        guard validString(operation["title"]), validRange(operation) != nil else { throw invalid("title or time range") }
    } else if Set(operation.keys).intersection(standaloneMutableFields).isEmpty {
        throw invalid("empty update")
    }
    if let title = operation["title"], !validString(title) { throw invalid("title") }
    if operation["start"] != nil || operation["end"] != nil {
        guard validRange(operation) != nil else { throw invalid("paired time range") }
    }
    for key in ["notes", "location"] {
        if let value = operation[key], !(value is String) && !(op == "update_event" && value is NSNull) {
            throw invalid(key)
        }
    }
    if let zone = operation["timezone"] {
        guard let zone = zone as? String, TimeZone(identifier: zone) != nil else { throw invalid("timezone") }
    }
    if let alarm = operation["alarm_minutes"], !(alarm is NSNull) && !integer(alarm, in: 0...10080) {
        throw invalid("alarm_minutes")
    }
}

func standaloneMutationStatus(_ operation: JSON, current: JSON?, identical: Bool) throws -> String {
    switch operation["op"] as? String {
    case "create_event":
        if current != nil {
            guard identical else { throw BridgeError("identity_conflict", "This event identity already exists with different contents.") }
            return "unchanged"
        }
        guard operation["id"] == nil else {
            throw BridgeError("event_not_found", "The bound native event no longer exists; it will not be recreated.")
        }
        return "created"
    case "update_event":
        guard let current else { throw BridgeError("event_not_found", "The event no longer exists.") }
        if identical { return "unchanged" }
        guard let expected = operation["expected_fingerprint"] as? String,
              expected == current["fingerprint"] as? String else {
            throw BridgeError("fingerprint_conflict", "The event changed; refresh its calendar snapshot.")
        }
        return "updated"
    case "delete_event":
        guard let current else { return "unchanged" }
        guard let expected = operation["expected_fingerprint"] as? String,
              expected == current["fingerprint"] as? String else {
            throw BridgeError("fingerprint_conflict", "The event changed; refresh its calendar snapshot.")
        }
        return "deleted"
    default:
        throw BridgeError("invalid_request", "Unknown standalone operation.")
    }
}
