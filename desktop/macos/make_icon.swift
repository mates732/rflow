import AppKit
import Foundation

guard CommandLine.arguments.count == 2 else {
    fatalError("Usage: make_icon.swift ICONSET_DIRECTORY")
}

let destination = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
try FileManager.default.createDirectory(at: destination, withIntermediateDirectories: true)

func renderIcon(size: Int) -> Data {
    let side = CGFloat(size)
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: size,
        pixelsHigh: size,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    )!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    NSGraphicsContext.current?.imageInterpolation = .high

    let bounds = NSRect(x: 0, y: 0, width: side, height: side)
    let background = NSBezierPath(roundedRect: bounds, xRadius: side * 0.22, yRadius: side * 0.22)
    NSGradient(colors: [
        NSColor(calibratedRed: 0.10, green: 0.25, blue: 0.76, alpha: 1),
        NSColor(calibratedRed: 0.20, green: 0.42, blue: 0.92, alpha: 1),
    ])!.draw(in: background, angle: -45)

    let mark = NSBezierPath()
    mark.move(to: NSPoint(x: side * 0.12, y: side * 0.74))
    mark.curve(to: NSPoint(x: side * 0.60, y: side * 0.59),
               controlPoint1: NSPoint(x: side * 0.29, y: side * 0.82),
               controlPoint2: NSPoint(x: side * 0.48, y: side * 0.78))
    mark.curve(to: NSPoint(x: side * 0.77, y: side * 0.64),
               controlPoint1: NSPoint(x: side * 0.66, y: side * 0.48),
               controlPoint2: NSPoint(x: side * 0.71, y: side * 0.53))
    mark.line(to: NSPoint(x: side * 0.94, y: side * 0.60))
    mark.line(to: NSPoint(x: side * 0.78, y: side * 0.53))
    mark.curve(to: NSPoint(x: side * 0.53, y: side * 0.43),
               controlPoint1: NSPoint(x: side * 0.70, y: side * 0.40),
               controlPoint2: NSPoint(x: side * 0.62, y: side * 0.37))
    mark.line(to: NSPoint(x: side * 0.24, y: side * 0.21))
    mark.curve(to: NSPoint(x: side * 0.12, y: side * 0.74),
               controlPoint1: NSPoint(x: side * 0.33, y: side * 0.50),
               controlPoint2: NSPoint(x: side * 0.41, y: side * 0.57))
    mark.close()
    NSColor.white.setFill()
    mark.fill()

    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])!
}

let files: [(String, Int)] = [
    ("icon_16x16.png", 16),
    ("icon_16x16@2x.png", 32),
    ("icon_32x32.png", 32),
    ("icon_32x32@2x.png", 64),
    ("icon_128x128.png", 128),
    ("icon_128x128@2x.png", 256),
    ("icon_256x256.png", 256),
    ("icon_256x256@2x.png", 512),
    ("icon_512x512.png", 512),
    ("icon_512x512@2x.png", 1024),
]
for (name, size) in files {
    try renderIcon(size: size).write(to: destination.appendingPathComponent(name), options: .atomic)
}
