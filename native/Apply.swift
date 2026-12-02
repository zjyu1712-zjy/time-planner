import EventKit
import Foundation

private let defaultTask: JSON = [
    "notes": "", "due": null, "due_date": null, "completed": false,
    "priority": 0, "estimate_minutes": null, "remaining_minutes": null, "splittable": true
]

private struct TaskPatch {
    let fields: JSON
    let notes: String
    let changesDeadline: Bool
    let expectedDue: DateComponents?
    let alarms: [EKAlarm]

    init(_ op: JSON, reminder: EKReminder?) throws {
        let original = reminder.map(reminderJSON) ?? defaultTask
        fields = mergedTaskFields(original, op: op)
        guard validString(fields["title"]) else {
            throw BridgeError("invalid_request", "A new task requires a title.")
        }
        let text = fields["notes"] as! String
        if splitNotes(text, kind: .task).metadata != nil && op["notes"] != nil {
            throw BridgeError("invalid_request", "Notes must not include a time-planner task metadata envelope.")
        }
        let old = splitNotes(reminder?.notes ?? "", kind: .task).metadata ?? [:]
        var metadata = old
        for key in ["estimate_minutes", "remaining_minutes", "splittable"] {
            metadata[key] = fields[key]
        }
        metadata["task_id"] = op["task_id"]

        let oldAlarms = reminder?.alarms ?? []
        changesDeadline = op["due"] != nil || op["due_date"] != nil
        if changesDeadline {
            let previous = (old["deadline_alarm"] as? String).flatMap(parseInstant)
            let next = (fields["due"] as? String).flatMap(parseInstant)
            var desiredAlarms = oldAlarms.filter { alarm in
                guard let absolute = alarm.absoluteDate else { return true }
                return absolute != previous && absolute != next
            }
            if let next {
                let nativeAlarm = oldAlarms.first { $0.absoluteDate == next } ?? EKAlarm(absoluteDate: next)
                desiredAlarms.append(nativeAlarm)
                metadata["deadline_alarm"] = instant(next)
                if let timed = op["due"] as? String {
                    var calendar = gregorian
                    calendar.timeZone = offsetZone(timed)
                    var components = calendar.dateComponents([.year, .month, .day, .hour, .minute, .second, .nanosecond], from: next)
                    components.calendar = calendar
                    components.timeZone = calendar.timeZone
                    expectedDue = components
                } else {
                    expectedDue = reminder?.dueDateComponents
                }
            } else {
                metadata.removeValue(forKey: "deadline_alarm")
                expectedDue = (fields["due_date"] as? String).flatMap(parseDay)
            }
            alarms = desiredAlarms
        } else {
            expectedDue = reminder?.dueDateComponents
            alarms = oldAlarms
        }
        notes = withMetadata(text, metadata)
    }

    func matches(_ reminder: EKReminder) -> Bool {
        guard sameFields(fields, reminderJSON(reminder), keys: taskFieldKeys),
              let saved = splitNotes(reminder.notes ?? "", kind: .task).metadata,
              let desired = splitNotes(notes, kind: .task).metadata,
              fingerprint(saved) == fingerprint(desired) else { return false }
        return !changesDeadline || alarmSignature(alarms) == alarmSignature(reminder.alarms ?? [])
    }

    func write(to reminder: EKReminder) {
        reminder.title = fields["title"] as? String
        reminder.priority = fields["priority"] as! Int
        let completed = fields["completed"] as! Bool
        if reminder.isCompleted != completed { reminder.isCompleted = completed }
        reminder.notes = notes
        if changesDeadline {
            reminder.dueDateComponents = expectedDue
            reminder.alarms = alarms
        }
    }
}

private func alarmSignature(_ alarms: [EKAlarm]) -> [String] {
    alarms.map { alarm in
        alarm.absoluteDate.map(instant) ?? "relative:\(alarm.relativeOffset == 0 ? 0 : alarm.relativeOffset)"
    }.sorted()
}

private struct Mutation {
    let operation: JSON
    let current: JSON?
    let status: String
    var op: String { operation["op"] as! String }
    var id: String? { current?["id"] as? String }
    var taskID: String? { (operation["task_id"] ?? current?["task_id"]) as? String }
    var blockID: String? { operation["block_id"] as? String }

