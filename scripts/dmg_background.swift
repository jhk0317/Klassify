// Draws the dmg window background: the icon's lines, with the orange line
// running from the app to the Applications link.
// Run: swift scripts/dmg_background.swift build/dmg
// Writes background.png (600x400) and background@2x.png (1200x800), sRGB-tagged.
// Icon centres in electron-builder.yml (dmg.contents) are x 170 and 430, y 160.
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

let width = 600
let height = 400

struct Bar {
  let x, y, w: CGFloat
  let rgb: UInt32
}

// Finder covers the bottom of the image with the title bar and the path bar,
// so everything stays in the top 340 points.
let bars = [
  Bar(x: 56, y: 50, w: 409, rgb: 0xEDEDED),
  Bar(x: 226, y: 154, w: 148, rgb: 0xEE5A00),
  Bar(x: 56, y: 258, w: 453, rgb: 0xEDEDED),
]
let barHeight: CGFloat = 12

func color(_ rgb: UInt32, _ space: CGColorSpace) -> CGColor {
  let c = [
    CGFloat((rgb >> 16) & 0xFF) / 255, CGFloat((rgb >> 8) & 0xFF) / 255,
    CGFloat(rgb & 0xFF) / 255, 1,
  ]
  return CGColor(colorSpace: space, components: c)!
}

func render(scale: Int, to url: URL) {
  let space = CGColorSpace(name: CGColorSpace.sRGB)!
  let ctx = CGContext(
    data: nil, width: width * scale, height: height * scale, bitsPerComponent: 8,
    bytesPerRow: 0, space: space, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!
  // top-left origin, in points
  ctx.translateBy(x: 0, y: CGFloat(height * scale))
  ctx.scaleBy(x: CGFloat(scale), y: -CGFloat(scale))
  ctx.setFillColor(color(0xFFFFFF, space))
  ctx.fill(CGRect(x: 0, y: 0, width: width, height: height))
  for bar in bars {
    let rect = CGRect(x: bar.x, y: bar.y, width: bar.w, height: barHeight)
    ctx.addPath(CGPath(roundedRect: rect, cornerWidth: barHeight / 2, cornerHeight: barHeight / 2, transform: nil))
    ctx.setFillColor(color(bar.rgb, space))
    ctx.fillPath()
  }
  let image = ctx.makeImage()!
  let dest = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil)!
  let dpi = 72 * scale
  CGImageDestinationAddImage(
    dest, image,
    [kCGImagePropertyDPIWidth: dpi, kCGImagePropertyDPIHeight: dpi] as CFDictionary)
  guard CGImageDestinationFinalize(dest) else { fatalError("could not write \(url.path)") }
}

guard CommandLine.arguments.count == 2 else {
  FileHandle.standardError.write("usage: swift scripts/dmg_background.swift <out-dir>\n".data(using: .utf8)!)
  exit(2)
}
let dir = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
render(scale: 1, to: dir.appendingPathComponent("background.png"))
render(scale: 2, to: dir.appendingPathComponent("background@2x.png"))
