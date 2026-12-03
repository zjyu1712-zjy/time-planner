import EventKit
import Foundation

func ownedStandaloneEvent(_ event: EKEvent, plan: EKCalendar) -> JSON? {
    guard event.calendar.calendarIdentifier == plan.calendarIdentifier else { return nil }
    return splitNotes(event.notes ?? "", kind: .event).metadata
}

func unsupportedStandalone(_ event: EKEvent) -> Bool {
    event.hasRecurrenceRules || event.isDetached || event.isAllDay ||
        !(event.attendees ?? []).isEmpty || (event.organizer != nil && event.organizer?.isCurrentUser != true)
}

func requireEditableStandalone(_ event: EKEvent, now: Date) throws {
    guard !unsupportedStandalone(event), event.status != .canceled else {
        throw BridgeError("unsupported_event", "Only non-recurring timed events without invitations can be changed.")
    }
    guard event.startDate > now else {
        throw BridgeError("event_started", "An event that has already started cannot be changed or removed.")
    }
}

func standaloneAlarms(_ values: [EKAlarm]) -> [JSON] {
    values.map { alarm in
        var location: Any = null
        if let place = alarm.structuredLocation {
            location = ["title": place.title ?? "", "radius": place.radius,
                        "latitude": place.geoLocation?.coordinate.latitude as Any? ?? null,
                        "longitude": place.geoLocation?.coordinate.longitude as Any? ?? null] as JSON
        }
        // Procedure URLs cannot be read on macOS 10.9+; their public delivery type
        // is still included. Never call the deprecated, unavailable URL accessor.
        return ["relative_offset_seconds": alarm.relativeOffset == 0 ? 0 : alarm.relativeOffset,
                "absolute_at": alarm.absoluteDate.map(instant) as Any? ?? null,
                "type": alarm.type.rawValue, "email_address": alarm.emailAddress as Any? ?? null,
                "sound_name": alarm.soundName as Any? ?? null,
                "proximity": alarm.proximity.rawValue, "structured_location": location] as JSON
    }.sorted { fingerprint($0) < fingerprint($1) }
}

func standaloneEventFields(_ event: EKEvent) -> JSON {
    let notes = splitNotes(event.notes ?? "", kind: .event)
    let participants = (event.attendees ?? []).map { participant in
        ["url": participant.url.absoluteString, "status": participant.participantStatus.rawValue,
         "role": participant.participantRole.rawValue, "type": participant.participantType.rawValue] as JSON
    }.sorted { ($0["url"] as! String) < ($1["url"] as! String) }
    return [
        "title": event.title ?? "", "start": instant(event.startDate), "end": instant(event.endDate),
        "notes": notes.text, "location": event.location ?? "", "timezone": event.timeZone?.identifier ?? null,
        "alarms": standaloneAlarms(event.alarms ?? []), "all_day": event.isAllDay, "recurring": event.hasRecurrenceRules,
        "detached": event.isDetached, "participants": participants,
        "organizer": event.organizer?.url.absoluteString ?? null,
        "status": event.status.rawValue, "availability": event.availability.rawValue,
        "url": event.url?.absoluteString ?? null
    ]
}

struct StandaloneEventPatch {
    let eventID: String
    let title: String
    let start: Date
    let end: Date
    let notes: String
    let location: String?
    let timezone: TimeZone?
    let eventAlarms: [EKAlarm]
    let changeAlarms: Bool
    let requiresFutureAlarms: Bool
    let creates: Bool

    init(_ operation: JSON, current: EKEvent?) throws {
        eventID = operation["event_id"] as! String
        creates = operation["op"] as? String == "create_event"
        title = operation["title"] as? String ?? current?.title ?? ""
        guard validString(title),
              let begin = (operation["start"] as? String).flatMap(parseInstant) ?? current?.startDate,
              let finish = (operation["end"] as? String).flatMap(parseInstant) ?? current?.endDate,
              begin < finish else {
            throw BridgeError("invalid_request", "The event requires a title and valid time bounds.")
        }
        start = begin
        end = finish
        if let value = operation["notes"] {
            notes = value as? String ?? ""
        } else {
            notes = current.map { splitNotes($0.notes ?? "", kind: .event).text } ?? ""
        }
        if let value = operation["location"] {
            location = value as? String
        } else {
            location = current?.location
        }
        if let value = operation["timezone"] as? String {
            timezone = TimeZone(identifier: value)
        } else if creates {
            timezone = offsetZone(operation["start"] as! String)
        } else {
            timezone = current?.timeZone
        }
        changeAlarms = creates || operation["alarm_minutes"] != nil
        requiresFutureAlarms = changeAlarms || current.map { instant($0.startDate) != instant(begin) } ?? true
        if let minutes = operation["alarm_minutes"] as? Int {
            eventAlarms = [EKAlarm(relativeOffset: -60 * Double(minutes))]
        } else if changeAlarms {
            eventAlarms = []
        } else {
            eventAlarms = current?.alarms ?? []
        }
    }

