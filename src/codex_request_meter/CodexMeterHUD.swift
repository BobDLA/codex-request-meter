import AppKit
import Darwin
import Foundation

struct PromptSnapshot: Decodable {
    let tokens: Int?
    let input_tokens: Int?
    let cached_input_tokens: Int?
    let cache_write_input_tokens: Int?
    let output_tokens: Int?
    let cost: Double?
    let currency: String?
    let calls: Int?
    let agents: Int?
    let live_agents: Int?
}

struct SessionSnapshot: Decodable {
    let tokens: Int?
    let cost: Double?
    let currency: String?
}

struct LiveSnapshot: Decodable {
    let session_id: String?
    let session_name: String?
    let turn_id: String?
    let project_name: String?
    let cwd: String?
    let active: Bool?
    let state: String?
    let updated_at: Double?
    let started_at: Double?
    let elapsed: Double?
    let model: String?
    let prompt: PromptSnapshot?
    let session: SessionSnapshot?
}

let FIELD_LABELS: [(String, String)] = [
    ("project", "项目名称"),
    ("session_name", "会话名称"),
    ("model", "模型"),
    ("prompt", "Prompt 用量与费用"),
    ("input", "输入 tokens (in)"),
    ("cache", "缓存 tokens (cache)"),
    ("output", "输出 tokens (out)"),
    ("agents", "子代理数 (agents)"),
    ("calls", "调用次数 (calls)"),
    ("session", "会话累计 (Session)"),
    ("elapsed", "运行计时"),
]

final class HUDConfigStore {
    static let allFields = Set(FIELD_LABELS.map { $0.0 })
    let url: URL
    var fields: Set<String> = HUDConfigStore.allFields
    var signature: (Int64, Int)?

    init(url: URL) {
        self.url = url
        reload(force: true)
    }

    private func currentSignature() -> (Int64, Int)? {
        var info = stat()
        guard stat(url.path, &info) == 0 else { return nil }
        let nanos = Int64(info.st_mtimespec.tv_sec) * 1_000_000_000 + Int64(info.st_mtimespec.tv_nsec)
        return (nanos, Int(info.st_size))
    }

    private func sameSignature(_ left: (Int64, Int)?, _ right: (Int64, Int)?) -> Bool {
        switch (left, right) {
        case (nil, nil): return true
        case let (l?, r?): return l.0 == r.0 && l.1 == r.1
        default: return false
        }
    }

    func reload(force: Bool = false) {
        let current = currentSignature()
        if !force && sameSignature(signature, current) { return }
        signature = current
        guard let data = try? Data(contentsOf: url),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let values = object["fields"] as? [String]
        else {
            fields = Self.allFields
            return
        }
        let version = object["version"] as? Int ?? 1
        var selected = Set(values.filter { Self.allFields.contains($0) })
        if version < 2 {
            selected.insert("model")
        }
        fields = selected
        if version < 2 {
            save()
        }
    }

    func save() {
        let directory = url.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let ordered = FIELD_LABELS.map { $0.0 }.filter { fields.contains($0) }
        guard let data = try? JSONSerialization.data(
            withJSONObject: ["version": 2, "fields": ordered],
            options: [.prettyPrinted, .sortedKeys]
        ) else { return }
        try? data.write(to: url, options: .atomic)
        signature = currentSignature()
    }
}

final class StateStore {
    let directory: URL

    init(directory: URL) {
        self.directory = directory
    }

    func loadActive(now: TimeInterval) -> [LiveSnapshot] {
        guard let urls = try? FileManager.default.contentsOfDirectory(
            at: directory,
            includingPropertiesForKeys: nil
        ) else {
            return []
        }
        var active: [LiveSnapshot] = []
        for url in urls where url.pathExtension == "json" {
            guard let data = try? Data(contentsOf: url),
                  let snapshot = try? JSONDecoder().decode(LiveSnapshot.self, from: data),
                  (snapshot.active ?? false)
            else { continue }
            let age = now - (snapshot.updated_at ?? 0)
            guard age >= -30 && age < 10 else { continue }
            active.append(snapshot)
        }
        active.sort { left, right in
            let leftStarted = left.started_at ?? left.updated_at ?? 0
            let rightStarted = right.started_at ?? right.updated_at ?? 0
            if leftStarted != rightStarted {
                return leftStarted > rightStarted
            }
            let leftUpdated = left.updated_at ?? 0
            let rightUpdated = right.updated_at ?? 0
            if leftUpdated != rightUpdated {
                return leftUpdated > rightUpdated
            }
            return (left.session_id ?? "") < (right.session_id ?? "")
        }
        return active
    }
}

func groupedNumber(_ value: Int?) -> String {
    guard let value else { return "—" }
    let formatter = NumberFormatter()
    formatter.numberStyle = .decimal
    formatter.locale = Locale(identifier: "en_US_POSIX")
    formatter.groupingSeparator = ","
    formatter.usesGroupingSeparator = true
    return formatter.string(from: NSNumber(value: value)) ?? "\(value)"
}

func formatCost(_ cost: Double?, _ currency: String?) -> String {
    let code = (currency ?? "USD").uppercased()
    guard let cost else { return "\(code) n/a" }
    return String(format: "%@ %.4f", code, cost)
}

