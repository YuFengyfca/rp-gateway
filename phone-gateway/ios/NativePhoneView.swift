#if os(iOS)
import SwiftUI
import UIKit

private struct PhoneGlass<S: Shape>: ViewModifier {
    let shape: S
    var tint: Color?
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency
    @ViewBuilder func body(content: Content) -> some View {
        if reduceTransparency {
            content.background(tint ?? Color(.secondarySystemBackground), in: shape)
        } else if #available(iOS 26.0, *) {
            if let tint { content.glassEffect(.regular.tint(tint).interactive(), in: shape) }
            else { content.glassEffect(.regular.interactive(), in: shape) }
        } else {
            content.background(.ultraThinMaterial, in: shape)
                .overlay(shape.stroke(Color.primary.opacity(0.08), lineWidth: 0.5))
        }
    }
}

private struct DialKey: View {
    let symbol: String
    let letters: String
    let size: CGFloat
    let action: () -> Void
    var hold: (() -> Void)?
    @GestureState private var pressed = false
    @Environment(\.isEnabled) private var enabled
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    var body: some View {
        VStack(spacing: 0) {
            Text(symbol).font(.system(size: size * 0.48, weight: .regular))
            if !letters.isEmpty { Text(letters).font(.system(size: size * 0.13, weight: .semibold)).tracking(2) }
        }
        .frame(width: size, height: size).contentShape(Circle())
        .modifier(PhoneGlass(shape: Circle()))
        .scaleEffect(pressed && !reduceMotion ? 0.96 : 1)
        .animation(reduceMotion ? nil : .spring(response: 0.58, dampingFraction: 0.86), value: pressed)
        .gesture(LongPressGesture(minimumDuration: 0.45).exclusively(before: TapGesture())
            .updating($pressed) { _, value, _ in value = true }
            .onEnded { result in
                guard enabled else { return }
                switch result { case .first: (hold ?? action)(); case .second: action() }
            })
        .accessibilityAddTraits(.isButton).accessibilityLabel(symbol)
        .accessibilityAction { if enabled { action() } }
    }
}

private let dialKeys: [(String, String)] = [
    ("1", ""), ("2", "ABC"), ("3", "DEF"), ("4", "GHI"), ("5", "JKL"), ("6", "MNO"),
    ("7", "PQRS"), ("8", "TUV"), ("9", "WXYZ"), ("*", ""), ("0", "+"), ("#", "")
]

struct NativePhoneView: View {
    @ObservedObject var phone: NativePhoneModel
    let settings: GatewaySettings
    let configured: Bool
    let showSettings: () -> Void

