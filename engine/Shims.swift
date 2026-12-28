import Foundation
import SwiftData
import UserNotifications

// 命令行里没有界面、锁屏、通知、手表和「健康」。这里用同名的空壳顶替这些和理解语音无关的部分，
// 其余全部是 App 的原文件。同名时编译器优先用本模块里的。

// MARK: 固定的时钟

/// 每道题都从同一时刻开始，每读一次走 1 毫秒，这样先后顺序和手机上一样，结果又能重现
enum BenchClock {
    nonisolated(unsafe) static var base = Date(timeIntervalSince1970: 1_800_000_000)
    nonisolated(unsafe) private static var ticks = 0
    private static let lock = NSLock()
    static func reset(_ date: Date) { lock.withLock { (base, ticks) = (date, 0) } }
    static func now() -> Date { lock.withLock { ticks += 1; return base.addingTimeInterval(Double(ticks) / 1000) } }
}
extension Date {
    init() { self = BenchClock.now() }
    var timeIntervalSinceNow: TimeInterval { timeIntervalSince(BenchClock.now()) }
}

// MARK: 系统

@MainActor final class UIApplication {
    enum State { case active, inactive, background }
    static let shared = UIApplication()
    /// 按后台算，就不会有声音和震动
    let applicationState = State.background
    var isIdleTimerDisabled = false
    func beginBackgroundTask() -> Int { 0 }
    func endBackgroundTask(_ id: Int) {}
}
final class UNUserNotificationCenter: @unchecked Sendable {
    private static let one = UNUserNotificationCenter()
    static func current() -> UNUserNotificationCenter { one }
    func add(_ request: UNNotificationRequest) {}
    func removePendingNotificationRequests(withIdentifiers: [String]) {}
    func removeDeliveredNotifications(withIdentifiers: [String]) {}
    func requestAuthorization(options: UNAuthorizationOptions) async throws -> Bool { false }
}

// MARK: App 里和语音无关的部分

@MainActor enum LiveActivityController {
    static func start(_ workout: Workout) {}
    static func show(_ rest: RestTimer.Rest?) {}
    static func show(_ voice: RestActivityAttributes.Voice?, for workout: Workout, rest: RestTimer.Rest?) {}
    static func flush() async {}
    static func end() {}
}
@MainActor final class CuePlayer {
    enum Tone { case tick, go, finish, ask }
    static let shared = CuePlayer()
    func play(_ tone: Tone? = nil, vibrate: Bool = false, say text: String? = nil) {}
    func beginRecording() throws {}
    func endRecording(_ tone: Tone?) {}
}
@MainActor final class SetStopwatch {
    static let shared = SetStopwatch()
    let set: SetEntry? = nil
    func cancel() {}
}
@MainActor final class WatchBridge { static let shared = WatchBridge(); func push(in context: ModelContext) {} }
@MainActor final class HealthService { static let shared = HealthService(); func save(_ workout: Workout, in context: ModelContext) {} }
@MainActor final class AccountStore { static let shared = AccountStore(); func workoutFinished() {} }
@MainActor enum WidgetBridge { static func refresh(in context: ModelContext) {} }
@MainActor enum IntervalEngine { static func removeNotifications() {} }
@MainActor enum FoodCatalog { static func seed(_ context: ModelContext) throws {} }
enum DemoData { static let isEnabled = false }
