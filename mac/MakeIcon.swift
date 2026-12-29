// Рисует значок программы. Запускается из build.sh: MakeIcon <папка .iconset>
import AppKit

func draw(_ size: CGFloat) {
    let unit = size / 1024
    func rect(_ x: CGFloat, _ y: CGFloat, _ w: CGFloat, _ h: CGFloat) -> NSRect {
        NSRect(x: x * unit, y: y * unit, width: w * unit, height: h * unit)
    }
    func point(_ x: CGFloat, _ y: CGFloat) -> NSPoint { NSPoint(x: x * unit, y: y * unit) }

    let tile = NSBezierPath(roundedRect: rect(100, 100, 824, 824), xRadius: 185 * unit, yRadius: 185 * unit)
    NSGradient(starting: NSColor(srgbRed: 0.16, green: 0.20, blue: 0.27, alpha: 1),
               ending: NSColor(srgbRed: 0.07, green: 0.09, blue: 0.13, alpha: 1))!.draw(in: tile, angle: -90)

    // Знак питания: разорванное сверху кольцо и черта.
    let ring = NSBezierPath()
    ring.appendArc(withCenter: point(512, 490), radius: 205 * unit, startAngle: 125, endAngle: 55)
    let bar = NSBezierPath()
    bar.move(to: point(512, 520))
    bar.line(to: point(512, 740))
    NSColor(srgbRed: 0.24, green: 0.80, blue: 0.47, alpha: 1).setStroke()
    for path in [ring, bar] {
        path.lineWidth = 78 * unit
        path.lineCapStyle = .round
        path.stroke()
    }
}

let folder = URL(fileURLWithPath: CommandLine.arguments[1])
try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
for points in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let pixels = points * scale
        let bitmap = NSBitmapImageRep(
            bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels, bitsPerSample: 8, samplesPerPixel: 4,
            hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
        draw(CGFloat(pixels))
        let name = "icon_\(points)x\(points)\(scale == 2 ? "@2x" : "").png"
        try bitmap.representation(using: .png, properties: [:])!.write(to: folder.appendingPathComponent(name))
    }
}