    private func append(_ value: String) {
        guard phone.number.count < 24 else { return }
        if value == "+", !phone.number.isEmpty { return }
        phone.number += value
    }
    private func paste(_ values: [String]) {
        guard let first = values.first else { return }
        phone.number = String(first.filter { "+0123456789*#".contains($0) }.prefix(24))
    }
    var body: some View {
        GeometryReader { geometry in
            let key = max(44, min(76, min((geometry.size.width - 100) / 3, (geometry.size.height - 150) / 5)))
            VStack(spacing: 12) {
                HStack(spacing: 8) {
                    ForEach([NativeGatewayDestination.SIMSlot.one, .two], id: \.rawValue) { slot in
                        Button { phone.simSlot = slot } label: {
                            Image(systemName: "simcard").overlay(Text("\(slot.rawValue)").font(.caption2.bold()).offset(y: 2))
                                .font(.title2).frame(width: 48, height: 40)
                                .foregroundStyle(phone.simSlot == slot ? Color.accentColor : Color.secondary)
                                .modifier(PhoneGlass(shape: Capsule()))
                        }.buttonStyle(.plain).accessibilityLabel("SIM \(slot.rawValue)")
                    }
                    Spacer()
                    if !phone.connected {
                        Button(phone.phase == .connecting ? "正在连接" : "连接电话") {
                            if configured { phone.connect(settings: settings) } else { showSettings() }
                        }
                        .padding(.horizontal, 14).frame(height: 40)
                        .modifier(PhoneGlass(shape: Capsule()))
                        .disabled(phone.phase == .connecting || phone.phase == .closing || phone.cleanupFailed)
                    }
                }
                Spacer(minLength: 0)
                HStack(spacing: 12) {
                    Text(phone.number).font(.system(size: 33, weight: .regular)).lineLimit(1).minimumScaleFactor(0.5)
                        .frame(maxWidth: .infinity, minHeight: 48)
                        .contextMenu {
                            Button { UIPasteboard.general.string = phone.number } label: { Label("复制", systemImage: "doc.on.doc") }
                                .disabled(phone.number.isEmpty)
                            PasteButton(payloadType: String.self, onPaste: paste)
                        }
                    PasteButton(payloadType: String.self, onPaste: paste)
                        .labelStyle(.iconOnly).buttonBorderShape(.circle)
                }
                .padding(.horizontal, 24)
                VStack(spacing: 12) {
                    ForEach(0..<4) { row in
                        HStack(spacing: 24) {
                            ForEach(0..<3) { column in
                                let digit = dialKeys[row * 3 + column]
                                DialKey(symbol: digit.0, letters: digit.1, size: key,
                                        action: { append(digit.0) },
                                        hold: digit.0 == "0" ? { append("+") } : nil)
                            }
                        }
                    }
                    HStack(spacing: 24) {
                        Color.clear.frame(width: key, height: key)
                        Button { Task { await phone.dial() } } label: {
                            Image(systemName: "phone.fill").font(.system(size: key * 0.4))
                                .foregroundStyle(.white).frame(width: key, height: key)
                                .modifier(PhoneGlass(shape: Circle(), tint: .green))
                        }.buttonStyle(.plain).disabled(!phone.canDial || phone.number.isEmpty)
                            .accessibilityLabel("拨号")
                        Image(systemName: "delete.left.fill").font(.system(size: 27)).foregroundStyle(.secondary)
                            .frame(width: key, height: key).contentShape(Rectangle())
                            .gesture(LongPressGesture(minimumDuration: 0.45).exclusively(before: TapGesture())
                                .onEnded { result in
                                    switch result {
                                    case .first: phone.number = ""
                                    case .second: if !phone.number.isEmpty { phone.number.removeLast() }
                                    }
                                })
                            .accessibilityAddTraits(.isButton).accessibilityLabel("删除")
                            .accessibilityAction { if !phone.number.isEmpty { phone.number.removeLast() } }
                    }
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 20).padding(.bottom, 8)
        }
        .navigationTitle("电话")
        .toolbar {
            ToolbarItem(placement: .navigationBarTrailing) {
                Menu {
                    Picker("设备", selection: $phone.device) {
                        Text("TYYH").tag(NativeGatewayDestination.Device.original)
                        Text("MI").tag(NativeGatewayDestination.Device.xiaomi)
                    }
                    Button(action: showSettings) { Label("设置", systemImage: "gearshape") }
                    if phone.connected {
                        if !phone.registered {
                            Button {
                                Task { await phone.disconnect(); phone.connect(settings: settings) }
                            } label: { Label("重新连接", systemImage: "arrow.clockwise") }.disabled(phone.callID != nil)
                        }
                        Button(role: .destructive) {
                            Task { await phone.disconnect() }
                        } label: { Label("断开连接", systemImage: "phone.down") }.disabled(phone.callID != nil)
                    }
                } label: {
                    Image(systemName: "person.crop.circle").font(.title2).frame(width: 44, height: 44)
                }.accessibilityLabel("设备与设置")
            }
        }
    }
}

struct NativeCallScreen: View {
    @ObservedObject var phone: NativePhoneModel
    @State private var showKeypad = false
    @Environment(\.accessibilityReduceMotion) private var reduceMotion