func formatElapsed(_ seconds: Double) -> String {
    let total = max(0, Int(seconds))
    let hours = total / 3600
    let minutes = (total % 3600) / 60
    let secs = total % 60
    if hours > 0 {
        return String(format: "%d:%02d:%02d", hours, minutes, secs)
    }
    return String(format: "%02d:%02d", minutes, secs)
}

func makeLabel(
    _ text: String,
    font: NSFont,
    color: NSColor,
    alignment: NSTextAlignment = .left
) -> NSTextField {
    let label = NSTextField(labelWithString: text)
    label.font = font
    label.textColor = color
    label.alignment = alignment
    label.lineBreakMode = .byTruncatingTail
    label.maximumNumberOfLines = 1
    label.isSelectable = false
    label.isEditable = false
    label.drawsBackground = false
    label.isBezeled = false
    return label
}

func displayModelName(_ raw: String) -> String {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return "—" }
    if let tail = trimmed.split(separator: "/").last {
        return String(tail)
    }
    return trimmed
}

func costAttributedText(
    prefix: String,
    cost: String,
    suffix: String,
    fontSize: CGFloat,
    color: NSColor
) -> NSAttributedString {
    let regular = NSFont.monospacedDigitSystemFont(ofSize: fontSize, weight: .regular)
    let bold = NSFont.monospacedDigitSystemFont(ofSize: fontSize, weight: .bold)
    let result = NSMutableAttributedString()
    if !prefix.isEmpty {
        result.append(NSAttributedString(string: prefix, attributes: [.font: regular, .foregroundColor: color]))
    }
    if !cost.isEmpty {
        result.append(NSAttributedString(string: cost, attributes: [.font: bold, .foregroundColor: color]))
    }
    if !suffix.isEmpty {
        result.append(NSAttributedString(string: suffix, attributes: [.font: regular, .foregroundColor: color]))
    }
    return result
}

class FlippedView: NSView {
    override var isFlipped: Bool { true }
}

final class CardView: FlippedView {
    let corner: CGFloat

    init(frame: NSRect, corner: CGFloat) {
        self.corner = corner
        super.init(frame: frame)
        wantsLayer = true
        layer?.backgroundColor = NSColor(srgbRed: 0.985, green: 0.986, blue: 0.992, alpha: 0.97).cgColor
        layer?.cornerRadius = corner
        layer?.borderWidth = 1
        layer?.borderColor = NSColor.black.withAlphaComponent(0.08).cgColor
        layer?.shadowColor = NSColor.black.cgColor
        layer?.shadowOpacity = 0.20
        layer?.shadowRadius = 16
        layer?.shadowOffset = CGSize(width: 0, height: -4)
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    override func layout() {
        super.layout()
        layer?.shadowPath = CGPath(
            roundedRect: bounds,
            cornerWidth: corner,
            cornerHeight: corner,
            transform: nil
        )
    }
}

final class DragView: NSView {
    var interactiveViews: [NSView] = []

    override var isFlipped: Bool { true }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool {
        return true
    }

    override func hitTest(_ point: NSPoint) -> NSView? {
        let local = superview.map { convert(point, from: $0) } ?? point
        for view in interactiveViews.reversed() where !view.isHidden {
            let frameInSelf = convert(view.bounds, from: view)
            if frameInSelf.contains(local) {
                return view
            }
        }
        return self
    }

    override func mouseDown(with event: NSEvent) {
        window?.performDrag(with: event)
    }
}

final class HUDActionButton: NSButton {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool {
        return true
    }
}

final class ResizeEdgeView: FlippedView {
    let leftEdge: Bool
    let drawsGrip: Bool
    var onResize: ((CGFloat, CGFloat, Bool) -> Void)?
    var startFrame: NSRect = .zero
    var startMouseX: CGFloat = 0

    init(frame: NSRect, leftEdge: Bool, drawsGrip: Bool) {
        self.leftEdge = leftEdge
        self.drawsGrip = drawsGrip
        super.init(frame: frame)
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    override func resetCursorRects() {
        addCursorRect(bounds, cursor: .resizeLeftRight)
    }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool {
        return true
    }

    override func mouseDown(with event: NSEvent) {
        startFrame = window?.frame ?? .zero
        startMouseX = NSEvent.mouseLocation.x
    }

    override func mouseDragged(with event: NSEvent) {
        let delta = NSEvent.mouseLocation.x - startMouseX
        let proposedWidth = leftEdge ? startFrame.width - delta : startFrame.width + delta
        let anchorX = leftEdge ? startFrame.maxX : startFrame.minX
        onResize?(proposedWidth, anchorX, leftEdge)
    }

    override func draw(_ dirtyRect: NSRect) {
        guard drawsGrip else { return }
        NSColor(calibratedWhite: 0.35, alpha: 0.5).setStroke()
        let path = NSBezierPath()
        path.lineWidth = 1.3
        let baseX = bounds.width - 3
        let baseY = bounds.height - 3
        for index in 0..<3 {
            let offset = CGFloat(index) * 3.5
            path.move(to: NSPoint(x: baseX - 7 + offset, y: baseY))
            path.line(to: NSPoint(x: baseX, y: baseY - 7 + offset))
        }
        path.stroke()
    }
}

final class GroupHeaderView: FlippedView {
    let titleLabel: NSTextField
    let countLabel: NSTextField