    func receipt(id: String?) -> JSON {
        var result: JSON = ["op": op, "id": id as Any? ?? operation["id"] ?? null, "status": status]
        if let taskID { result["task_id"] = taskID }
        if let blockID { result["block_id"] = blockID }
        return result
    }
}

private func fingerprintError(_ id: String) -> BridgeError {
    BridgeError("fingerprint_conflict", "Item \(id) changed or its expected fingerprint is missing. Refresh the snapshot.")
}

private func mutation(_ op: JSON, current: JSON?, identical: Bool) throws -> Mutation {
    let key = (op["block_id"] ?? op["task_id"]) as! String
    guard let status = mutationStatus(exists: current != nil, identical: identical,
                                      expected: op["expected_fingerprint"] as? String,
                                      current: current?["fingerprint"] as? String,
                                      nativeID: op["id"] as? String) else { throw fingerprintError(key) }
    return Mutation(operation: op, current: current, status: status)
}

private func alarmMinutes(_ op: JSON) -> Int { op["alarm_minutes"] as? Int ?? 5 }

private func blockMatches(_ event: EKEvent, op: JSON, plan: EKCalendar) -> Bool {
    let (start, end) = validRange(op)!
    let actual = eventJSON(event, plan: plan)
    return actual["task_id"] as? String == op["task_id"] as? String &&
        event.title == op["title"] as? String &&
        instant(event.startDate) == instant(start) && instant(event.endDate) == instant(end) &&
        (op["locked"] == nil || actual["locked"] as? Bool == op["locked"] as? Bool) &&
        actual["busy"] as? Bool == true && !event.isAllDay &&
        event.alarms?.count == 1 && event.alarms?.first?.absoluteDate == nil &&
        event.alarms?.first?.relativeOffset == -60 * Double(alarmMinutes(op))
}

