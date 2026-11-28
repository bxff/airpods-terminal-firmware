import Foundation
import CoreAudio
import AudioToolbox
import IOBluetooth
#if HANDOFF_SOUND_SELECTOR
import AppKit
import ApplicationServices
#endif

struct Failure: Error, CustomStringConvertible {
    let description: String
    init(_ text: String) { description = text }
}
func address(_ selector: UInt32, _ scope: UInt32 = kAudioObjectPropertyScopeGlobal) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: selector, mScope: scope, mElement: kAudioObjectPropertyElementMain)
}
func scalar<T>(_ object: UInt32, _ selector: UInt32, _ initial: T) throws -> T {
    var a = address(selector), value = initial, size = UInt32(MemoryLayout<T>.size)
    let status = withUnsafeMutablePointer(to: &value) { AudioObjectGetPropertyData(object, &a, 0, nil, &size, $0) }
    guard status == noErr, size == MemoryLayout<T>.size else { throw Failure("CoreAudio property \(selector) unavailable: \(status)") }
    return value
}
func objects(_ object: UInt32, _ selector: UInt32, _ scope: UInt32 = kAudioObjectPropertyScopeGlobal) throws -> [UInt32] {
    var a = address(selector, scope), size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(object, &a, 0, nil, &size) == noErr, size <= 65536, size % 4 == 0 else { throw Failure("CoreAudio list unavailable") }
    if size == 0 { return [] }
    var values = [UInt32](repeating: 0, count: Int(size / 4))
    let status = values.withUnsafeMutableBytes { AudioObjectGetPropertyData(object, &a, 0, nil, &size, $0.baseAddress!) }
    guard status == noErr else { throw Failure("CoreAudio list changed/unavailable: \(status)") }
    return Array(values.prefix(Int(size / 4)))
}
func string(_ object: UInt32, _ selector: UInt32) throws -> String {
    var a = address(selector), value: Unmanaged<CFString>?, size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    let status = withUnsafeMutablePointer(to: &value) { AudioObjectGetPropertyData(object, &a, 0, nil, &size, $0) }
    guard status == noErr, let value = value else { throw Failure("CoreAudio string unavailable") }
    return value.takeRetainedValue() as String
}
func normalizedAddress(_ text: String) throws -> String {
    let value = text.replacingOccurrences(of: ":", with: "").replacingOccurrences(of: "-", with: "").lowercased()
    guard value.count == 12, value.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }), value != "000000000000", value != "ffffffffffff" else { throw Failure("Expected exact paired Bluetooth address") }
    return value
}
func paired(_ exact: String) throws -> IOBluetoothDevice {
    let key = try normalizedAddress(exact)
    let chars = Array(key)
    let formatted = stride(from: 0, to: chars.count, by: 2).map { String(chars[$0...$0+1]) }.joined(separator: "-")
    let until = ProcessInfo.processInfo.systemUptime + 0.35
    repeat {
        if let device = IOBluetoothDevice(addressString: formatted), device.isPaired(),
           let actual = device.addressString, try normalizedAddress(actual) == key { return device }
        Thread.sleep(forTimeInterval: 0.05)
    } while ProcessInfo.processInfo.systemUptime < until
    throw Failure("Exact Bluetooth device is not paired")
}
let system = UInt32(kAudioObjectSystemObject)
func outputDevices() throws -> [(UInt32, String)] {
    try objects(system, kAudioHardwarePropertyDevices).compactMap { object in
        if try objects(object, kAudioDevicePropertyStreams, kAudioObjectPropertyScopeOutput).isEmpty { return nil }
        return (object, try string(object, kAudioDevicePropertyDeviceUID))
    }
}
func defaultOutput() throws -> String {
    let device = try scalar(system, kAudioHardwarePropertyDefaultOutputDevice, UInt32(0))
    return try string(device, kAudioDevicePropertyDeviceUID)
}
func selectOutput(_ uid: String, expected: String? = nil,
                  available: () throws -> [(UInt32, String)], current: () throws -> String,
                  submit: (UInt32) throws -> Void, now: () -> Double,
                  pause: (Double) -> Void) throws {
    let matches = try available().filter { $0.1 == uid }
    guard matches.count == 1 else { throw Failure("Configured output UID not available uniquely") }
    if let expected = expected, try current() != expected { throw Failure("Default output changed by another client") }
    try submit(matches[0].0)
    let until = now() + 3
    while now() < until {
        if try current() == uid { return }
        pause(0.05)
    }
    throw Failure("Default output selection did not settle")
}
func setDefaultOutput(_ uid: String, expected: String? = nil) throws {
    try selectOutput(uid, expected: expected, available: outputDevices, current: defaultOutput,
        submit: { device in
            var selected = device, a = address(kAudioHardwarePropertyDefaultOutputDevice)
            guard AudioObjectSetPropertyData(system, &a, 0, nil, UInt32(MemoryLayout<UInt32>.size), &selected) == noErr else { throw Failure("Default output change rejected") }
        }, now: { ProcessInfo.processInfo.systemUptime }, pause: Thread.sleep(forTimeInterval:))
}
func restoreDecision(current: String, installed: String, previous: String, available: Set<String>) -> Bool {
    current == installed && previous != installed && available.contains(previous)
}
// The Bluetooth HAL can advertise a live output by UID while omitting it
// from the public device list. A single-member Core Audio aggregate exposes
// that exact output to ordinary default-following players.
func aggregateUID(_ target: String) -> String { "org.usbpods.handoff.output." + target }
func translateUID(_ uid: String) throws -> UInt32? {
    var key = uid as CFString, property = address(kAudioHardwarePropertyTranslateUIDToDevice)
    var id: UInt32 = 0, size: UInt32 = 4
    let rc = withUnsafePointer(to: &key) {
        AudioObjectGetPropertyData(system, &property, UInt32(MemoryLayout<CFString>.size), $0, &size, &id)
    }
    guard rc == noErr else { throw Failure("Cannot resolve audio device UID") }
    return id == kAudioObjectUnknown ? nil : id
}
func verifiedAggregate(_ uid: String) throws -> UInt32? {
    guard let id = try translateUID(aggregateUID(uid)) else { return nil }
    guard try scalar(id, kAudioObjectPropertyClass, UInt32(0)) == kAudioAggregateDeviceClassID
        else { throw Failure("Handoff output UID is already in use") }
    var property = address(kAudioAggregateDevicePropertyFullSubDeviceList)
    var members: Unmanaged<CFArray>?, size = UInt32(MemoryLayout<Unmanaged<CFArray>?>.size)
    let rc = withUnsafeMutablePointer(to: &members) { AudioObjectGetPropertyData(id, &property, 0, nil, &size, $0) }
    guard rc == noErr, let value = members, value.takeRetainedValue() as? [String] == [uid]
        else { throw Failure("Handoff output membership changed") }
    return id
}
func activeMember(_ aggregate: UInt32, target: String) throws -> Bool {
    let members = try objects(aggregate, kAudioAggregateDevicePropertyActiveSubDeviceList)
    guard members.count == 1, let physical = try translateUID(target), members[0] == physical else { return false }
    return try scalar(physical, kAudioDevicePropertyDeviceIsAlive, UInt32(0)) != 0 &&
        !objects(physical, kAudioDevicePropertyStreams, kAudioObjectPropertyScopeOutput).isEmpty
}
func outputVolume(_ device: UInt32) -> (adjustable: Bool, level: Float32) {
    var property = address(kAudioHardwareServiceDeviceProperty_VirtualMainVolume, kAudioObjectPropertyScopeOutput)
    var writable = DarwinBoolean(false), level: Float32 = 0, size = UInt32(MemoryLayout<Float32>.size)
    let adjustable = AudioObjectIsPropertySettable(device, &property, &writable) == noErr && writable.boolValue &&
        AudioObjectGetPropertyData(device, &property, 0, nil, &size, &level) == noErr && level.isFinite
    return (adjustable, level)
}
func playingSources(on uids: Set<String>) throws -> [String] {
    // Core Audio attributes a process on an aggregate to its physical member.
    // That member can be absent from kAudioHardwarePropertyDevices.
    let outputIDs = Set(try uids.compactMap(translateUID))
    var sources: [String] = []
    let ignored = Set(["com.apple.audio.coreaudiod", "com.apple.systemsoundserverd"])
    for process in try objects(system, kAudioHardwarePropertyProcessObjectList) {
        // A process can exit during enumeration. Retry the whole read once;
        // failure remains unknown rather than being interpreted as silence.
        let running = try scalar(process, kAudioProcessPropertyIsRunningOutput, UInt32(0))
        if running == 0 { continue }
        let pid = try scalar(process, kAudioProcessPropertyPID, Int32(0))
        if pid <= 0 || pid == ProcessInfo.processInfo.processIdentifier { continue }
        let bundle = try string(process, kAudioProcessPropertyBundleID)
        if ignored.contains(bundle) { continue }
        if !(try Set(objects(process, kAudioProcessPropertyDevices, kAudioObjectPropertyScopeOutput))).isDisjoint(with: outputIDs) {
            // CoreAudio can recreate its process object when changing devices.
            var info = proc_bsdinfo()
            let size = Int32(MemoryLayout.size(ofValue: info))
            if proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &info, size) == size {
                sources.append("\(pid):\(info.pbi_start_tvsec):\(info.pbi_start_tvusec)")
            } else {
                // Protected audio clients may expose a PID and bundle only.
                sources.append("\(pid):bundle:\(bundle)")
            }
        }
    }
    return Array(Set(sources)).sorted()
}
func snapshot(_ exact: String, _ outputUID: String) throws -> [String: Any] {
    let device = try paired(exact), current = try defaultOutput(), outputs = try outputDevices()
    let sources = try playingSources(on: [current, outputUID])
    let viaAggregate = current == aggregateUID(outputUID)
    let memberActive = viaAggregate ? try verifiedAggregate(outputUID).map { try activeMember($0, target: outputUID) } ?? false : false
    return ["schema": 2, "host": "mac", "aggregate_active": memberActive, "identity": try normalizedAddress(exact), "sources": sources.sorted(), "held_sources": sources.sorted(), "busy_unknown": false, "connected": device.isConnected(),
            "route_selected": current == outputUID, "default_output_uid": current,
            "output_uids": outputs.map { $0.1 }, "activity_kind": "active_output_io"]
}
func emit(_ object: Any) throws {
    let data = try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    print(String(data: data, encoding: .utf8)!)
}
#if HANDOFF_SOUND_SELECTOR
func axAttribute(_ element: AXUIElement, _ key: String) -> CFTypeRef? {
    var result: CFTypeRef?
    return AXUIElementCopyAttributeValue(element, key as CFString, &result) == .success ? result : nil
}
func soundRows(_ root: AXUIElement) -> [[AXUIElement]] {
    var queue = [root], tables: [[AXUIElement]] = []
    var i = 0
    while i < queue.count && i < 160 {
        let element = queue[i]
        i += 1
        if axAttribute(element, kAXRoleAttribute) as? String == kAXOutlineRole {
            if axAttribute(element, kAXIdentifierAttribute) as? String == "OutputSourceTable",
               let rows = axAttribute(element, kAXRowsAttribute) as? [AXUIElement] {
                tables.append([element] + rows)
            }
            continue
        }
        queue.append(contentsOf: axAttribute(element, kAXChildrenAttribute) as? [AXUIElement] ?? [])
    }
    return tables
}
func exactSoundRow(_ label: String, in labels: [Set<String>]) -> Int? {
    let candidates = labels.indices.filter { labels[$0].contains(label) }
    return candidates.count == 1 ? candidates[0] : nil
}
func soundRowLabels(_ row: AXUIElement) -> Set<String> {
    let children = axAttribute(row, kAXChildrenAttribute) as? [AXUIElement] ?? []
    let firstCell = children.prefix(1)
    let hostingViews = firstCell.flatMap { axAttribute($0, kAXChildrenAttribute) as? [AXUIElement] ?? [] }
    let nameFields = hostingViews.flatMap { axAttribute($0, kAXChildrenAttribute) as? [AXUIElement] ?? [] }
    return Set(([row] + firstCell + hostingViews + nameFields).flatMap { element in
        [kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute].compactMap {
            (axAttribute(element, $0) as? String)?.components(separatedBy: .newlines).first
        }
    })
}
func selectSound(_ name: String, _ uid: String, _ expected: String, _ source: String, deadline: Double) throws {
    let inspect = deadline == 0
    guard AXIsProcessTrusted() else { throw Failure("Sound selector lacks Accessibility permission") }
    guard !name.isEmpty, let target = try translateUID(uid),
          try string(target, kAudioDevicePropertyDeviceUID) == uid,
          try scalar(target, kAudioDevicePropertyTransportType, UInt32(0)) == kAudioDeviceTransportTypeBluetooth,
          try scalar(target, kAudioDevicePropertyDeviceIsAlive, UInt32(0)) != 0,
          outputVolume(target).adjustable else { throw Failure("Exact adjustable Bluetooth output unavailable") }
    let settings = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.systempreferences")
    guard settings.count == 1 else { throw Failure("Sound settings unavailable") }
    let app = AXUIElementCreateApplication(settings[0].processIdentifier)
    AXUIElementSetMessagingTimeout(app, 0.15)
    let tables = (axAttribute(app, kAXWindowsAttribute) as? [AXUIElement] ?? []).flatMap(soundRows)
    guard tables.count <= 1 else { throw Failure("Sound output table is ambiguous") }
    guard let rowsAndTable = tables.first, let table = rowsAndTable.first else {
        if inspect { try emit(["ready": false]); return }
        throw Failure("Sound output table unavailable")
    }
    let rows = Array(rowsAndTable.dropFirst())
    guard let candidate = exactSoundRow(name, in: rows.map(soundRowLabels)) else {
        if inspect { try emit(["ready": false]); return }
        throw Failure("Exact paired AirPods row unavailable or ambiguous in Sound")
    }
    let row = rows[candidate]
    guard soundRowLabels(row).contains(name), expected != uid,
          try playingSources(on: [expected, uid]).contains(source),
          try defaultOutput() == expected else { throw Failure("Playback or default output changed before Sound selection") }
    if inspect { try emit(["ready": true]); return }
    guard deadline.isFinite, Date().timeIntervalSince1970 < deadline else { throw Failure("Expired Sound selection") }
    let selection = AXUIElementSetAttributeValue(table, kAXSelectedRowsAttribute as CFString, [row] as CFArray)
    guard selection == .success else { throw Failure("Sound did not accept the exact AirPods row") }
    let until = ProcessInfo.processInfo.systemUptime + 3
    while ProcessInfo.processInfo.systemUptime < until {
        let current = try defaultOutput()
        if current == uid {
            let volume = outputVolume(target)
            if volume.adjustable && (try? scalar(target, kAudioDevicePropertyDeviceIsAlive, UInt32(0))) == 1 {
                try emit(["default_output_uid": uid, "adjustable": true]); return
            }
            try setDefaultOutput(expected, expected: uid)
            throw Failure("Physical route did not retain adjustable volume")
        }
        if current != expected { throw Failure("Default output changed while Sound was selecting") }
        Thread.sleep(forTimeInterval: 0.05)
    }
    throw Failure("Sound selection did not settle on the physical output")
}
#endif
func main(_ args: [String] = Array(CommandLine.arguments.dropFirst())) throws {
    guard let command = args.first else { throw Failure("Expected list/probe/connect/release/route/restore/self-test") }
    #if HANDOFF_SOUND_SELECTOR
    if command == "sound-permission", args.count == 1 {
        try emit(["trusted": AXIsProcessTrusted()]); return
    }
    if command == "prepare-sound", args.count == 1 {
        guard AXIsProcessTrusted() else { throw Failure("Sound selector lacks Accessibility permission") }
        let url = URL(string: "x-apple.systempreferences:com.apple.Sound-Settings.extension")!
        guard NSWorkspace.shared.open(url) else { throw Failure("Could not open Sound settings") }
        try emit(["opened": true]); return
    }
    if command == "inspect-sound", args.count == 5 {
        try selectSound(args[1], args[2], args[3], args[4], deadline: 0); return
    }
    if command == "select-sound", args.count == 6, let deadline = Double(args[5]), deadline > 0 {
        try selectSound(args[1], args[2], args[3], args[4], deadline: deadline); return
    }
    #endif
    if command == "route-name", args.count == 3 {
        let device = try paired(args[1]), uid = args[2]
        guard device.isConnected(), let name = device.name, !name.isEmpty,
              (IOBluetoothDevice.pairedDevices() as? [IOBluetoothDevice] ?? []).filter({ $0.name == name }).count == 1,
              let target = try translateUID(uid),
              try string(target, kAudioDevicePropertyDeviceUID) == uid,
              try scalar(target, kAudioDevicePropertyTransportType, UInt32(0)) == kAudioDeviceTransportTypeBluetooth,
              let address = device.addressString,
              try normalizedAddress(address) == normalizedAddress(String(uid.dropLast(":output".count))),
              uid.hasSuffix(":output") else {
            throw Failure("Exact paired Bluetooth output identity unavailable")
        }
        try emit(["name": name, "uid": uid]); return
    }
    if command == "self-test" {
        #if HANDOFF_SOUND_SELECTOR
        assert(exactSoundRow("Exact AirPods", in: [["Other"], ["Exact AirPods", "Bluetooth"]]) == 1)
        assert(exactSoundRow("Exact AirPods", in: [["Exact AirPods - familiar"]]) == nil)
        assert(exactSoundRow("Exact AirPods", in: [["Exact AirPods"], ["Exact AirPods"]]) == nil)
        #endif
        let normalized = try normalizedAddress("AA:bb:CC:dd:EE:ff")
        assert(normalized == "aabbccddeeff")
        assert(restoreDecision(current: "pods", installed: "pods", previous: "speakers", available: ["speakers"]))
        assert(!restoreDecision(current: "hdmi", installed: "pods", previous: "speakers", available: ["speakers"]))
        assert(!restoreDecision(current: "pods", installed: "pods", previous: "gone", available: ["speakers"]))
        func mustFail(_ action: () throws -> Void) {
            do { try action(); preconditionFailure("Expected bounded helper refusal") } catch {}
        }
        var tick = 0.0, selected = "speakers", submissions = 0
        func fakeSelect(_ uid: String, expected: String? = nil, outputs: [(UInt32, String)] = [(1,"speakers"),(2,"pods")], settles: Bool = true) throws {
            try selectOutput(uid, expected: expected, available: { outputs }, current: { selected },
                submit: { id in submissions += 1; if settles { selected = id==2 ? "pods":"speakers" } },
                now: { tick }, pause: { tick += $0 })
        }
        try fakeSelect("pods"); assert(selected == "pods" && submissions == 1)
        mustFail { try fakeSelect("missing") }; assert(submissions == 1)
        mustFail { try fakeSelect("pods", outputs: [(2,"pods"),(3,"pods")]) }; assert(submissions == 1)
        selected = "hdmi"; mustFail { try fakeSelect("speakers", expected: "pods") }; assert(submissions == 1 && selected == "hdmi")
        selected = "speakers"; tick = 0; mustFail { try fakeSelect("pods", settles: false) }; assert(tick >= 3 && submissions == 2)
        mustFail { try main(["unknown-operation"]) }; mustFail { try main(["route"]) }; mustFail { try main(["connect"]) }
        mustFail { _ = try normalizedAddress("invalid") }
        try emit(["self_test": true, "route_setter": "verified-refused-timeout-restore-guard-arguments"]); return
    }
    if command == "list" {
        let devices = (IOBluetoothDevice.pairedDevices() as? [IOBluetoothDevice] ?? []).map {
            ["address": $0.addressString ?? "", "name": $0.name ?? "", "connected": $0.isConnected()] as [String: Any]
        }
        let outputs = try outputDevices().map { ["uid": $0.1, "name": try string($0.0, kAudioObjectPropertyName)] }
        try emit(["paired": devices, "outputs": outputs, "default_output_uid": try defaultOutput()]); return
    }
    if command == "probe", args.count == 3 {
        // HAL can retire an object between enumeration and property reads.
        // Rebuild the entire snapshot on a short deadline.
        for attempt in 0..<3 {
            do { try emit(snapshot(args[1], args[2])); return }
            catch {
                if attempt == 2 { throw error }
                Thread.sleep(forTimeInterval: 0.06)
            }
        }
        return
    }
    if command == "connect", args.count == 2 {
        let device = try paired(args[1])
        if !device.isConnected() {
            let result = device.openConnection()
            guard result == kIOReturnSuccess || device.isConnected() else { throw Failure("Bluetooth connection failed: \(result)") }
        }
        try emit(["connected": device.isConnected()]); return
    }
    if command == "release", args.count == 2 {
        let device = try paired(args[1])
        if device.isConnected() {
            let result = device.closeConnection()
            guard result == kIOReturnSuccess else { throw Failure("Bluetooth release failed: \(result)") }
        }
        let until = ProcessInfo.processInfo.systemUptime + 3
        while device.isConnected() && ProcessInfo.processInfo.systemUptime < until { Thread.sleep(forTimeInterval: 0.05) }
        guard !device.isConnected() else { throw Failure("Bluetooth release did not settle") }
        try emit(["connected": false]); return
    }
    if command == "player-route", args.count == 3, let pid = Int32(args[2]), pid > 0 {
        let uid = args[1]
        var devices = Set<UInt32>()
        for process in try objects(system, kAudioHardwarePropertyProcessObjectList) {
            if try scalar(process, kAudioProcessPropertyPID, Int32(0)) == pid,
               try scalar(process, kAudioProcessPropertyIsRunningOutput, UInt32(0)) != 0 {
                devices.formUnion(try objects(process, kAudioProcessPropertyDevices, kAudioObjectPropertyScopeOutput))
            }
        }
        var allowed = Set<UInt32>()
        if let physical = try translateUID(uid) { allowed.insert(physical) }
        if let aggregate = try verifiedAggregate(uid), try activeMember(aggregate, target: uid) { allowed.insert(aggregate) }
        try emit(["running_output": !devices.isEmpty, "paired_output_only": !devices.isEmpty && devices.isSubset(of: allowed),
                  "other_outputs": devices.subtracting(allowed).count]); return
    }
    if command == "output-volume", args.count == 1 {
        let id = try scalar(system, kAudioHardwarePropertyDefaultOutputDevice, UInt32(0))
        let volume = outputVolume(id)
        let uid = try string(id, kAudioDevicePropertyDeviceUID)
        guard try defaultOutput() == uid else { throw Failure("Default output changed while checking volume") }
        var result: [String: Any] = ["adjustable": volume.adjustable, "default_output_uid": uid]
        if volume.adjustable { result["level"] = volume.level }
        try emit(result); return
    }
    if command == "remove-output", args.count == 2 {
        guard let id = try verifiedAggregate(args[1]) else { try emit(["removed":false]); return }
        let selected = try scalar(system, kAudioHardwarePropertyDefaultOutputDevice, UInt32(0))
        let input = try scalar(system, kAudioHardwarePropertyDefaultInputDevice, UInt32(0))
        guard id != selected, id != input, try scalar(id, kAudioDevicePropertyDeviceIsRunningSomewhere, UInt32(0)) == 0
            else { throw Failure("Handoff output is in use") }
        guard AudioHardwareDestroyAggregateDevice(id) == noErr else { throw Failure("Could not remove handoff output") }
        try emit(["removed":true]); return
    }
    if command == "route", args.count == 2 || args.count == 3 {
        guard let id = try translateUID(args[1]), outputVolume(id).adjustable else {
            throw Failure("Output has no adjustable system volume")
        }
        try setDefaultOutput(args[1], expected: args.count == 3 ? args[2] : nil); try emit(["default_output_uid": try defaultOutput()]); return
    }
    if command == "restore", args.count == 3 {
        let current = try defaultOutput(), available = Set(try outputDevices().map { $0.1 })
        let restore = restoreDecision(current: current, installed: args[1], previous: args[2], available: available)
        if restore { try setDefaultOutput(args[2], expected: args[1]) }
        try emit(["restored": restore, "default_output_uid": try defaultOutput()]); return
    }
    throw Failure("Invalid helper operation/arguments")
}
do { try main() }
catch {
    let data = try! JSONSerialization.data(withJSONObject: ["error": String(describing: error)])
    fputs(String(data: data, encoding: .utf8)! + "\n", stderr); exit(1)
}