    override init(frame: NSRect) {
        let primary = NSColor(srgbRed: 0.22, green: 0.24, blue: 0.28, alpha: 1)
        let secondary = NSColor(srgbRed: 0.45, green: 0.47, blue: 0.51, alpha: 1)
        titleLabel = makeLabel(
            "",
            font: NSFont.systemFont(ofSize: 11.5, weight: .semibold),
            color: primary
        )
        countLabel = makeLabel(
            "",
            font: NSFont.monospacedDigitSystemFont(ofSize: 10.5, weight: .regular),
            color: secondary,
            alignment: .right
        )
        super.init(frame: frame)
        wantsLayer = true
        layer?.backgroundColor = NSColor.black.withAlphaComponent(0.04).cgColor
        layer?.cornerRadius = 6
        addSubview(titleLabel)
        addSubview(countLabel)
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    func configure(project: String, count: Int, width: CGFloat) {
        let projectName = project.isEmpty ? "未命名项目" : project
        let text = "项目 · \(projectName)"
        titleLabel.stringValue = text
        titleLabel.toolTip = text
        countLabel.stringValue = "\(count) 个会话"
        titleLabel.frame = NSRect(x: 8, y: 4, width: max(60, width - 100), height: 16)
        countLabel.frame = NSRect(x: max(68, width - 92), y: 4, width: 86, height: 16)
    }
}

final class SessionRowView: FlippedView {
    var sessionId = ""
    var onOpen: ((String) -> Void)?
    let dot = NSView()
    let nameLabel: NSTextField
    let stateLabel: NSTextField
    let modelLabel: NSTextField
    let promptLabel: NSTextField
    let sessionLabel: NSTextField
    let separator = NSView()

    override init(frame: NSRect) {
        let primary = NSColor(srgbRed: 0.10, green: 0.11, blue: 0.13, alpha: 1)
        let secondary = NSColor(srgbRed: 0.40, green: 0.42, blue: 0.46, alpha: 1)
        let accent = NSColor(srgbRed: 0.08, green: 0.58, blue: 0.31, alpha: 1)
        nameLabel = makeLabel(
            "",
            font: NSFont.systemFont(ofSize: 13.5, weight: .semibold),
            color: primary
        )
        stateLabel = makeLabel(
            "",
            font: NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .medium),
            color: accent,
            alignment: .right
        )
        modelLabel = makeLabel(
            "",
            font: NSFont.systemFont(ofSize: 11, weight: .medium),
            color: secondary
        )
        promptLabel = makeLabel(
            "",
            font: NSFont.monospacedDigitSystemFont(ofSize: 10.8, weight: .regular),
            color: primary
        )
        sessionLabel = makeLabel(
            "",
            font: NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .regular),
            color: secondary
        )
        super.init(frame: frame)
        wantsLayer = true
        dot.wantsLayer = true
        dot.layer?.cornerRadius = 4
        dot.layer?.backgroundColor = accent.cgColor
        addSubview(dot)
        addSubview(nameLabel)
        addSubview(stateLabel)
        addSubview(modelLabel)
        addSubview(promptLabel)
        addSubview(sessionLabel)
        separator.wantsLayer = true
        separator.layer?.backgroundColor = NSColor.black.withAlphaComponent(0.07).cgColor
        addSubview(separator)
    }

    required init?(coder: NSCoder) {
        fatalError("init(coder:) has not been implemented")
    }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool {
        return true
    }

    override func resetCursorRects() {
        super.resetCursorRects()
        if !sessionId.isEmpty {
            addCursorRect(bounds, cursor: .pointingHand)
        }
    }

    override func mouseDown(with event: NSEvent) {
        if !sessionId.isEmpty {
            onOpen?(sessionId)
        } else {
            super.mouseDown(with: event)
        }
    }

    static func hasMetrics(_ fields: Set<String>) -> Bool {
        return ["prompt", "input", "cache", "output", "agents", "calls"].contains { fields.contains($0) }
    }

    static func rowHeight(fields: Set<String>) -> CGFloat {
        var lines = 0
        if fields.contains("model") { lines += 1 }
        if hasMetrics(fields) { lines += 1 }
        if fields.contains("session") { lines += 1 }
        if lines == 0 { return 36 }
        return 25 + CGFloat(lines) * 18 + 9
    }

