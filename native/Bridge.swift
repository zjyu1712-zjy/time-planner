import EventKit
import Foundation

let taskListName = "时间规划·任务"
let planCalendarName = "时间规划·安排"

@MainActor
final class Bridge {
    let store = EKEventStore()

    func perform(_ request: JSON) async throws -> JSON {
        switch request["action"] as? String {
        case "doctor": return doctor()
        case "authorize":
            var errors: [String: String] = [:]
            if EKEventStore.authorizationStatus(for: .event) != .fullAccess {
                do { _ = try await store.requestFullAccessToEvents() }
                catch { errors["events"] = error.localizedDescription }
            }
            if EKEventStore.authorizationStatus(for: .reminder) != .fullAccess {
                do { _ = try await store.requestFullAccessToReminders() }
                catch { errors["reminders"] = error.localizedDescription }
            }
            var report = doctor()
            if !errors.isEmpty { report["authorization_errors"] = errors }
            return report
        case "setup": return try setup()
        case "snapshot": return try await snapshot(request)
        case "apply": return try await apply(request)
        default: throw BridgeError("invalid_request", "Unknown action.")
        }
    }

    private func permission(_ type: EKEntityType) -> String {
        switch EKEventStore.authorizationStatus(for: type) {
        case .fullAccess: return "full_access"
        case .writeOnly: return "write_only"
        case .denied: return "denied"
        case .restricted: return "restricted"
        case .notDetermined: return "not_determined"
        @unknown default: return "unknown"
        }
    }

    func requireAccess() throws {
        guard permission(.event) == "full_access", permission(.reminder) == "full_access" else {
            throw BridgeError("permission_required", "Full access to Calendar and Reminders is required.",
                              ["permissions": ["events": permission(.event), "reminders": permission(.reminder)]])
        }
    }

    private func isCloud(_ source: EKSource) -> Bool {
        // EventKit does not expose server URLs or account providers.
        !source.isDelegate && source.sourceType == .calDAV && source.title.caseInsensitiveCompare("iCloud") == .orderedSame
    }

    private func matching(_ type: EKEntityType) -> [EKCalendar] {
        let name = type == .event ? planCalendarName : taskListName
        return store.calendars(for: type).filter {
            $0.title == name && !$0.isSubscribed && $0.source.map(isCloud) == true
        }
    }

    private func managed(_ type: EKEntityType) -> EKCalendar? {
        let found = matching(type)
        guard found.count == 1, found[0].allowsContentModifications else { return nil }
        return found[0]
    }

    private func doctor() -> JSON {
        let events = permission(.event)
        let reminders = permission(.reminder)
        var response: JSON = ["permissions": ["events": events, "reminders": reminders]]
        if events == "full_access" || reminders == "full_access" {
            response["sources"] = store.sources.map { source in
                ["id": source.sourceIdentifier, "title": source.title,
                 "type": source.sourceType.rawValue, "icloud": isCloud(source)] as JSON
            }
        }
        if events == "full_access" {
            let plan = managed(.event)
            response["calendars"] = store.calendars(for: .event).map { calendarJSON($0, plan: plan) }
            if let plan { response["plan_calendar_id"] = plan.calendarIdentifier }
        }
        if reminders == "full_access" {
            let list = managed(.reminder)
            response["reminder_lists"] = store.calendars(for: .reminder).map { calendarJSON($0, plan: list) }
            if let list { response["task_list_id"] = list.calendarIdentifier }
        }
        return response
    }