    func validateTiming(now: Date, checkAlarms: Bool) throws {
        guard start > now else { throw BridgeError("event_started", "The event start must be in the future.") }
        if checkAlarms && eventAlarms.contains(where: { alarm in
            // Moving a start shifts relative alarms, but leaves an existing absolute
            // alarm unchanged; preserve an already-fired absolute alarm on such edits.
            if !changeAlarms && alarm.absoluteDate != nil { return false }
            return (alarm.absoluteDate ?? start.addingTimeInterval(alarm.relativeOffset)) <= now
        }) {
            throw BridgeError("alarm_in_past", "The requested event alarm must still be in the future.")
        }
    }

    func matches(_ event: EKEvent) -> Bool {
        guard !unsupportedStandalone(event), event.status != .canceled else { return false }
        func signatures(_ values: [EKAlarm]) -> [String] {
            standaloneAlarms(values).map(fingerprint)
        }
        return event.title == title && instant(event.startDate) == instant(start) && instant(event.endDate) == instant(end) &&
            splitNotes(event.notes ?? "", kind: .event).text == notes && (event.location ?? "") == (location ?? "") &&
            event.timeZone?.identifier == timezone?.identifier &&
            signatures(event.alarms ?? []) == signatures(eventAlarms) &&
            (!creates || event.availability != .free)
    }

    func write(to event: EKEvent) {
        event.title = title
        event.startDate = start
        event.endDate = end
        event.timeZone = timezone
        event.notes = withMetadata(notes, ["kind": "standalone_event", "event_id": eventID,
                                          "saved_start": instant(start), "saved_end": instant(end)])
        event.location = location
        if creates {
            event.isAllDay = false
            if event.calendar.supportedEventAvailabilities.contains(.busy) { event.availability = .busy }
        }
        if changeAlarms { event.alarms = eventAlarms }
    }
}

extension Bridge {
    private func calendarTarget(_ request: JSON) throws -> EKCalendar {
        try requireCalendarAccess()
        let plan = try calendarContainer()
        guard request["expected_plan_calendar_id"] as? String == plan.calendarIdentifier else {
            throw BridgeError("container_conflict", "The target iCloud calendar changed; refresh the calendar snapshot.")
        }
        return plan
    }

    private func standaloneLookup(_ operation: JSON, plan: EKCalendar) throws -> EKEvent? {
        let identity = operation["event_id"] as! String
        let nativeID = operation["id"] as? String
        var found: [String: EKEvent] = [:]
        func consider(_ event: EKEvent) {
            if ownedStandaloneEvent(event, plan: plan)?["event_id"] as? String == identity {
                found[eventID(event)] = event
            }
        }
        if let nativeID, let direct = store.event(withIdentifier: nativeID) {
            guard ownedStandaloneEvent(direct, plan: plan)?["event_id"] as? String == identity else {
                throw BridgeError("ownership_conflict", "The native ID does not refer to the requested standalone event.")
            }
            consider(direct)
        }
        let now = Date(), year: TimeInterval = 365 * 86400
        let lower = now.addingTimeInterval(-year), upper = now.addingTimeInterval(5 * year)
        events(from: lower, to: upper, calendars: [plan]).forEach(consider)
        if let (start, end) = validRange(operation), start < lower || end > upper {
            events(from: start, to: end, calendars: [plan]).forEach(consider)
        }
        guard found.count <= 1 else {
            throw BridgeError("ownership_conflict", "Several events have the same standalone identity.")
        }
        let current = found.values.first
        if let nativeID, let current, eventID(current) != nativeID {
            throw BridgeError("identity_conflict", "The logical event has a different native ID; refresh instead of recreating it.")
        }
        return current
    }

    private func refetchEditableStandalone(_ nativeID: String, identity: String, fingerprint expected: String,
                                            plan: EKCalendar) throws -> EKEvent {
        guard let fresh = store.event(withIdentifier: nativeID), fresh.refresh(),
              eventID(fresh) == nativeID,
              ownedStandaloneEvent(fresh, plan: plan)?["event_id"] as? String == identity,
              eventJSON(fresh, plan: plan)["fingerprint"] as? String == expected else {
            throw BridgeError("fingerprint_conflict", "The event changed or disappeared before mutation.")
        }
        try requireEditableStandalone(fresh, now: Date())
        return fresh
    }