    func configure(snapshot: LiveSnapshot, now: TimeInterval, width: CGFloat, fields: Set<String>) {
        let primary = NSColor(srgbRed: 0.10, green: 0.11, blue: 0.13, alpha: 1)
        let secondary = NSColor(srgbRed: 0.40, green: 0.42, blue: 0.46, alpha: 1)
        let accent = NSColor(srgbRed: 0.08, green: 0.58, blue: 0.31, alpha: 1)

        let newSessionId = snapshot.session_id ?? ""
        if newSessionId != sessionId {
            sessionId = newSessionId
            window?.invalidateCursorRects(for: self)
        }
        toolTip = sessionId.isEmpty ? nil : "点击打开 Codex 会话"

        let showName = fields.contains("session_name")
        nameLabel.isHidden = !showName
        if showName {
            let rawName = (snapshot.session_name ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let displayName = rawName.isEmpty ? "未命名会话" : rawName
            nameLabel.stringValue = displayName
            nameLabel.toolTip = displayName
        } else {
            nameLabel.stringValue = ""
            nameLabel.toolTip = nil
        }

        let showElapsed = fields.contains("elapsed")
        stateLabel.isHidden = !showElapsed
        if showElapsed {
            let baseElapsed = snapshot.elapsed ?? 0
            let started = snapshot.started_at ?? (now - baseElapsed)
            let elapsed = max(0, now - started)
            stateLabel.stringValue = "\(snapshot.state ?? "working") \(formatElapsed(elapsed))"
        } else {
            stateLabel.stringValue = ""
        }
        dot.layer?.backgroundColor = accent.cgColor
        stateLabel.textColor = accent

        let showModel = fields.contains("model")
        modelLabel.isHidden = !showModel
        if showModel {
            let rawModel = (snapshot.model ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let modelName = displayModelName(rawModel)
            modelLabel.stringValue = "模型 \(modelName)"
            modelLabel.toolTip = rawModel.isEmpty ? nil : rawModel
        } else {
            modelLabel.stringValue = ""
            modelLabel.toolTip = nil
        }

        var metricParts: [String] = []
        if let prompt = snapshot.prompt {
            let showPrompt = fields.contains("prompt")
            let promptPrefix = showPrompt
                ? "Prompt \(groupedNumber(prompt.tokens)) tok / "
                : ""
            let promptCost = showPrompt ? formatCost(prompt.cost, prompt.currency) : ""
            if showPrompt {
                metricParts.append(promptPrefix + promptCost)
            }
            var breakdown: [String] = []
            if fields.contains("input") {
                breakdown.append("in \(groupedNumber(prompt.input_tokens ?? 0))")
            }
            if fields.contains("cache") {
                breakdown.append("cache \(groupedNumber(prompt.cached_input_tokens ?? 0))")
            }
            if fields.contains("output") {
                breakdown.append("out \(groupedNumber(prompt.output_tokens ?? 0))")
            }
            if fields.contains("agents") {
                breakdown.append("agents \(prompt.agents ?? 0)")
            }
            if fields.contains("calls") {
                breakdown.append("calls \(prompt.calls ?? 0)")
            }
            let breakdownText = breakdown.isEmpty ? "" : "[" + breakdown.joined(separator: " | ") + "]"
            if !breakdown.isEmpty {
                metricParts.append(breakdownText)
            }
            let metricsText = metricParts.joined(separator: "  ")
            promptLabel.isHidden = metricsText.isEmpty
            if metricsText.isEmpty {
                promptLabel.stringValue = ""
                promptLabel.toolTip = nil
            } else {
                let suffix = breakdownText.isEmpty
                    ? ""
                    : (promptPrefix.isEmpty ? breakdownText : "  " + breakdownText)
                promptLabel.attributedStringValue = costAttributedText(
                    prefix: promptPrefix,
                    cost: promptCost,
                    suffix: suffix,
                    fontSize: 10.8,
                    color: primary
                )
                promptLabel.toolTip = metricsText
            }
        } else {
            promptLabel.isHidden = !Self.hasMetrics(fields)
            if !promptLabel.isHidden {
                promptLabel.attributedStringValue = NSAttributedString(
                    string: "Prompt —",
                    attributes: [
                        .font: NSFont.monospacedDigitSystemFont(ofSize: 10.8, weight: .regular),
                        .foregroundColor: secondary,
                    ]
                )
                promptLabel.toolTip = nil
            } else {
                promptLabel.stringValue = ""
            }
        }

        let showSession = fields.contains("session")
        sessionLabel.isHidden = !showSession
        if showSession {
            if let session = snapshot.session {
                let prefix = "Session \(groupedNumber(session.tokens)) tok / "
                let cost = formatCost(session.cost, session.currency)
                let text = prefix + cost
                sessionLabel.attributedStringValue = costAttributedText(
                    prefix: prefix,
                    cost: cost,
                    suffix: "",
                    fontSize: 11,
                    color: secondary
                )
                sessionLabel.toolTip = text
            } else {
                sessionLabel.stringValue = "Session —"
                sessionLabel.toolTip = nil
            }
        } else {
            sessionLabel.stringValue = ""
        }

        dot.frame = NSRect(x: 0, y: 9, width: 8, height: 8)
        let nameWidth = max(60, width - 16 - (showElapsed ? 112 : 0))
        nameLabel.frame = NSRect(x: 16, y: 4, width: nameWidth, height: 18)
        stateLabel.frame = NSRect(x: max(16, width - 112), y: 4, width: 112, height: 18)
        var y: CGFloat = 25
        if !modelLabel.isHidden {
            modelLabel.frame = NSRect(x: 0, y: y, width: width, height: 15)
            y += 18
        }
        if !promptLabel.isHidden {
            promptLabel.frame = NSRect(x: 0, y: y, width: width, height: 15)
            y += 18
        }
        if !sessionLabel.isHidden {
            sessionLabel.frame = NSRect(x: 0, y: y, width: width, height: 15)
            y += 18
        }
        separator.frame = NSRect(x: 0, y: max(0, frame.height - 2), width: width, height: 1)
    }
}

struct LiveGroup {
    let project: String
    let rows: [LiveSnapshot]
    let total: Int
}

struct GroupViews {
    let header: GroupHeaderView?
    let rows: [SessionRowView]
    let project: String
    let total: Int
}

final class HUDController: NSObject, NSApplicationDelegate {
    let stateStore: StateStore
    let configStore: HUDConfigStore
    let snapshotPath: String?
    let widthOverride: CGFloat?
    var windowWidth: CGFloat = 420
    let cardX: CGFloat = 6
    let cardTop: CGFloat = 6
    let cardBottom: CGFloat = 6
    var cardWidth: CGFloat { max(60, windowWidth - 12) }
    let headerHeight: CGFloat = 38
    let groupHeaderHeight: CGFloat = 24
    let maxVisibleSessions = 5
    let originKeyX = "CodexMeterHUD.originX"
    let originKeyY = "CodexMeterHUD.originY"
    let widthKey = "CodexMeterHUD.width"

    var window: NSPanel!
    var dragView: DragView!
    var cardView: CardView!
    var titleLabel: NSTextField!
    var countLabel: NSTextField!
    var gearButton: HUDActionButton!
    var pinButton: HUDActionButton!
    var closeButton: HUDActionButton!
    var leftEdgeView: ResizeEdgeView!
    var rightEdgeView: ResizeEdgeView!
    var emptyTitleLabel: NSTextField!
    var emptySubLabel: NSTextField!
    var overflowLabel: NSTextField!
    var groupViews: [GroupViews] = []
    var lastLayoutSignature = ""
    var currentHeight: CGFloat = 120
    var pinned = true

    init(
        stateStore: StateStore,
        configStore: HUDConfigStore,
        snapshotPath: String?,
        widthOverride: CGFloat?
    ) {
        self.stateStore = stateStore
        self.configStore = configStore
        self.snapshotPath = snapshotPath
        self.widthOverride = widthOverride
        super.init()
    }

    func clampWidth(_ value: CGFloat) -> CGFloat {
        let screenWidth = (NSScreen.main ?? NSScreen.screens.first)?.visibleFrame.width ?? 1440
        return min(max(value, 320), min(1800, max(360, screenWidth - 32)))
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let defaults = UserDefaults.standard
        let widthVersionKey = "CodexMeterHUD.widthVersion"
        let savedVersion = (defaults.object(forKey: widthVersionKey) as? Int) ?? 1
        if let widthOverride {
            windowWidth = clampWidth(widthOverride)
        } else if let saved = defaults.object(forKey: widthKey) as? Double {
            var resolved = CGFloat(saved)
            if savedVersion < 2 && resolved <= 460 {
                resolved = 400
                defaults.set(Double(resolved), forKey: widthKey)
            }
            windowWidth = clampWidth(resolved)
        }
        if savedVersion < 2 { defaults.set(2, forKey: widthVersionKey) }
        buildWindow()
        restorePosition()
        refresh()
        if let snapshotPath {
            window.displayIfNeeded()
            dragView.layoutSubtreeIfNeeded()
            dragView.displayIfNeeded()
            writeSnapshot(to: snapshotPath)
            NSApp.terminate(nil)
            return
        }
        window.orderFrontRegardless()
        let timer = Timer(timeInterval: 0.4, repeats: true) { [weak self] _ in
            self?.refresh()
        }
        RunLoop.main.add(timer, forMode: .common)
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(windowDidMove(_:)),
            name: NSWindow.didMoveNotification,
            object: window
        )
    }

    func buildWindow() {
        let panel = NSPanel(
            contentRect: NSRect(x: 0, y: 0, width: windowWidth, height: currentHeight),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]
        panel.hidesOnDeactivate = false
        panel.isFloatingPanel = true
        panel.becomesKeyOnlyIfNeeded = true
        panel.isReleasedWhenClosed = false
        window = panel

        dragView = DragView(frame: NSRect(x: 0, y: 0, width: windowWidth, height: currentHeight))
        panel.contentView = dragView

        cardView = CardView(
            frame: NSRect(x: cardX, y: cardTop, width: cardWidth, height: currentHeight - 12),
            corner: 18
        )
        dragView.addSubview(cardView)

        let primary = NSColor(srgbRed: 0.10, green: 0.11, blue: 0.13, alpha: 1)
        let secondary = NSColor(srgbRed: 0.42, green: 0.44, blue: 0.48, alpha: 1)
        titleLabel = makeLabel(
            "Codex Meter",
            font: NSFont.systemFont(ofSize: 14, weight: .semibold),
            color: primary
        )
        cardView.addSubview(titleLabel)
        countLabel = makeLabel(
            "idle",
            font: NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .medium),
            color: secondary,
            alignment: .right
        )
        cardView.addSubview(countLabel)

        gearButton = makeHeaderButton(
            symbol: "gearshape.fill",
            title: "",
            action: #selector(showSettingsMenu(_:)),
            tooltip: "选择显示字段"
        )
        cardView.addSubview(gearButton)
        pinButton = makeHeaderButton(
            symbol: "pin.fill",
            title: "",
            action: #selector(togglePin),
            tooltip: "切换置顶"
        )
        cardView.addSubview(pinButton)
        closeButton = makeHeaderButton(
            symbol: nil,
            title: "×",
            action: #selector(closeHUD),
            tooltip: "退出悬浮窗（下次对话会自动重启）"
        )
        closeButton.font = NSFont.systemFont(ofSize: 15, weight: .regular)
        cardView.addSubview(closeButton)

        leftEdgeView = ResizeEdgeView(frame: .zero, leftEdge: true, drawsGrip: false)
        rightEdgeView = ResizeEdgeView(frame: .zero, leftEdge: false, drawsGrip: true)
        for edge in [leftEdgeView!, rightEdgeView!] {
            edge.onResize = { [weak self] proposedWidth, anchorX, leftEdge in
                self?.applyResize(proposedWidth: proposedWidth, anchorX: anchorX, leftEdge: leftEdge)
            }
            dragView.addSubview(edge)
        }
        dragView.interactiveViews = [
            leftEdgeView,
            rightEdgeView,
            gearButton,
            pinButton,
            closeButton,
        ]
        updateInteractiveViews()

        emptyTitleLabel = makeLabel(
            "没有活跃会话",
            font: NSFont.systemFont(ofSize: 13.5, weight: .semibold),
            color: primary
        )
        cardView.addSubview(emptyTitleLabel)
        emptySubLabel = makeLabel(
            "等待 Codex 开始工作…",
            font: NSFont.systemFont(ofSize: 11, weight: .regular),
            color: secondary
        )
        cardView.addSubview(emptySubLabel)
        overflowLabel = makeLabel(
            "",
            font: NSFont.systemFont(ofSize: 11, weight: .regular),
            color: secondary
        )
        overflowLabel.isHidden = true
        cardView.addSubview(overflowLabel)
        layoutWindow(height: currentHeight)
    }