extension Bridge {
    func apply(_ request: JSON) async throws -> JSON {
        var results: [JSON] = []
        do {
            try requireAccess()
            let (list, plan) = try containers()
            try checkContainers(request, list: list, plan: plan)
            let listID = list.calendarIdentifier
            let planID = plan.calendarIdentifier
            let operations = request["operations"] as! [JSON]
            let calendars = try selectedCalendars(request, plan: plan)
            let tasks = try await taskIndex(list)
            var guardValues = request["task_fingerprints"] as? [String: String] ?? [:]
            let mutations = try preflight(operations, tasks: tasks, list: list, plan: plan, calendars: calendars)
            let completions = Set(mutations.filter { $0.op == "complete_task" && $0.status == "unchanged" }.compactMap(\.taskID))
            for (taskID, expected) in guardValues {
                guard let task = tasks[taskID] else { throw fingerprintError(taskID) }
                var fields = reminderJSON(task)
                if fields["fingerprint"] as? String == expected { continue }
                // A replay of a successful completion may carry the fingerprint from before completion.
                let actual = fields.removeValue(forKey: "fingerprint") as! String
                fields["completed"] = false
                guard completions.contains(taskID), fingerprint(fields) == expected else { throw fingerprintError(taskID) }
                guardValues[taskID] = actual
            }

            for item in mutations {
                if item.status == "unchanged" {
                    results.append(item.receipt(id: item.id))
                    continue
                }
                store.reset()
                let (currentList, currentPlan) = try containers()
                guard currentList.calendarIdentifier == listID, currentPlan.calendarIdentifier == planID else {
                    throw BridgeError("container_conflict", "The iCloud calendar or task list changed during apply.")
                }
                let op = item.operation
                let id: String
                if item.blockID == nil {
                    id = try writeTask(item, list: currentList)
                } else {
                    if let taskID = item.taskID, item.op == "upsert_block" || guardValues[taskID] != nil {
                        let task = try await taskIndex(currentList)[taskID]
                        if item.op == "upsert_block", task == nil || task?.isCompleted == true {
                            throw BridgeError("task_not_available", "Task \(taskID) is missing or completed.")
                        }
                        if let expected = guardValues[taskID], task.map(reminderJSON)?["fingerprint"] as? String != expected {
                            throw fingerprintError(taskID)
                        }
                    }
                    if item.op == "upsert_block" {
                        let (start, end) = validRange(op)!
                        let selected = try selectedCalendars(request, plan: currentPlan)
                        if events(from: start, to: end, calendars: selected).contains(where: { event in
                            eventID(event) != item.id && event.availability != .free && event.status != .canceled
                        }) {
                            throw BridgeError("schedule_conflict", "A busy event overlapped the block before it could be saved.")
                        }
                    }
                    id = try writeBlock(item, plan: currentPlan)
                }

                // Save succeeded. Keep a receipt even if native readback fails.
                var receipt = item.receipt(id: id)
                do {
                    store.reset()
                    if item.blockID == nil {
                        guard let reminder = store.calendarItem(withIdentifier: id) as? EKReminder,
                              reminder.calendar.calendarIdentifier == listID,
                              reminderJSON(reminder)["task_id"] as? String == item.taskID else {
                            throw BridgeError("readback_failed", "Saved task could not be read back.")
                        }
                        if item.op == "complete_task" {
                            guard reminder.isCompleted else {
                                throw BridgeError("readback_failed", "Saved completion could not be verified.")
                            }
                        } else {
                            guard sameFields(mergedTaskFields(item.current ?? defaultTask, op: op), reminderJSON(reminder),
                                             keys: taskFieldKeys) else {
                                throw BridgeError("readback_failed", "Saved task fields differ from the requested change.")
                            }
                            if let due = (op["due"] as? String).flatMap(parseInstant) {
                                guard (reminder.alarms ?? []).filter({ $0.absoluteDate.map(instant) == instant(due) }).count == 1 else {
                                    throw BridgeError("readback_failed", "Saved timed deadline alarm could not be verified.")
                                }
                            }
                        }
                        receipt["alarms"] = alarms(reminder)
                        if let taskID = item.taskID, guardValues[taskID] != nil {
                            guardValues[taskID] = reminderJSON(reminder)["fingerprint"] as? String
                        }
                    } else if item.op == "delete_block" {
                        guard lookupEvent(id) == nil else {
                            throw BridgeError("readback_failed", "Deleted block was still visible during readback.")
                        }
                    } else {
                        let (_, savedPlan) = try containers()
                        guard savedPlan.calendarIdentifier == planID, let event = lookupEvent(id),
                              ownedBlock(event, plan: savedPlan)?["block_id"] as? String == item.blockID,
                              blockMatches(event, op: op, plan: savedPlan) else {
                            throw BridgeError("readback_failed", "Saved block or relative alarm could not be verified.")
                        }
                        receipt["alarms"] = alarms(event)
                    }
                    receipt["verified"] = true
                    results.append(receipt)
                } catch {
                    receipt["verified"] = false
                    results.append(receipt)
                    throw error
                }
            }
            return ["results": results, "local_only": true]
        } catch {
            var failure = error as? BridgeError ?? BridgeError("write_failed", error.localizedDescription)
            failure.details["results"] = results
            failure.details["local_only"] = true
            throw failure
        }
    }

    private func checkContainers(_ request: JSON, list: EKCalendar, plan: EKCalendar) throws {
        for (field, actual) in [("expected_task_list_id", list.calendarIdentifier),
                                ("expected_plan_calendar_id", plan.calendarIdentifier)] {
            if let expected = request[field] as? String, expected != actual {
                throw BridgeError("container_conflict", "The iCloud calendar or task list changed. Refresh the snapshot.")
            }
        }
    }

    private func taskIndex(_ list: EKCalendar) async throws -> [String: EKReminder] {
        var byID: [String: EKReminder] = [:]
        for reminder in try await reminders(in: list) {
            let identity = reminderJSON(reminder)["task_id"] as! String
            guard byID.updateValue(reminder, forKey: identity) == nil else {
                throw BridgeError("ownership_conflict", "The task list contains duplicate task identity \(identity).")
            }
        }
        return byID
    }

    private func lookupEvent(_ nativeID: String) -> EKEvent? {
        store.event(withIdentifier: nativeID) ?? store.calendarItem(withIdentifier: nativeID) as? EKEvent
    }