    private func setup() throws -> JSON {
        try requireAccess()
        let cloud = store.sources.filter(isCloud)
        let available = store.sources.map(\.title)
        guard !cloud.isEmpty else {
            throw BridgeError("icloud_unavailable", "No iCloud account is available to EventKit.", ["sources": available])
        }

        var create: [(EKEntityType, String, EKSource)] = []
        for (type, title) in [(EKEntityType.reminder, taskListName), (.event, planCalendarName)] {
            let existing = matching(type)
            if existing.count > 1 {
                throw BridgeError("ownership_conflict", "More than one iCloud calendar or list is named \(title).")
            }
            if let calendar = existing.first {
                guard calendar.allowsContentModifications else {
                    throw BridgeError("icloud_unavailable", "The iCloud calendar or list \(title) is read-only.",
                                      ["sources": available])
                }
                continue
            }
            let writableSources = cloud.filter { source in
                source.calendars(for: type).contains { $0.allowsContentModifications }
            }
            let source = writableSources.count == 1 ? writableSources.first : (cloud.count == 1 ? cloud.first : nil)
            guard let source else {
                throw BridgeError("icloud_unavailable", "Could not identify one writable iCloud account for \(title).",
                                  ["sources": available])
            }
            create.append((type, title, source))
        }

        if !create.isEmpty {
            do {
                for (type, title, source) in create {
                    let calendar = EKCalendar(for: type, eventStore: store)
                    calendar.title = title
                    calendar.source = source
                    try store.saveCalendar(calendar, commit: false)
                }
                try store.commit()
            } catch {
                store.reset()
                throw BridgeError("icloud_unavailable", "Could not create the iCloud calendar and list: \(error.localizedDescription)",
                                  ["sources": available])
            }
            store.reset()
        }
        let (list, plan) = try containers()
        return ["task_list_id": list.calendarIdentifier, "plan_calendar_id": plan.calendarIdentifier, "local_only": true]
    }

    func containers() throws -> (EKCalendar, EKCalendar) {
        guard let list = managed(.reminder), let plan = managed(.event) else {
            throw BridgeError("setup_required", "One writable iCloud list and calendar are required. Run setup.")
        }
        return (list, plan)
    }

    private func calendarJSON(_ calendar: EKCalendar, plan: EKCalendar?) -> JSON {
        ["id": calendar.calendarIdentifier, "title": calendar.title, "source": calendar.source?.title ?? "",
         "writable": calendar.allowsContentModifications, "managed": calendar.calendarIdentifier == plan?.calendarIdentifier]
    }

    func selectedCalendars(_ request: JSON, plan: EKCalendar) throws -> [EKCalendar] {
        let all = store.calendars(for: .event)
        if let ids = request["calendar_ids"] as? [String] {
            let chosen = Set(ids).union([plan.calendarIdentifier])
            let selected = all.filter { chosen.contains($0.calendarIdentifier) }
            guard Set(selected.map(\.calendarIdentifier)) == chosen else {
                throw BridgeError("calendar_not_found", "A selected calendar is no longer available.")
            }
            return selected
        }
        return all.filter {
            $0.calendarIdentifier == plan.calendarIdentifier || (!$0.isSubscribed && $0.type != .birthday && $0.type != .subscription)
        }
    }

    func reminders(in list: EKCalendar) async throws -> [EKReminder] {
        let predicate = store.predicateForReminders(in: [list])
        let reminders: [EKReminder]? = await withCheckedContinuation { continuation in
            store.fetchReminders(matching: predicate) { continuation.resume(returning: $0) }
        }
        guard let reminders else { throw BridgeError("read_failed", "EventKit did not return the reminders.") }
        return reminders
    }

    func events(from start: Date, to end: Date, calendars: [EKCalendar]) -> [EKEvent] {
        var found: [String: EKEvent] = [:]
        var cursor = start
        // EventKit clips queries spanning more than four years.
        while cursor < end {
            let limit = min(end, cursor.addingTimeInterval(3 * 365 * 86400))
            let predicate = store.predicateForEvents(withStart: cursor, end: limit, calendars: calendars)
            for event in store.events(matching: predicate) where event.startDate < end && event.endDate > start {
                found[eventID(event)] = event
            }
            cursor = limit
        }
        return Array(found.values)
    }

