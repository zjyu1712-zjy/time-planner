import Foundation

@main
struct NativeValidation {
    static func main() throws {
        func check(_ condition: @autoclosure () -> Bool, _ name: String) {
            guard condition() else {
                FileHandle.standardError.write(Data("FAIL: \(name)\n".utf8))
                exit(1)
            }
        }

        func rejected(_ request: JSON) -> Bool {
            do {
                try validateRequest(request)
                return false
            } catch {
                return true
            }
        }

        let operation: JSON = [
            "op": "upsert_block", "block_id": "block", "task_id": "task", "title": "Session",
            "start": "2030-02-28T23:30:00+08:00", "end": "2030-03-01T00:30:00+08:00"
        ]
        check(rejected(["action": "apply", "operations": [[
            "op": "upsert_task", "task_id": "task", "title": "Task", "priority": true
        ]]]), "reject booleans as priority")
        check(rejected(["action": "apply", "operations": [[
            "op": "upsert_task", "task_id": "task", "title": "Task",
            "due": "2030-03-01T00:00:00Z", "due_date": "2030-03-01"
        ]]]), "reject simultaneous timed and date-only due values")
        check(!rejected(["action": "apply", "operations": [[
            "op": "upsert_task", "task_id": "task",
            "due": NSNull(), "due_date": "2030-03-01"
        ]]]), "accept null timed due and date-only due")
        check(!rejected(["action": "apply", "operations": [operation], "calendar_ids": ["personal"]]),
              "accept valid time bounds and calendar selection")
        var reversed = operation
        reversed["end"] = operation["start"]
        check(rejected(["action": "apply", "operations": [reversed]]), "reject zero-length block")
        check(rejected(["action": "apply", "operations": [operation, operation]]), "reject duplicate block mutations")
        check(rejected(["action": "doctor", "operations": [operation]]), "reject unknown fields")
        check(parseInstant("2030-02-29T12:00:00Z") == nil, "reject invalid date in timestamp")
        check(parseInstant("2030-02-28T23:30:00+08:00") == parseInstant("2030-02-28T15:30:00Z"),
              "respect RFC3339 offsets")
        check(parseInstant("2030-02-28T23:30:00") == nil, "require timestamp offset")
        check(parseInstant("2030-02-28T23:30:00+18:99") == nil, "reject invalid UTC offset")
        check(parseDay("2030-02-30") == nil, "reject invalid date-only value")

        let original = "用户备注\n"
        let userNotes = original + "\n[time-planner]\n{broken}\n[/time-planner]"
        let metadata: JSON = ["task_id": "task", "estimate_minutes": 45, "splittable": true]
        let composed = withMetadata(userNotes, metadata) + "\n手机追加的文字"
        let split = splitNotes(composed, kind: .task)
        check(split.text == userNotes + "\n手机追加的文字", "preserve all text outside valid owned envelope")
        check(split.metadata?["task_id"] as? String == "task", "read task identity")
        check(splitNotes(composed, kind: .block).metadata == nil, "task envelope is not block ownership")
        let first = fingerprint(["title": "任务", "priority": 4])
        check(first.count == 64 && first == fingerprint(["priority": 4, "title": "任务"]),
              "canonical fingerprint independent of key order")
        check(first != fingerprint(["priority": 5, "title": "任务"]), "fingerprint detects a relevant edit")
        check(mutationStatus(exists: true, identical: true, expected: "stale", current: "actual") == "unchanged",
              "allow a replay with stale fingerprint")
        check(mutationStatus(exists: true, identical: false, expected: nil, current: "actual") == nil,
              "reject a changed item without a fingerprint")
        check(mutationStatus(exists: true, identical: false, expected: "actual", current: "actual") == "updated",
              "allow changed item with matching fingerprint")
        let timed = "2030-02-28T15:30:00.000Z"
        let task: JSON = ["due": timed, "due_date": NSNull(), "title": "Task", "priority": 7]
        let dateOnly = mergedTaskFields(task, op: ["due_date": "2030-03-01"])
        check(dateOnly["due"] is NSNull && dateOnly["due_date"] as? String == "2030-03-01",
              "switch timed due to floating calendar day")
        check(dateOnly["priority"] as? Int == 7, "preserve omitted task fields")
        check(mergedTaskFields(dateOnly, op: ["due": NSNull()])["due_date"] as? String == "2030-03-01",
              "clear only the named nullable field")
        check(mergedTaskFields(dateOnly, op: ["due": "2030-02-28T23:30:00+08:00"])["due"] as? String == timed,
              "normalize a new deadline by its explicit offset")
        let a = parseInstant("2030-02-28T15:00:00Z")!
        let b = parseInstant("2030-02-28T16:00:00Z")!
        let c = parseInstant("2030-02-28T17:00:00Z")!
        check(!overlap(a, b, b, c) && overlap(a, c, b, c), "half-open block overlaps")
        let block: JSON = ["saved_start": instant(a), "saved_end": instant(b), "locked": false]
        check(!movedOrLocked(block, start: a, end: b) && movedOrLocked(block, start: b, end: c),
              "detect a phone-moved owned block")
        check(!canWriteBlock(start: b, alarmMinutes: 5, now: b.addingTimeInterval(-300)),
              "reject a notification at the current instant")
        check(canWriteBlock(start: b, alarmMinutes: 5, now: b.addingTimeInterval(-301)),
              "accept a future notification")
        check(blockWriteOrder(["fill", "vacate", "independent"], prerequisites: ["fill": ["vacate"]]) ==
              ["vacate", "fill", "independent"], "vacate a conflicting old block before filling its slot")
        check(blockWriteOrder(["A", "B"], prerequisites: ["A": ["B"], "B": ["A"]]) == nil,
              "reject cyclic block swaps before any mutation")
        check(mutationStatus(exists: false, identical: false, expected: nil, current: nil, nativeID: "deleted") == nil,
              "reject creation when an explicit native ID has gone missing")
        print("Native validation passed")
    }
}