    func makeHeaderButton(
        symbol: String?,
        title: String,
        action: Selector,
        tooltip: String
    ) -> HUDActionButton {
        let button = HUDActionButton(title: title, target: self, action: action)
        button.isBordered = false
        button.imageScaling = .scaleProportionallyDown
        if let symbol {
            button.imagePosition = .imageOnly
            button.image = NSImage(systemSymbolName: symbol, accessibilityDescription: tooltip)
        } else {
            button.imagePosition = .noImage
        }
        button.contentTintColor = NSColor(srgbRed: 0.42, green: 0.44, blue: 0.48, alpha: 1)
        button.toolTip = tooltip
        return button
    }

    func restorePosition() {
        let defaults = UserDefaults.standard
        if defaults.object(forKey: originKeyX) != nil,
           defaults.object(forKey: originKeyY) != nil {
            let origin = NSPoint(
                x: defaults.double(forKey: originKeyX),
                y: defaults.double(forKey: originKeyY)
            )
            let frame = NSRect(origin: origin, size: window.frame.size)
            if NSScreen.screens.contains(where: {
                $0.visibleFrame.intersects(frame.insetBy(dx: -8, dy: -8))
            }) {
                window.setFrameOrigin(origin)
                return
            }
        }
        if let screen = NSScreen.main ?? NSScreen.screens.first {
            let visible = screen.visibleFrame
            window.setFrameOrigin(
                NSPoint(x: visible.maxX - windowWidth - 16, y: visible.minY + 20)
            )
        }
    }