    private func control(_ title: String, _ symbol: String, selected: Bool = false,
                         enabled: Bool = true, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            VStack(spacing: 8) {
                Image(systemName: symbol).font(.system(size: 26))
                    .frame(width: 70, height: 70)
                    .modifier(PhoneGlass(shape: Circle(), tint: selected ? Color.accentColor.opacity(0.25) : nil))
                Text(title).font(.callout)
            }.frame(width: 90)
        }.buttonStyle(.plain).disabled(!enabled).accessibilityLabel(title)
    }

    var body: some View {
        GeometryReader { geometry in
            VStack(spacing: 20) {
                Spacer(minLength: 16)
                VStack(spacing: 10) {
                    Text(phone.caller).font(.system(size: 34, weight: .semibold))
                        .lineLimit(1).minimumScaleFactor(0.55)
                    if !phone.source.isEmpty { Text(phone.source).font(.subheadline).foregroundStyle(.secondary) }
                    TimelineView(.periodic(from: .now, by: 1)) { _ in
                        Text(phone.callStatus).monospacedDigit().foregroundStyle(.secondary)
                    }
                }.padding(.horizontal, 20)
                Spacer(minLength: 16)
                if showKeypad {
                    let key = min(70, (geometry.size.height - 250) / 4.7)
                    VStack(spacing: 10) {
                        ForEach(0..<4) { row in
                            HStack(spacing: 24) {
                                ForEach(0..<3) { column in
                                    let digit = dialKeys[row * 3 + column]
                                    DialKey(symbol: digit.0, letters: digit.1, size: max(44, key)) {
                                        Task { await phone.perform(.digit(Character(digit.0))) }
                                    }.disabled(phone.snapshot?.phase != .active || phone.commandPending)
                                }
                            }
                        }
                    }
                    Button("隐藏键盘") { withAnimation { showKeypad = false } }
                } else if phone.snapshot?.phase != .incoming {
                    HStack(spacing: 12) {
                        control("静音", "mic.slash.fill", selected: phone.snapshot?.muted == true,
                                enabled: phone.snapshot?.phase == .active && !phone.commandPending) {
                            Task { await phone.perform(.mute) }
                        }
                        control("键盘", "circle.grid.3x3.fill", enabled: phone.snapshot?.phase == .active) {
                            withAnimation { showKeypad = true }
                        }
                        control("免提", "speaker.wave.3.fill", selected: phone.output == .speaker,
                                enabled: phone.output != .unknown && !phone.ending) { phone.toggleSpeaker() }
                    }
                }
                Spacer(minLength: 16)
                HStack(spacing: 80) {
                    Button { Task { await phone.perform(.end) } } label: {
                        Image(systemName: "phone.down.fill").font(.system(size: 30)).foregroundStyle(.white)
                            .frame(width: 76, height: 76).modifier(PhoneGlass(shape: Circle(), tint: .red))
                    }.buttonStyle(.plain).disabled(phone.ending).accessibilityLabel("挂断")
                    if phone.snapshot?.phase == .incoming {
                        Button { Task { await phone.perform(.answer) } } label: {
                            Image(systemName: "phone.fill").font(.system(size: 30)).foregroundStyle(.white)
                                .frame(width: 76, height: 76).modifier(PhoneGlass(shape: Circle(), tint: .green))
                        }.buttonStyle(.plain).disabled(phone.commandPending).accessibilityLabel("接听")
                    }
                }
                Spacer(minLength: 20)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(Color(.systemBackground))
            .animation(reduceMotion ? nil : .spring(response: 0.6, dampingFraction: 0.9), value: showKeypad)
        }
        .interactiveDismissDisabled()
        .alert("电话", isPresented: Binding(get: { phone.errorMessage != nil }, set: { if !$0 { phone.errorMessage = nil } })) {
            Button("好") { phone.errorMessage = nil }
        } message: { Text(phone.errorMessage ?? "") }
    }
}
#endif
