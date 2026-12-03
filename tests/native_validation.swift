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
        let standalone: JSON = ["op": "create_event", "event_id": "standalone", "title": "Meeting",
                                "start": "2030-02-28T23:30:00+08:00", "end": "2030-03-01T00:30:00+08:00"]
        let calendarRequest: JSON = ["action": "calendar-apply", "expected_plan_calendar_id": "calendar",
                                     "operation": standalone]
        check(!rejected(calendarRequest), "accept standalone event without task identity or alarm")
        check(!rejected(["action": "authorize-calendar"]), "accept calendar-only authorization")
        check(!rejected(["action": "setup-calendar"]), "accept calendar-only setup")
        check(!rejected(["action": "calendar-snapshot", "start": standalone["start"]!, "end": standalone["end"]!]),
              "accept calendar-only snapshot")
        var taskLeak = standalone
        taskLeak["task_id"] = "unwanted-reminder"
        check(rejected(["action": "calendar-apply", "expected_plan_calendar_id": "calendar", "operation": taskLeak]),
              "standalone writes reject task identities")
        check(rejected(["action": "calendar-apply", "operation": standalone]), "require expected calendar identity")
        var badAlarm = standalone
        badAlarm["alarm_minutes"] = true
        check(rejected(["action": "calendar-apply", "expected_plan_calendar_id": "calendar", "operation": badAlarm]),
              "standalone alarm rejects boolean")
        var clearAlarm = standalone
        clearAlarm["alarm_minutes"] = NSNull()
        check(!rejected(["action": "calendar-apply", "expected_plan_calendar_id": "calendar", "operation": clearAlarm]),
              "standalone explicit no-alarm is valid")
        let update: JSON = ["op": "update_event", "event_id": "standalone", "id": "native",
                            "expected_fingerprint": "fingerprint", "notes": NSNull()]
        check(!rejected(["action": "calendar-apply", "expected_plan_calendar_id": "calendar", "operation": update]),
              "allow explicit partial update and clearing notes")
        var noGuard = update
        noGuard.removeValue(forKey: "expected_fingerprint")
        check(rejected(["action": "calendar-apply", "expected_plan_calendar_id": "calendar", "operation": noGuard]),
              "update requires fingerprint")
        var loneStart = update
        loneStart["start"] = standalone["start"]
        check(rejected(["action": "calendar-apply", "expected_plan_calendar_id": "calendar", "operation": loneStart]),
              "updated time bounds must be paired")
        let deletion: JSON = ["op": "delete_event", "event_id": "standalone", "id": "native",
                              "expected_fingerprint": "fingerprint"]
        check(!rejected(["action": "calendar-apply", "expected_plan_calendar_id": "calendar", "operation": deletion]),
              "allow guarded standalone deletion")
        let standaloneMeta: JSON = ["kind": "standalone_event", "event_id": "standalone",
                                    "saved_start": instant(a), "saved_end": instant(b)]
        let standaloneNotes = withMetadata(withMetadata("Literal block example", [
            "block_id": "not-a-block", "task_id": "not-a-task", "locked": false,
            "saved_start": instant(a), "saved_end": instant(b)]), standaloneMeta)
        check(splitNotes(standaloneNotes, kind: .event).metadata?["event_id"] as? String == "standalone",
              "standalone metadata has an independent identity")
        check(splitNotes(standaloneNotes, kind: .block).metadata == nil,
              "standalone envelope prevents literal earlier block metadata from claiming ownership")
        check(splitNotes(standaloneNotes, kind: .task).metadata == nil,
              "standalone event cannot become a reminder")
        let createdStatus = try standaloneMutationStatus(standalone, current: nil, identical: false)
        check(createdStatus == "created",
              "create a fresh standalone identity")
        let existing: JSON = ["fingerprint": "actual"]
        let replayStatus = try standaloneMutationStatus(standalone, current: existing, identical: true)
        check(replayStatus == "unchanged",
              "identical creation replay does not create or update")
        var conflictRejected = false
        do { _ = try standaloneMutationStatus(standalone, current: existing, identical: false) }
        catch { conflictRejected = true }
        check(conflictRejected, "changed creation replay is not an implicit update")
        var bound = standalone
        bound["id"] = "deleted-native-id"
        var vanishedRejected = false
        do { _ = try standaloneMutationStatus(bound, current: nil, identical: false) }
        catch { vanishedRejected = true }
        check(vanishedRejected, "a vanished bound event cannot be recreated")
        let missingDeleteStatus = try standaloneMutationStatus(deletion, current: nil, identical: false)
        check(missingDeleteStatus == "unchanged",
              "deleting an already missing standalone event is a no-op")
        print("Native validation passed")
    }
}