    private func preflight(_ operations: [JSON], tasks: [String: EKReminder], list: EKCalendar,
                           plan: EKCalendar, calendars: [EKCalendar]) throws -> [Mutation] {
        var taskStates = tasks.mapValues(\.isCompleted)
        var taskMutations: [Mutation] = []
        var blockMutations: [Mutation] = []
        let now = Date()
        let blockOps = operations.filter { $0["block_id"] != nil }
        var indexed: [String: [String: EKEvent]] = [:]

        func index(_ event: EKEvent) {
            guard let key = ownedBlock(event, plan: plan)?["block_id"] as? String else { return }
            indexed[key, default: [:]][eventID(event)] = event
        }

        if !blockOps.isEmpty {
            // Stable-ID fallback scans the dedicated calendar within one year
            // behind and five years ahead, plus every proposed time range. Supply native
            // IDs for mutations outside this window.
            let year: TimeInterval = 365 * 86400
            events(from: now.addingTimeInterval(-year), to: now.addingTimeInterval(5 * year), calendars: [plan]).forEach(index)
            for op in blockOps {
                if let (start, end) = validRange(op), start < now.addingTimeInterval(-year) || end > now.addingTimeInterval(5 * year) {
                    events(from: start, to: end, calendars: [plan]).forEach(index)
                }
                if let id = op["id"] as? String,
                   let direct = lookupEvent(id) ?? indexed.values.lazy.compactMap({ $0[id] }).first {
                    guard ownedBlock(direct, plan: plan)?["block_id"] as? String == op["block_id"] as? String else {
                        throw BridgeError("ownership_conflict", "Native event \(id) is outside the requested owned block.")
                    }
                    index(direct)
                }
            }
        }

        for op in operations {
            if let blockID = op["block_id"] as? String {
                let matches = indexed[blockID]?.values
                guard (matches?.count ?? 0) <= 1 else {
                    throw BridgeError("ownership_conflict", "The owned calendar contains duplicate block identity \(blockID).")
                }
                let current = matches?.first
                let fields = current.map { eventJSON($0, plan: plan) }
                if op["op"] as? String == "delete_block" {
                    guard let current else {
                        blockMutations.append(Mutation(operation: op, current: nil, status: "unchanged"))
                        continue
                    }
                    _ = try mutation(op, current: fields, identical: false)
                    try requireEditable(current, plan: plan)
                    blockMutations.append(Mutation(operation: op, current: fields, status: "deleted"))
                } else {
                    let identical = current.map { blockMatches($0, op: op, plan: plan) } ?? false
                    let next = try mutation(op, current: fields, identical: identical)
                    if next.status != "unchanged" {
                        if let current { try requireEditable(current, plan: plan) }
                        guard canWriteBlock(start: validRange(op)!.0, alarmMinutes: alarmMinutes(op), now: now) else {
                            throw BridgeError("alarm_in_past", "Block \(blockID) would notify at or before the current time.")
                        }
                    }
                    blockMutations.append(next)
                }
                continue
            }

            let taskID = op["task_id"] as! String
            let reminder = tasks[taskID]
            if let id = op["id"] as? String, let native = store.calendarItem(withIdentifier: id) {
                guard let native = native as? EKReminder,
                      native.calendar.calendarIdentifier == list.calendarIdentifier,
                      reminderJSON(native)["task_id"] as? String == taskID else {
                    throw BridgeError("ownership_conflict", "Native reminder \(id) is outside the requested owned task.")
                }
            }
            if reminder == nil && op["id"] != nil { throw fingerprintError(taskID) }
            let current = reminder.map(reminderJSON)
            if op["op"] as? String == "complete_task" {
                guard let reminder else { throw BridgeError("task_not_found", "Task \(taskID) does not exist.") }
                taskMutations.append(try mutation(op, current: current, identical: reminder.isCompleted))
                taskStates[taskID] = true
            } else {
                let patch = try TaskPatch(op, reminder: reminder)
                taskMutations.append(try mutation(op, current: current, identical: reminder.map(patch.matches) ?? false))
                taskStates[taskID] = patch.fields["completed"] as? Bool
            }
        }

        var vacating: [String: String] = [:]
        for item in blockMutations where item.status != "unchanged" {
            if let id = item.id { vacating[id] = item.blockID }
        }
        var prerequisites: [String: Set<String>] = [:]
        let proposed = blockMutations.filter { $0.op == "upsert_block" }
        for (i, item) in proposed.enumerated() {
            let (start, end) = validRange(item.operation)!
            guard item.status == "unchanged" || (item.taskID.flatMap { taskStates[$0] } == false) else {
                throw BridgeError("task_not_available", "A proposed block links to a missing or completed task.")
            }
            if proposed[..<i].contains(where: {
                let (a, b) = validRange($0.operation)!
                return overlap(start, end, a, b)
            }) {
                throw BridgeError("schedule_conflict", "Proposed blocks overlap.")
            }
            if item.status == "unchanged" { continue }
            let blockID = item.blockID!
            for event in events(from: start, to: end, calendars: calendars)
                where event.availability != .free && event.status != .canceled {
                let id = eventID(event)
                if id == item.id { continue }
                guard let vacatesFirst = vacating[id] else {
                    throw BridgeError("schedule_conflict", "Block \(blockID) overlaps a busy event.")
                }
                prerequisites[blockID, default: []].insert(vacatesFirst)
            }
        }
        let byID = Dictionary(uniqueKeysWithValues: blockMutations.map { ($0.blockID!, $0) })
        guard let order = blockWriteOrder(blockMutations.map { $0.blockID! }, prerequisites: prerequisites) else {
            throw BridgeError("schedule_conflict", "Cyclic block moves require an intermediate free time slot.")
        }
        return taskMutations + order.map { byID[$0]! }
    }

