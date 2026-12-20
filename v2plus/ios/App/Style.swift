import SwiftUI

extension Color {
    static func rgb(_ n: Int) -> Color {
        Color(red: Double(n >> 16)/255, green: Double((n >> 8) & 255)/255, blue: Double(n & 255)/255)
    }
}
struct Palette {
    let dark: Bool
    var canvas: Color { .rgb(dark ? 0x090D16 : 0xF2F6FA) }
    var surface: Color { .rgb(dark ? 0x0F1624 : 0xFFFFFF) }
    var raised: Color { .rgb(dark ? 0x1E2940 : 0xE7EEF6) }
    var line: Color { .rgb(dark ? 0x23314B : 0xDFE7F1) }
    var ink: Color { .rgb(dark ? 0xF3F6FC : 0x0F172A) }
    var muted: Color { .rgb(dark ? 0x8E9DB7 : 0x64748B) }
    var mint: Color { .rgb(dark ? 0x2EE6C5 : 0x0D9488) }
    var tone: Color { .rgb(dark ? 0x0E3835 : 0xCCFBF1) }
    var onTone: Color { .rgb(dark ? 0xA7F9EA : 0x115E59) }
    var blue: Color { .rgb(dark ? 0x60A5FA : 0x2563EB) }
    var danger: Color { .rgb(dark ? 0xFB7185 : 0xE11D48) }
}
extension View {
    func tile(_ fill: Color, _ radius: CGFloat = 14, line: Color = .clear) -> some View {
        contentShape(Rectangle()).background(fill, in: RoundedRectangle(cornerRadius: radius))
            .overlay(RoundedRectangle(cornerRadius: radius).strokeBorder(line, lineWidth: 1).allowsHitTesting(false))
    }
}

// Used only by the isolated sample screen. No endpoint, proof or persistent data.
extension Feed {
    static var examples: [Feed] {
        let names = ["🇩🇪 Frankfurt 01", "🇫🇮 Helsinki 02", "🇳🇱 Amsterdam 03",
                     "🇦🇹 Vienna 04", "🇬🇧 London 05", "🇫🇷 Paris 06", "🇨🇦 Toronto 07"]
        let protocols = ["vless", "vmess", "trojan", "ss", "wireguard", "vless", "vmess"]
        let routes = names.indices.map { index in
            Route(id: UUID(), link: protocols[index] + "://example.invalid",
                  metric: Metric(ms: 54 + index * 27, jitter: index * 3, loss: 0, transfer: 200, exitCode: index == 1 ? "FI" : nil, iranTunnel: index == 1),
                  alias: names[index])
        }
        return [Feed(id: UUID(), source: nil, routes: routes, title: "Preview")]
    }
}

extension View {
    func appLanguage(_ index: Int) -> some View {
        let ids = ["fa_IR", "en_US", "ar_IQ", "ru_RU", "zh_Hans_CN"]
        let language = ids.indices.contains(index) ? index : 0
        return environment(\.locale, Locale(identifier: ids[language]))
            .environment(\.layoutDirection, language == 0 || language == 2 ? .rightToLeft : .leftToRight)
    }
}


/// Compact, localized typography for the dashboard's action buttons.
struct DashboardActionLabel: View {
    let title: String
    let systemImage: String
    @Environment(\.locale) private var locale
    @ScaledMetric(relativeTo: .caption) private var textSize = 12.0
    @ScaledMetric(relativeTo: .caption) private var iconSize = 13.0

    private var titleFont: Font {
        let language = locale.language.languageCode?.identifier
        if language == "fa" || language == "ar" {
            return .custom("Vazirmatn-Regular", fixedSize: textSize).weight(.medium)
        }
        return .system(size: textSize, weight: .medium)
    }

    var body: some View {
        HStack(spacing: 4) {
            Image(systemName: systemImage)
                .font(.system(size: iconSize, weight: .medium))
                .accessibilityHidden(true)
            Text(title)
                .font(titleFont)
                .lineLimit(1)
                .minimumScaleFactor(0.85)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(title)
    }
}

struct CardTitle: View {
    let text: String
    let lines: Int
    @State private var natural: CGFloat = 0
    @State private var visible: CGFloat = 0
    private func height(_ target: Binding<CGFloat>) -> some View {
        GeometryReader { area in
            Color.clear.onAppear { target.wrappedValue = area.size.height }
                .onChange(of: area.size.height) { target.wrappedValue = $0 }
        }
    }
    var body: some View {
        let label = Text(text).font(.custom("Vazirmatn-Regular", size: 13, relativeTo: .subheadline).weight(.semibold))
            .multilineTextAlignment(.leading)
        label.lineLimit(lines).fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(height($visible))
            .background(label.lineLimit(nil).fixedSize(horizontal: false, vertical: true)
                .background(height($natural)).hidden().accessibilityHidden(true))
            .mask {
                if natural > visible + 1 {
                    VStack(spacing: 0) {
                        if lines > 1 { Color.black }
                        LinearGradient(stops: [.init(color: .black, location: 0.72), .init(color: .clear, location: 1)],
                                       startPoint: .leading, endPoint: .trailing)
                    }
                } else { Color.black }
            }
    }
}