    func calendarApply(_ request: JSON) throws -> JSON {
        var results: [JSON] = []
        do {
            let operation = request["operation"] as! JSON
            let op = operation["op"] as! String
            let identity = operation["event_id"] as! String
            let plan = try calendarTarget(request)
            let initial = try standaloneLookup(operation, plan: plan)
            let initialFields = initial.map { eventJSON($0, plan: plan) }
            let patch = op == "delete_event" ? nil : try StandaloneEventPatch(operation, current: op == "create_event" ? nil : initial)
            let identical = initial.flatMap { current in patch.map { $0.matches(current) } } ?? false
            let status = try standaloneMutationStatus(operation, current: initialFields, identical: identical)
            if let initial, op != "create_event" { try requireEditableStandalone(initial, now: Date()) }
            if status == "unchanged" {
                return ["results": [["op": op, "event_id": identity,
                                     "id": initial.map(eventID) ?? operation["id"] ?? null,
                                     "status": "unchanged", "verified": true]], "local_only": true]
            }
            if let patch { try patch.validateTiming(now: Date(), checkAlarms: patch.requiresFutureAlarms) }

            // Refetch immediately before mutation. Saving a deleted stale EKEvent could recreate it.
            store.reset()
            let currentPlan = try calendarTarget(request)
            guard currentPlan.calendarIdentifier == plan.calendarIdentifier else {
                throw BridgeError("container_conflict", "The calendar changed during the write.")
            }
            let current = try standaloneLookup(operation, plan: currentPlan)
            let currentFields = current.map { eventJSON($0, plan: currentPlan) }
            guard currentFields?["fingerprint"] as? String == initialFields?["fingerprint"] as? String else {
                throw BridgeError("fingerprint_conflict", "The event changed immediately before it could be saved.")
            }
            if let current { try requireEditableStandalone(current, now: Date()) }
            let savedID: String
            if op == "delete_event" {
                guard let current else { throw BridgeError("event_not_found", "The event disappeared before deletion.") }
                savedID = eventID(current)
                let fresh = try refetchEditableStandalone(savedID, identity: identity,
                    fingerprint: currentFields!["fingerprint"] as! String, plan: currentPlan)
                try store.remove(fresh, span: .thisEvent, commit: true)
            } else {
                let target = try StandaloneEventPatch(operation, current: op == "create_event" ? nil : current)
                try target.validateTiming(now: Date(), checkAlarms: target.requiresFutureAlarms)
                let calendars = try selectedCalendars(request, plan: currentPlan)
                if events(from: target.start, to: target.end, calendars: calendars).contains(where: {
                    eventID($0) != current.map(eventID) && $0.availability != .free && $0.status != .canceled
                }) {
                    throw BridgeError("schedule_conflict", "The event overlaps another busy calendar event.")
                }
                // This final direct read narrows the external-edit race after conflict enumeration.
                let event: EKEvent
                if let current {
                    let nativeID = eventID(current)
                    event = try refetchEditableStandalone(nativeID, identity: identity,
                        fingerprint: currentFields!["fingerprint"] as! String, plan: currentPlan)
                } else {
                    event = EKEvent(eventStore: store)
                    event.calendar = currentPlan
                }
                try target.validateTiming(now: Date(), checkAlarms: target.requiresFutureAlarms)
                target.write(to: event)
                try store.save(event, span: .thisEvent, commit: true)
                savedID = event.eventIdentifier ?? event.calendarItemIdentifier
            }
            var receipt: JSON = ["op": op, "event_id": identity, "id": savedID, "status": status, "verified": false]
            results.append(receipt)
            // A readback failure still carries the committed ID in results.
            store.reset()
            let readbackPlan = try calendarTarget(request)
            if op == "delete_event" {
                guard store.event(withIdentifier: savedID) == nil else {
                    throw BridgeError("readback_failed", "The deleted event was still present during readback.")
                }
            } else {
                guard let saved = store.event(withIdentifier: savedID),
                      ownedStandaloneEvent(saved, plan: readbackPlan)?["event_id"] as? String == identity,
                      patch?.matches(saved) == true else {
                    throw BridgeError("readback_failed", "Saved event fields could not be verified.")
                }
                receipt["event"] = eventJSON(saved, plan: readbackPlan)
            }
            receipt["verified"] = true
            results = [receipt]
            return ["results": results, "local_only": true]
        } catch {
            var failure = error as? BridgeError ?? BridgeError("write_failed", error.localizedDescription)
            failure.details["results"] = results
            failure.details["local_only"] = true
            throw failure
        }
    }
}