    private func snapshot(_ request: JSON) async throws -> JSON {
        try requireAccess()
        let (list, plan) = try containers()
        let calendars = try selectedCalendars(request, plan: plan)
        let (start, end) = validRange(request)!
        let tasks = try await reminders(in: list).map(reminderJSON)
            .sorted { ($0["id"] as! String) < ($1["id"] as! String) }
        let found = events(from: start, to: end, calendars: calendars)
            .sorted { ($0.startDate, eventID($0)) < ($1.startDate, eventID($1)) }
        return [
            "reminders": tasks, "events": found.map { eventJSON($0, plan: plan) },
            "calendars": store.calendars(for: .event).map { calendarJSON($0, plan: plan) },
            "task_list_id": list.calendarIdentifier, "plan_calendar_id": plan.calendarIdentifier,
            "captured_at": instant(Date())
        ]
    }
}

func alarms(_ item: EKCalendarItem) -> [JSON] {
    (item.alarms ?? []).sorted { lhs, rhs in
        (lhs.absoluteDate ?? .distantPast, lhs.relativeOffset) < (rhs.absoluteDate ?? .distantPast, rhs.relativeOffset)
    }.map { alarm in
        ["relative_offset_seconds": alarm.relativeOffset, "absolute_at": alarm.absoluteDate.map(instant) as Any? ?? null]
    }
}

func dueFields(_ reminder: EKReminder) -> (timed: String?, dateOnly: String?) {
    guard let components = reminder.dueDateComponents else { return (nil, nil) }
    if components.hour == nil && components.minute == nil && components.second == nil { return (nil, day(components)) }
    return ((components.date ?? gregorian.date(from: components)).map(instant), nil)
}

func reminderJSON(_ reminder: EKReminder) -> JSON {
    let notes = splitNotes(reminder.notes ?? "", kind: .task)
    let due = dueFields(reminder)
    var fields: JSON = [
        "id": reminder.calendarItemIdentifier, "task_id": notes.metadata?["task_id"] ?? reminder.calendarItemIdentifier,
        "title": reminder.title ?? "", "notes": notes.text, "completed": reminder.isCompleted, "priority": reminder.priority,
        "due": due.timed as Any? ?? null, "due_date": due.dateOnly as Any? ?? null,
        "estimate_minutes": notes.metadata?["estimate_minutes"] ?? null,
        "remaining_minutes": notes.metadata?["remaining_minutes"] ?? null,
        "splittable": notes.metadata?["splittable"] ?? true, "alarms": alarms(reminder)
    ]
    fields["fingerprint"] = fingerprint(fields)
    return fields
}

func eventID(_ event: EKEvent) -> String {
    let native = event.eventIdentifier ?? event.calendarItemIdentifier
    if (event.hasRecurrenceRules || event.isDetached), let occurrence = event.occurrenceDate ?? event.startDate {
        return native + "@" + instant(occurrence)
    }
    return native
}

func ownedBlock(_ event: EKEvent, plan: EKCalendar) -> JSON? {
    guard event.calendar.calendarIdentifier == plan.calendarIdentifier else { return nil }
    return splitNotes(event.notes ?? "", kind: .block).metadata
}

func eventJSON(_ event: EKEvent, plan: EKCalendar) -> JSON {
    let metadata = ownedBlock(event, plan: plan)
    let locked = metadata.map {
        event.hasRecurrenceRules || event.isDetached || event.isAllDay ||
        movedOrLocked($0, start: event.startDate, end: event.endDate)
    } ?? false
    var fields: JSON = [
        "id": eventID(event), "block_id": metadata?["block_id"] ?? null, "task_id": metadata?["task_id"] ?? null,
        "title": event.title ?? "", "start": instant(event.startDate), "end": instant(event.endDate),
        "all_day": event.isAllDay, "busy": event.availability != .free && event.status != .canceled,
        "managed": metadata != nil, "locked": locked, "alarms": alarms(event)
    ]
    var positions = fields
    if metadata != nil { positions["notes"] = splitNotes(event.notes ?? "", kind: .block).text }
    fields["fingerprint"] = fingerprint(positions)
    return fields
}