    private func requireEditable(_ event: EKEvent, plan: EKCalendar) throws {
        let fields = eventJSON(event, plan: plan)
        guard fields["locked"] as? Bool == false, !event.hasRecurrenceRules, !event.isDetached, !event.isAllDay else {
            throw BridgeError("locked_block", "The owned block was locked or manually changed.")
        }
        guard event.startDate > Date() else {
            throw BridgeError("block_started", "A block that has already begun cannot be changed or removed.")
        }
    }

    private func writeTask(_ item: Mutation, list: EKCalendar) throws -> String {
        let reminder: EKReminder
        let old: EKReminder?
        if let id = item.id {
            guard let current = store.calendarItem(withIdentifier: id) as? EKReminder,
                  current.calendar.calendarIdentifier == list.calendarIdentifier,
                  reminderJSON(current)["fingerprint"] as? String == item.current?["fingerprint"] as? String else {
                throw fingerprintError(item.taskID!)
            }
            reminder = current
            old = current
        } else {
            reminder = EKReminder(eventStore: store)
            reminder.calendar = list
            old = nil
        }
        if item.op == "complete_task" {
            let previous = splitNotes(reminder.notes ?? "", kind: .task)
            if previous.metadata == nil {
                reminder.notes = withMetadata(previous.text, ["task_id": item.taskID!, "splittable": true])
            }
            reminder.isCompleted = true
        } else {
            let patch = try TaskPatch(item.operation, reminder: old)
            patch.write(to: reminder)
        }
        try store.save(reminder, commit: true)
        return reminder.calendarItemIdentifier
    }

    private func writeBlock(_ item: Mutation, plan: EKCalendar) throws -> String {
        let event: EKEvent
        if let id = item.id {
            guard let current = lookupEvent(id),
                  ownedBlock(current, plan: plan)?["block_id"] as? String == item.blockID,
                  eventJSON(current, plan: plan)["fingerprint"] as? String == item.current?["fingerprint"] as? String else {
                throw fingerprintError(item.blockID!)
            }
            try requireEditable(current, plan: plan)
            if item.op == "delete_block" {
                try store.remove(current, span: .thisEvent, commit: true)
                return id
            }
            event = current
        } else {
            event = EKEvent(eventStore: store)
            event.calendar = plan
        }
        let op = item.operation
        let (start, end) = validRange(op)!
        guard canWriteBlock(start: start, alarmMinutes: alarmMinutes(op), now: Date()) else {
            throw BridgeError("alarm_in_past", "The block alarm elapsed before it could be saved.")
        }
        let old = splitNotes(event.notes ?? "", kind: .block)
        var metadata = old.metadata ?? [:]
        metadata["block_id"] = item.blockID
        metadata["task_id"] = item.taskID
        metadata["locked"] = op["locked"] ?? metadata["locked"] ?? false
        metadata["saved_start"] = instant(start)
        metadata["saved_end"] = instant(end)
        event.title = op["title"] as? String
        event.startDate = start
        event.endDate = end
        event.timeZone = offsetZone(op["start"] as! String)
        event.isAllDay = false
        if plan.supportedEventAvailabilities.contains(.busy) { event.availability = .busy }
        event.notes = withMetadata(old.text, metadata)
        event.alarms = [EKAlarm(relativeOffset: -60 * Double(alarmMinutes(op)))]
        try store.save(event, span: .thisEvent, commit: true)
        return event.eventIdentifier ?? event.calendarItemIdentifier
    }
}
