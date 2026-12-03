import EventKit
import CoreLocation
import Foundation

@main
struct NativeCalendarValidation {
    @MainActor
    static func main() throws {
        func check(_ condition: @autoclosure () -> Bool, _ name: String) {
            guard condition() else { fatalError("FAIL: \(name)") }
        }
        func rejected(_ action: () throws -> Void) -> Bool {
            do { try action(); return false } catch { return true }
        }
        // These objects are never fetched from or saved to EventKit.
        let store = EKEventStore()
        let calendar = EKCalendar(for: .event, eventStore: store)
        let event = EKEvent(eventStore: store)
        event.calendar = calendar
        let operation: JSON = ["op": "create_event", "event_id": "synthetic-event", "title": "Synthetic meeting",
                               "start": "2030-06-03T09:00:00+08:00", "end": "2030-06-03T10:00:00+08:00",
                               "notes": "Synthetic notes", "location": "Synthetic room", "timezone": "Asia/Shanghai"]
        let patch = try StandaloneEventPatch(operation, current: nil)
        patch.write(to: event)
        check(event.alarms?.isEmpty ?? true, "new standalone event has no implicit alert")
        check(event.title == "Synthetic meeting" && event.location == "Synthetic room", "map standalone title and location")
        check(event.timeZone?.identifier == "Asia/Shanghai", "preserve requested timezone")
        check(ownedBlock(event, plan: calendar) == nil, "standalone is not a linked task block")
        let view = eventJSON(event, plan: calendar)
        check(view["standalone"] as? Bool == true && view["event_id"] as? String == "synthetic-event",
              "snapshot exposes independent identity")
        check(view["managed"] as? Bool == false && view["task_id"] is NSNull && view["block_id"] is NSNull,
              "legacy task scheduler cannot mutate standalone events")
        check(view["notes"] as? String == "Synthetic notes" && view["location"] as? String == "Synthetic room",
              "snapshot exposes editable plain fields")
        check(patch.matches(event), "create replay matches persisted requested fields")
        event.location = "Phone changed room"
        check(!patch.matches(event), "changed create replay is distinguishable")
        check(eventJSON(event, plan: calendar)["fingerprint"] as? String != view["fingerprint"] as? String,
              "fingerprint includes location edits")
        event.alarms = [EKAlarm(relativeOffset: -600), EKAlarm(relativeOffset: -1800)]
        let update = try StandaloneEventPatch(["op": "update_event", "event_id": "synthetic-event", "title": "Renamed"], current: event)
        update.write(to: event)
        check(event.alarms?.count == 2 && event.location == "Phone changed room", "omitted update preserves phone alarms and other fields")
        check(splitNotes(event.notes ?? "", kind: .event).text == "Synthetic notes", "omitted notes preserve plain notes")
        let movedEarlier = try StandaloneEventPatch(["op": "update_event", "event_id": "synthetic-event",
            "start": "2030-06-03T08:10:00+08:00", "end": "2030-06-03T09:10:00+08:00"], current: event)
        check(movedEarlier.requiresFutureAlarms, "moving start revalidates preserved relative alarms")
        check(rejected { try movedEarlier.validateTiming(now: parseInstant("2030-06-03T00:00:00Z")!, checkAlarms: movedEarlier.requiresFutureAlarms) },
              "moving start cannot shift a preserved alarm into the past")
        check(!update.requiresFutureAlarms, "title-only update does not invalidate a past unchanged alarm")
        let zeroEvent = EKEvent(eventStore: store)
        zeroEvent.calendar = calendar
        var zeroOperation = operation
        zeroOperation["alarm_minutes"] = 0
        let zeroPatch = try StandaloneEventPatch(zeroOperation, current: nil)
        zeroPatch.write(to: zeroEvent)
        let zeroFingerprint = eventJSON(zeroEvent, plan: calendar)["fingerprint"] as! String
        zeroEvent.alarms = [EKAlarm(relativeOffset: 0.0)]
        check(eventJSON(zeroEvent, plan: calendar)["fingerprint"] as? String == zeroFingerprint,
              "positive and negative zero alarm offsets have identical fingerprints")
        check(zeroPatch.matches(zeroEvent), "zero-minute event alarm survives signed-zero normalization on readback")
        event.alarms = [EKAlarm(absoluteDate: parseInstant("2030-06-02T00:00:00Z")!)]
        let unchangedAbsoluteAlarm = try StandaloneEventPatch(["op": "update_event", "event_id": "synthetic-event",
            "start": "2030-06-03T11:00:00+08:00", "end": "2030-06-03T12:00:00+08:00"], current: event)
        try unchangedAbsoluteAlarm.validateTiming(now: parseInstant("2030-06-03T00:00:00Z")!, checkAlarms: unchangedAbsoluteAlarm.requiresFutureAlarms)
        let clear = try StandaloneEventPatch(["op": "update_event", "event_id": "synthetic-event", "alarm_minutes": NSNull(), "notes": NSNull()], current: event)
        clear.write(to: event)
        check(event.alarms?.isEmpty ?? true, "explicit null removes alarms")
        check(splitNotes(event.notes ?? "", kind: .event).text == "", "explicit null clears notes without removing identity")
        let now = parseInstant("2030-06-03T00:00:00Z")!
        try patch.validateTiming(now: now, checkAlarms: true)
        check(rejected { try patch.validateTiming(now: parseInstant("2030-06-03T01:00:00Z")!, checkAlarms: true) }, "reject event starting now")
        var alarmOperation = operation
        alarmOperation["alarm_minutes"] = 120
        let earlyAlarm = try StandaloneEventPatch(alarmOperation, current: nil)
        check(rejected { try earlyAlarm.validateTiming(now: now, checkAlarms: true) }, "reject requested alarm in past")
        try requireEditableStandalone(event, now: now)
        event.isAllDay = true
        check(rejected { try requireEditableStandalone(event, now: now) }, "reject manually converted all-day event")
        event.isAllDay = false
        event.recurrenceRules = [EKRecurrenceRule(recurrenceWith: .daily, interval: 1, end: nil)]
        check(rejected { try requireEditableStandalone(event, now: now) }, "reject recurrence conversion")
        check(eventJSON(event, plan: calendar)["standalone"] as? Bool == true, "unsupported phone edits retain read identity")
        let alarmEvent = EKEvent(eventStore: store)
        alarmEvent.calendar = calendar
        var alarmCreate = operation
        alarmCreate["alarm_minutes"] = 10
        let alarmPatch = try StandaloneEventPatch(alarmCreate, current: nil)
        alarmPatch.write(to: alarmEvent)
        let originalAlarmFingerprint = eventJSON(alarmEvent, plan: calendar)["fingerprint"] as! String
        let emailAlarm = EKAlarm(relativeOffset: -600)
        emailAlarm.emailAddress = "synthetic@example.invalid"
        alarmEvent.alarms = [emailAlarm]
        check(eventJSON(alarmEvent, plan: calendar)["fingerprint"] as? String != originalAlarmFingerprint,
              "alarm recipient and delivery type changes invalidate fingerprint")
        check(!alarmPatch.matches(alarmEvent), "email alarm does not match requested display alarm replay")
        let emailUpdate = try StandaloneEventPatch(["op": "update_event", "event_id": "synthetic-event", "title": "Preserve email"], current: alarmEvent)
        emailUpdate.write(to: alarmEvent)
        check(alarmEvent.alarms?.first?.emailAddress == "synthetic@example.invalid", "omitted alarms preserve their delivery properties")
        let geofence = EKAlarm(relativeOffset: -600)
        let location = EKStructuredLocation(title: "Synthetic geofence")
        location.geoLocation = CLLocation(latitude: 0, longitude: 0)
        location.radius = 100
        geofence.structuredLocation = location
        geofence.proximity = .enter
        alarmEvent.alarms = [geofence]
        alarmEvent.title = operation["title"] as? String
        check(eventJSON(alarmEvent, plan: calendar)["fingerprint"] as? String != originalAlarmFingerprint,
              "geofence alarm changes invalidate fingerprint")
        check(!alarmPatch.matches(alarmEvent), "geofence alarm does not match ordinary requested alarm")
        let geoFingerprint = eventJSON(alarmEvent, plan: calendar)["fingerprint"] as! String
        geofence.proximity = .leave
        alarmEvent.alarms = [geofence]
        check(eventJSON(alarmEvent, plan: calendar)["fingerprint"] as? String != geoFingerprint,
              "geofence entry versus exit is part of fingerprint")
        let audio = EKAlarm(relativeOffset: -600)
        audio.soundName = "Synthetic sound"
        alarmEvent.alarms = [audio]
        check(eventJSON(alarmEvent, plan: calendar)["fingerprint"] as? String != originalAlarmFingerprint,
              "audio type and name are part of fingerprint")
        check(!alarmPatch.matches(alarmEvent), "audio alarm does not match requested display alarm")
        print("Native standalone calendar validation passed (unsaved objects only)")
    }
}
