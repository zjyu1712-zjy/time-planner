import AppKit
import Darwin
import Foundation

@main
struct Main {
    @MainActor
    static func main() {
        umask(0o077)
        var arguments = Array(CommandLine.arguments.dropFirst())
        let validateOnly = arguments.first == "--validate-request"
        if validateOnly { arguments.removeFirst() }
        guard arguments.count == 4, arguments[0] == "--request", arguments[2] == "--response" else {
            FileHandle.standardError.write(Data("Usage: TimePlannerBridge [--validate-request] --request PATH --response PATH\n".utf8))
            exit(64)
        }
        let requestURL = URL(fileURLWithPath: arguments[1])
        let responseURL = URL(fileURLWithPath: arguments[3])
        let request: JSON
        do {
            let bytes = try Data(contentsOf: requestURL)
            guard let value = try JSONSerialization.jsonObject(with: bytes) as? JSON else {
                throw BridgeError("invalid_request", "Request must be a JSON object.")
            }
            try validateRequest(value)
            request = value
        } catch {
            respond(to: responseURL, failure(error, fallback: "invalid_request"))
            return
        }
        if validateOnly {
            respond(to: responseURL, ["ok": true])
            return
        }

        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        Task { @MainActor in
            let payload: JSON
            do {
                var result = try await Bridge().perform(request)
                result["ok"] = true
                payload = result
            } catch {
                payload = failure(error, fallback: "eventkit_error")
            }
            respond(to: responseURL, payload)
            exit(0)
        }
        app.run()
    }

    private static func failure(_ error: Error, fallback: String) -> JSON {
        let error = error as? BridgeError ?? BridgeError(fallback, error.localizedDescription)
        return error.details.merging(["ok": false, "error": error.code, "message": error.message]) { _, value in value }
    }

    private static func respond(to url: URL, _ response: JSON) {
        do {
            try encoded(response).write(to: url, options: .atomic)
        } catch {
            FileHandle.standardError.write(Data("TimePlannerBridge could not write response: \(error.localizedDescription)\n".utf8))
            exit(74)
        }
    }
}