    @objc func windowDidMove(_ notification: Notification) {
        guard window != nil else { return }
        let defaults = UserDefaults.standard
        defaults.set(window.frame.origin.x, forKey: originKeyX)
        defaults.set(window.frame.origin.y, forKey: originKeyY)
    }

    @objc func togglePin() {
        pinned.toggle()
        window.level = pinned ? .floating : .normal
        pinButton.image = NSImage(
            systemSymbolName: pinned ? "pin.fill" : "pin.slash",
            accessibilityDescription: pinned ? "已置顶" : "未置顶"
        )
        pinButton.contentTintColor = pinned
            ? NSColor(srgbRed: 0.08, green: 0.58, blue: 0.31, alpha: 1)
            : NSColor(srgbRed: 0.42, green: 0.44, blue: 0.48, alpha: 1)
    }

    @objc func closeHUD() {
        NSApp.terminate(nil)
    }

    @objc func showSettingsMenu(_ sender: NSButton) {
        let menu = NSMenu()
        for (key, title) in FIELD_LABELS {
            let item = NSMenuItem(title: title, action: #selector(toggleField(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = key
            item.state = configStore.fields.contains(key) ? .on : .off
            menu.addItem(item)
        }
        menu.popUp(
            positioning: nil,
            at: NSPoint(x: 0, y: sender.bounds.height + 4),
            in: sender
        )
    }

    @objc func toggleField(_ sender: NSMenuItem) {
        guard let key = sender.representedObject as? String else { return }
        if configStore.fields.contains(key) {
            configStore.fields.remove(key)
        } else {
            configStore.fields.insert(key)
        }
        configStore.save()
        lastLayoutSignature = ""
        refresh()
    }

    func applyResize(proposedWidth: CGFloat, anchorX: CGFloat, leftEdge: Bool) {
        let newWidth = clampWidth(proposedWidth)
        var originX = leftEdge ? anchorX - newWidth : anchorX
        if let screen = window.screen ?? NSScreen.main ?? NSScreen.screens.first {
            let visible = screen.visibleFrame
            let minX = visible.minX + 8
            let maxX = visible.maxX - 8
            if originX + newWidth > maxX { originX = maxX - newWidth }
            if originX < minX { originX = minX }
        }
        windowWidth = newWidth
        UserDefaults.standard.set(Double(newWidth), forKey: widthKey)
        var frame = window.frame
        frame.origin.x = originX
        frame.size.width = newWidth
        window.setFrame(frame, display: true)
        windowDidMove(Notification(name: NSWindow.didMoveNotification))
        refresh()
    }

    func makeGroups(_ active: [LiveSnapshot], fields: Set<String>) -> (groups: [LiveGroup], overflow: Int, projectCount: Int) {
        let showProject = fields.contains("project")
        var order: [String] = []
        var buckets: [String: [LiveSnapshot]] = [:]
        if showProject {
            for snapshot in active {
                let rawProject = (snapshot.project_name ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                let key = rawProject.isEmpty ? "未命名项目" : rawProject
                if buckets[key] == nil {
                    order.append(key)
                    buckets[key] = []
                }
                buckets[key]!.append(snapshot)
            }
        } else if !active.isEmpty {
            order = [""]
            buckets[""] = active
        }
        var remaining = maxVisibleSessions
        var groups: [LiveGroup] = []
        var visibleCount = 0
        for key in order {
            if remaining <= 0 { break }
            let all = buckets[key] ?? []
            let visible = Array(all.prefix(remaining))
            groups.append(LiveGroup(project: key, rows: visible, total: all.count))
            visibleCount += visible.count
            remaining -= visible.count
        }
        return (groups, max(0, active.count - visibleCount), order.count)
    }

    func desiredHeight(groups: [LiveGroup], fields: Set<String>, overflow: Int) -> CGFloat {
        if groups.isEmpty { return 120 }
        let rowHeight = SessionRowView.rowHeight(fields: fields)
        var contentHeight = headerHeight
        for group in groups {
            if fields.contains("project") { contentHeight += groupHeaderHeight }
            contentHeight += CGFloat(group.rows.count) * rowHeight
        }
        if overflow > 0 { contentHeight += 20 }
        contentHeight += 8
        return max(120, contentHeight + cardTop + cardBottom)
    }

    func rebuildGroupViews(_ groups: [LiveGroup], fields: Set<String>) {
        for bundle in groupViews {
            bundle.header?.removeFromSuperview()
            for row in bundle.rows { row.removeFromSuperview() }
        }
        groupViews = []
        let rowHeight = SessionRowView.rowHeight(fields: fields)
        let innerWidth = max(60, cardWidth - 32)
        for group in groups {
            var header: GroupHeaderView? = nil
            if fields.contains("project") {
                let view = GroupHeaderView(frame: NSRect(x: 16, y: 0, width: innerWidth, height: groupHeaderHeight))
                cardView.addSubview(view)
                header = view
            }
            var rows: [SessionRowView] = []
            for _ in group.rows {
                let row = SessionRowView(frame: NSRect(x: 16, y: 0, width: innerWidth, height: rowHeight))
                row.onOpen = { [weak self] sessionId in
                    self?.openSession(sessionId)
                }
                cardView.addSubview(row)
                rows.append(row)
            }
            groupViews.append(GroupViews(header: header, rows: rows, project: group.project, total: group.total))
        }
        updateInteractiveViews()
    }

    func updateInteractiveViews() {
        var views: [NSView] = []
        for bundle in groupViews {
            views.append(contentsOf: bundle.rows)
        }
        views.append(contentsOf: [
            leftEdgeView,
            rightEdgeView,
            gearButton,
            pinButton,
            closeButton,
        ])
        dragView.interactiveViews = views
    }

    func openSession(_ sessionId: String) {
        let encoded = sessionId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? sessionId
        guard let url = URL(string: "codex://threads/\(encoded)") else { return }
        NSWorkspace.shared.open(url)
    }

    func layoutContent() {
        let innerWidth = max(60, cardWidth - 32)
        let fields = configStore.fields
        let rowHeight = SessionRowView.rowHeight(fields: fields)
        var y = headerHeight
        for bundle in groupViews {
            if let header = bundle.header {
                header.frame = NSRect(x: 16, y: y, width: innerWidth, height: groupHeaderHeight)
                y += groupHeaderHeight
            }
            for row in bundle.rows {
                row.frame = NSRect(x: 16, y: y, width: innerWidth, height: rowHeight)
                y += rowHeight
            }
        }
        if !overflowLabel.isHidden {
            overflowLabel.frame = NSRect(x: 16, y: y, width: innerWidth, height: 20)
        }
    }

    func layoutWindow(height: CGFloat) {
        currentHeight = height
        var frame = NSRect(
            x: window.frame.origin.x,
            y: window.frame.origin.y,
            width: windowWidth,
            height: height
        )
        if let screen = window.screen ?? NSScreen.main ?? NSScreen.screens.first {
            let visible = screen.visibleFrame
            if frame.maxY > visible.maxY {
                frame.origin.y = max(visible.minY, visible.maxY - height)
            }
            if frame.minX < visible.minX {
                frame.origin.x = visible.minX
            }
            if frame.maxX > visible.maxX {
                frame.origin.x = visible.maxX - windowWidth
            }
        }
        if abs(window.frame.origin.x - frame.origin.x) > 0.5
            || abs(window.frame.origin.y - frame.origin.y) > 0.5
            || abs(window.frame.width - windowWidth) > 0.5
            || abs(window.frame.height - height) > 0.5 {
            window.setFrame(frame, display: true)
        }
        dragView.frame = NSRect(x: 0, y: 0, width: windowWidth, height: height)
        let cardHeight = height - cardTop - cardBottom
        cardView.frame = NSRect(x: cardX, y: cardTop, width: cardWidth, height: cardHeight)
        titleLabel.frame = NSRect(x: 18, y: 10, width: 145, height: 18)
        countLabel.frame = NSRect(x: 168, y: 10, width: max(0, cardWidth - 168 - 86), height: 18)
        gearButton.frame = NSRect(x: cardWidth - 80, y: 6, width: 22, height: 22)
        pinButton.frame = NSRect(x: cardWidth - 55, y: 7, width: 22, height: 22)
        closeButton.frame = NSRect(x: cardWidth - 30, y: 5, width: 22, height: 24)
        leftEdgeView.frame = NSRect(x: 0, y: cardTop, width: 8, height: cardHeight)
        rightEdgeView.frame = NSRect(x: windowWidth - 11, y: cardTop, width: 11, height: cardHeight)
        emptyTitleLabel.frame = NSRect(x: 18, y: 34, width: cardWidth - 36, height: 19)
        emptySubLabel.frame = NSRect(x: 18, y: 55, width: cardWidth - 36, height: 16)
        layoutContent()
    }

    func refresh() {
        let now = Date().timeIntervalSince1970
        configStore.reload()
        let fields = configStore.fields
        let active = stateStore.loadActive(now: now)
        let (groups, overflow, projectCount) = makeGroups(active, fields: fields)
        let height = desiredHeight(groups: groups, fields: fields, overflow: overflow)
        let signatureParts: [String] = [
            fields.sorted().joined(separator: ","),
            groups.map { group in
                "\(group.project)|\(group.total)|" + group.rows.map { $0.session_id ?? "" }.joined(separator: ",")
            }.joined(separator: ";"),
            "overflow:\(overflow)",
        ]
        let signature = signatureParts.joined(separator: "||")
        if signature != lastLayoutSignature {
            rebuildGroupViews(groups, fields: fields)
            lastLayoutSignature = signature
        }
        let innerWidth = max(60, cardWidth - 32)
        for (index, bundle) in groupViews.enumerated() where index < groups.count {
            let group = groups[index]
            if let header = bundle.header {
                header.configure(project: group.project, count: group.total, width: innerWidth)
            }
            for (rowIndex, row) in bundle.rows.enumerated() where rowIndex < group.rows.count {
                row.configure(
                    snapshot: group.rows[rowIndex],
                    now: now,
                    width: innerWidth,
                    fields: fields
                )
            }
        }
        if active.isEmpty {
            countLabel.stringValue = "idle"
            emptyTitleLabel.isHidden = false
            emptySubLabel.isHidden = false
            overflowLabel.isHidden = true
        } else {
            let full = fields.contains("project")
                ? "\(projectCount) 个项目 · \(active.count) 个活跃会话"
                : "\(active.count) 个活跃会话"
            countLabel.stringValue = cardWidth >= 440 ? full : "\(active.count) 活跃"
            emptyTitleLabel.isHidden = true
            emptySubLabel.isHidden = true
            if overflow > 0 {
                overflowLabel.stringValue = "还有 \(overflow) 个活跃会话"
                overflowLabel.isHidden = false
            } else {
                overflowLabel.isHidden = true
            }
        }
        layoutWindow(height: height)
    }

    func writeSnapshot(to path: String) {
        let view = window.contentView!
        guard let rep = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { return }
        view.cacheDisplay(in: view.bounds, to: rep)
        guard let data = rep.representation(using: .png, properties: [:]) else { return }
        try? data.write(to: URL(fileURLWithPath: path))
    }
}

@main
struct CodexMeterHUDMain {
    static func main() {
        var stateDir = URL(fileURLWithPath: NSHomeDirectory())
            .appendingPathComponent(".codex/request-meter/live")
        let env = ProcessInfo.processInfo.environment
        let configHome = env["XDG_CONFIG_HOME"].flatMap { $0.isEmpty ? nil : $0 }
            ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent(".config").path
        var configURL = URL(fileURLWithPath: configHome)
            .appendingPathComponent("codex-request-meter/hud.json")
        var snapshotPath: String?
        var widthOverride: CGFloat?
        let args = CommandLine.arguments
        if let index = args.firstIndex(of: "--state-dir"), index + 1 < args.count {
            stateDir = URL(fileURLWithPath: (args[index + 1] as NSString).expandingTildeInPath)
        }
        if let index = args.firstIndex(of: "--config"), index + 1 < args.count {
            configURL = URL(fileURLWithPath: (args[index + 1] as NSString).expandingTildeInPath)
        }
        if let index = args.firstIndex(of: "--snapshot"), index + 1 < args.count {
            snapshotPath = (args[index + 1] as NSString).expandingTildeInPath
        }
        if let index = args.firstIndex(of: "--width"), index + 1 < args.count {
            widthOverride = CGFloat(Double(args[index + 1]) ?? 720)
        }

        if snapshotPath == nil {
            let lockPath = stateDir.deletingLastPathComponent().appendingPathComponent(".hud.lock").path
            try? FileManager.default.createDirectory(
                atPath: stateDir.deletingLastPathComponent().path,
                withIntermediateDirectories: true
            )
            let lockFD = open(lockPath, O_CREAT | O_RDWR, 0o644)
            if lockFD >= 0 && flock(lockFD, LOCK_EX | LOCK_NB) != 0 {
                exit(0)
            }
        }

        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let controller = HUDController(
            stateStore: StateStore(directory: stateDir),
            configStore: HUDConfigStore(url: configURL),
            snapshotPath: snapshotPath,
            widthOverride: widthOverride
        )
        app.delegate = controller
        app.run()
    }
}
