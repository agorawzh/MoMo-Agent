#!/usr/bin/env -S uv run --no-project --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "ds-store>=1.3.4",
#   "mac-alias>=2.2.4",
# ]
# ///
"""Package a built and signed MoMo Agent.app into a polished Retina macOS .dmg installer.

Generates a HiDPI multi-resolution TIFF background (640x420 @1x + 1280x840 @2x)
faithful to the MoMo Agent brand guide (warm #F7F4EE paper white, #302C26 warm ink,
subtle corner hand-drawn daily ink sketches, official Pebble MoMo Agent wordmark,
and an organic curved ink drag arrow), writes a deterministic Finder .DS_Store
headlessly (no Finder AppleEvents / Automation prompts), sets a custom volume icon,
compresses to UDZO, verifies the disk image, and optionally signs/notarizes the DMG
and emits a companion .zip archive.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
WINDOW_WIDTH = 640
WINDOW_HEIGHT = 420
TITLEBAR_HEIGHT = 28
ICON_SIZE = 112
APP_ICON_POS = (186, 192)
APPLICATIONS_ICON_POS = (454, 192)

BACKGROUND_RENDERER_SWIFT = r'''
import AppKit
import CoreGraphics
import Foundation

guard CommandLine.arguments.count >= 8 else {
    fputs("Usage: render <version> <out1x> <out2x> <inkFramePath> <wordmarkPath> <badgeIconPath> <mockupOutPathOrDash> [appPath]\n", stderr)
    exit(2)
}

let version = CommandLine.arguments[1]
let out1x = CommandLine.arguments[2]
let out2x = CommandLine.arguments[3]
let inkFramePath = CommandLine.arguments[4]
let wordmarkPath = CommandLine.arguments[5]
let badgeIconPath = CommandLine.arguments[6]
let mockupOutPath = CommandLine.arguments[7]
let appPathForMockup = CommandLine.arguments.count >= 9 ? CommandLine.arguments[8] : ""

let width: CGFloat = 640
let height: CGFloat = 420

// Official MoMo Agent brand palette (docs/design/brand/palette-reference.png).
func rgba(_ r: CGFloat, _ g: CGFloat, _ b: CGFloat, _ a: CGFloat = 1.0) -> NSColor {
    NSColor(srgbRed: r / 255.0, green: g / 255.0, blue: b / 255.0, alpha: a)
}

let paperWhite = rgba(247, 244, 238)       // #F7F4EE 纸白
let creamWhite = rgba(243, 238, 229)       // #F3EEE5 奶油白
let pureWarmWhite = rgba(254, 253, 251)    // luminous paper center
let warmInk = rgba(48, 44, 38)             // #302C26 墨色
let nightBlack = rgba(22, 21, 18)          // #161512 夜色
let mutedInk = rgba(114, 108, 99)          // warm muted caption ink
let subtleInk = rgba(154, 148, 138)        // micro footer ink

func topRect(_ x: CGFloat, _ topY: CGFloat, _ w: CGFloat, _ h: CGFloat) -> CGRect {
    CGRect(x: x, y: height - topY - h, width: w, height: h)
}

func topPoint(_ x: CGFloat, _ topY: CGFloat) -> CGPoint {
    CGPoint(x: x, y: height - topY)
}

func tintImage(_ image: NSImage, color: NSColor, size: NSSize) -> NSImage {
    let tinted = NSImage(size: size)
    tinted.lockFocus()
    let rect = NSRect(origin: .zero, size: size)
    image.draw(in: rect, from: .zero, operation: .sourceOver, fraction: 1.0)
    color.set()
    rect.fill(using: .sourceAtop)
    tinted.unlockFocus()
    return tinted
}

func drawScene(cg: CGContext, includeFinderMockup: Bool) {
    let colorSpace = CGColorSpaceCreateDeviceRGB()

    // 1. Warm handmade notebook paper base (#FEFDFB -> #F7F4EE 纸白).
    let bgColors = [
        pureWarmWhite.cgColor,
        paperWhite.cgColor,
    ] as CFArray
    if let bgGrad = CGGradient(colorsSpace: colorSpace, colors: bgColors, locations: [0.0, 1.0]) {
        cg.drawLinearGradient(
            bgGrad,
            start: topPoint(width / 2, 0),
            end: topPoint(width / 2, height),
            options: []
        )
    }

    // 2. Signature MoMo hand-sketched corner illustrations (coffee cup, ticket, keys, MoMo watch)
    //    blended delicately onto warm paper with multiply, then softly masked toward the center.
    if inkFramePath != "-", let inkImage = NSImage(contentsOfFile: inkFramePath) {
        let imgSize = inkImage.size
        if imgSize.width > 0 && imgSize.height > 0 {
            let scaleFill = max(width / imgSize.width, height / imgSize.height)
            let drawW = imgSize.width * scaleFill
            let drawH = imgSize.height * scaleFill
            let drawRect = NSRect(
                x: (width - drawW) / 2.0,
                y: (height - drawH) / 2.0,
                width: drawW,
                height: drawH
            )
            cg.saveGState()
            cg.setBlendMode(.multiply)
            inkImage.draw(in: drawRect, from: .zero, operation: .sourceOver, fraction: 0.145)
            cg.restoreGState()
        }
    }

    // Soft elliptical paper veil keeping the center icons and top/bottom typography crisp,
    // while letting the 4 hand-drawn corner vignettes frame the installer gracefully.
    let veilColors = [
        rgba(253, 251, 248, 0.97).cgColor,
        rgba(251, 249, 245, 0.88).cgColor,
        rgba(247, 244, 238, 0.25).cgColor,
        rgba(247, 244, 238, 0.0).cgColor,
    ] as CFArray
    if let veil = CGGradient(colorsSpace: colorSpace, colors: veilColors, locations: [0.0, 0.46, 0.78, 1.0]) {
        cg.saveGState()
        cg.translateBy(x: width / 2.0, y: height - 202.0)
        cg.scaleBy(x: 1.38, y: 1.04)
        cg.drawRadialGradient(
            veil,
            startCenter: .zero,
            startRadius: 0,
            endCenter: .zero,
            endRadius: 235,
            options: []
        )
        cg.restoreGState()
    }

    // Gentle local paper halos behind the top brand lockup and bottom caption so ink lines never collide with text.
    let textHaloColors = [
        rgba(252, 250, 246, 0.92).cgColor,
        rgba(250, 248, 243, 0.68).cgColor,
        rgba(247, 244, 238, 0.0).cgColor,
    ] as CFArray
    if let textHalo = CGGradient(colorsSpace: colorSpace, colors: textHaloColors, locations: [0.0, 0.55, 1.0]) {
        for (cyTop, sx, sy) in [(52.0 as CGFloat, 2.35 as CGFloat, 0.55 as CGFloat), (356.0, 2.45, 0.62)] {
            cg.saveGState()
            cg.translateBy(x: width / 2.0, y: height - cyTop)
            cg.scaleBy(x: sx, y: sy)
            cg.drawRadialGradient(
                textHalo,
                startCenter: .zero,
                startRadius: 0,
                endCenter: .zero,
                endRadius: 105,
                options: []
            )
            cg.restoreGState()
        }
    }

    // 3. Top Header: Official MoMo Avatar + Pebble "MoMo Agent" Vector Wordmark + tagline.
    let paragraph = NSMutableParagraphStyle()
    paragraph.alignment = .center

    var drewVectorWordmark = false
    if wordmarkPath != "-", let wordmarkImg = NSImage(contentsOfFile: wordmarkPath), wordmarkImg.size.width > 0 {
        let targetH: CGFloat = 24.0
        let aspect = wordmarkImg.size.width / wordmarkImg.size.height
        let wordmarkW = targetH * aspect
        let badgeSize: CGFloat = 26.0
        let gap: CGFloat = 9.0
        let hasBadge = badgeIconPath != "-" && FileManager.default.fileExists(atPath: badgeIconPath)
        let totalW = (hasBadge ? badgeSize + gap : 0) + wordmarkW
        let startX = (width - totalW) / 2.0
        let topY: CGFloat = 28.0

        if hasBadge, let badgeImg = NSImage(contentsOfFile: badgeIconPath) {
            let badgeRect = topRect(startX, topY - 1.0, badgeSize, badgeSize)
            badgeImg.draw(in: badgeRect, from: .zero, operation: .sourceOver, fraction: 1.0)
        }

        let tintedWordmark = tintImage(wordmarkImg, color: nightBlack, size: NSSize(width: wordmarkW * 2, height: targetH * 2))
        let wmX = startX + (hasBadge ? badgeSize + gap : 0)
        let wmRect = topRect(wmX, topY + 1.5, wordmarkW, targetH)
        tintedWordmark.draw(in: wmRect, from: .zero, operation: .sourceOver, fraction: 1.0)
        drewVectorWordmark = true
    }

    if !drewVectorWordmark {
        let roundedDesc = NSFont.systemFont(ofSize: 23, weight: .bold).fontDescriptor.withDesign(.rounded)
        let titleFont = roundedDesc.flatMap { NSFont(descriptor: $0, size: 23) } ?? NSFont.systemFont(ofSize: 23, weight: .bold)
        let titleAttrs: [NSAttributedString.Key: Any] = [
            .font: titleFont,
            .foregroundColor: nightBlack,
            .kern: -0.4,
            .paragraphStyle: paragraph,
        ]
        NSAttributedString(string: "MoMo Agent", attributes: titleAttrs)
            .draw(in: topRect(0, 26, width, 30))
    }

    let metaFont = NSFont.systemFont(ofSize: 11.5, weight: .regular)
    let metaAttrs: [NSAttributedString.Key: Any] = [
        .font: metaFont,
        .foregroundColor: mutedInk,
        .kern: 0.15,
        .paragraphStyle: paragraph,
    ]
    NSAttributedString(string: "让生活成为你的上下文  ·  v\(version)", attributes: metaAttrs)
        .draw(in: topRect(0, 62, width, 18))

    // 4. Center Drag Stage: open luminous paper with subtle warm pedestals and organic landing ring.
    //    Left icon center: (186, 192). Right icon center: (454, 192).
    let leftCenter = topPoint(186, 192)
    let leftGlowColors = [
        rgba(48, 44, 38, 0.045).cgColor,
        rgba(48, 44, 38, 0.0).cgColor,
    ] as CFArray
    if let leftGlow = CGGradient(colorsSpace: colorSpace, colors: leftGlowColors, locations: [0.0, 1.0]) {
        cg.drawRadialGradient(
            leftGlow,
            startCenter: leftCenter,
            startRadius: 0,
            endCenter: leftCenter,
            endRadius: 78,
            options: []
        )
    }

    // Soft warm-cream rounded squircle landing zone behind the Applications folder icon.
    let dropRect = topRect(454 - 63, 190 - 63, 126, 126)
    let dropPath = CGPath(roundedRect: dropRect, cornerWidth: 28, cornerHeight: 28, transform: nil)
    cg.saveGState()
    cg.addPath(dropPath)
    cg.setFillColor(rgba(243, 238, 229, 0.62).cgColor)
    cg.fillPath()

    cg.addPath(dropPath)
    cg.setLineCap(.round)
    cg.setLineDash(phase: 0, lengths: [4.5, 5.5])
    cg.setStrokeColor(rgba(48, 44, 38, 0.24).cgColor)
    cg.setLineWidth(1.25)
    cg.strokePath()
    cg.restoreGState()

    // 5. Organic hand-sketched curved ink arrow sweeping from MoMo Agent -> Applications.
    cg.saveGState()
    cg.setLineCap(.round)
    cg.setLineJoin(.round)

    // Subtle trailing ink dots on the left tail for lively motion feel.
    let dots: [(CGFloat, CGFloat, CGFloat, CGFloat)] = [
        (267, 204, 1.4, 0.24),
        (274, 201, 1.65, 0.42),
    ]
    for (dx, dy, radius, alpha) in dots {
        let pt = topPoint(dx, dy)
        cg.setFillColor(rgba(48, 44, 38, alpha).cgColor)
        cg.fillEllipse(in: CGRect(x: pt.x - radius, y: pt.y - radius, width: radius * 2, height: radius * 2))
    }

    // Main curved ink arc (gentle upward hop from left to right).
    cg.setStrokeColor(rgba(48, 44, 38, 0.74).cgColor)
    cg.setLineWidth(2.15)
    let arcStart = topPoint(282, 198)
    let arcCtrl = topPoint(321, 174)
    let arcEnd = topPoint(362, 195)
    cg.move(to: arcStart)
    cg.addQuadCurve(to: arcEnd, control: arcCtrl)
    cg.strokePath()

    // Expressive slightly curved hand-drawn arrowhead matching the tangent at arcEnd.
    cg.setLineWidth(2.15)
    cg.move(to: topPoint(351.5, 184.8))
    cg.addQuadCurve(to: arcEnd, control: topPoint(357.8, 190.2))
    cg.addQuadCurve(to: topPoint(350.0, 202.2), control: topPoint(356.2, 198.8))
    cg.strokePath()
    cg.restoreGState()

    // 6. Warm MoMo-voice bilingual footer instructions.
    let zhFont = NSFont.systemFont(ofSize: 13, weight: .medium)
    let zhAttrs: [NSAttributedString.Key: Any] = [
        .font: zhFont,
        .foregroundColor: nightBlack,
        .paragraphStyle: paragraph,
    ]
    NSAttributedString(string: "把 MoMo 拖进 Applications，即可开始使用", attributes: zhAttrs)
        .draw(in: topRect(0, 326, width, 20))

    let enFont = NSFont.systemFont(ofSize: 11, weight: .regular)
    let enAttrs: [NSAttributedString.Key: Any] = [
        .font: enFont,
        .foregroundColor: mutedInk,
        .paragraphStyle: paragraph,
    ]
    NSAttributedString(string: "Drag MoMo Agent into Applications to install", attributes: enAttrs)
        .draw(in: topRect(0, 349, width, 18))

    let footFont = NSFont.systemFont(ofSize: 10, weight: .regular)
    let footAttrs: [NSAttributedString.Key: Any] = [
        .font: footFont,
        .foregroundColor: subtleInk,
        .kern: 0.25,
        .paragraphStyle: paragraph,
    ]
    NSAttributedString(string: "Apple Silicon  ·  Local-First  ·  momoagent.im", attributes: footAttrs)
        .draw(in: topRect(0, 376, width, 16))

    // Optional QA mockup overlay simulating actual Finder icons & labels (never used in real DMG).
    if includeFinderMockup {
        let iconSize: CGFloat = 112
        let ws = NSWorkspace.shared
        let appIcon = !appPathForMockup.isEmpty && FileManager.default.fileExists(atPath: appPathForMockup)
            ? ws.icon(forFile: appPathForMockup)
            : (badgeIconPath != "-" ? NSImage(contentsOfFile: badgeIconPath) : nil)
        if let appIcon {
            appIcon.draw(
                in: topRect(186 - iconSize / 2, 192 - iconSize / 2, iconSize, iconSize),
                from: .zero,
                operation: .sourceOver,
                fraction: 1.0
            )
        }
        let appsIcon = ws.icon(forFile: "/Applications")
        appsIcon.draw(
            in: topRect(454 - iconSize / 2, 192 - iconSize / 2, iconSize, iconSize),
            from: .zero,
            operation: .sourceOver,
            fraction: 1.0
        )

        let labelFont = NSFont.systemFont(ofSize: 13, weight: .medium)
        let labelAttrs: [NSAttributedString.Key: Any] = [
            .font: labelFont,
            .foregroundColor: rgba(29, 29, 31, 0.92),
            .paragraphStyle: paragraph,
        ]
        NSAttributedString(string: "MoMo Agent", attributes: labelAttrs)
            .draw(in: topRect(186 - 80, 192 + iconSize / 2 + 10, 160, 20))
        NSAttributedString(string: "Applications", attributes: labelAttrs)
            .draw(in: topRect(454 - 80, 192 + iconSize / 2 + 10, 160, 20))
    }
}

func render(scale: Int, to path: String, includeFinderMockup: Bool) throws {
    let pxW = Int(width) * scale
    let pxH = Int(height) * scale
    guard let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: pxW,
        pixelsHigh: pxH,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .calibratedRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    ) else {
        throw NSError(domain: "DMGBackground", code: 1, userInfo: [NSLocalizedDescriptionKey: "Failed to allocate bitmap"])
    }
    rep.size = NSSize(width: width, height: height)

    guard let nsCtx = NSGraphicsContext(bitmapImageRep: rep) else {
        throw NSError(domain: "DMGBackground", code: 2, userInfo: [NSLocalizedDescriptionKey: "Failed to create graphics context"])
    }

    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = nsCtx
    let cg = nsCtx.cgContext
    cg.setAllowsAntialiasing(true)
    cg.setShouldAntialias(true)
    cg.setAllowsFontSmoothing(true)
    cg.setShouldSmoothFonts(true)

    drawScene(cg: cg, includeFinderMockup: includeFinderMockup)

    NSGraphicsContext.restoreGraphicsState()

    guard let pngData = rep.representation(using: .png, properties: [:]) else {
        throw NSError(domain: "DMGBackground", code: 3, userInfo: [NSLocalizedDescriptionKey: "Failed to encode PNG"])
    }
    try pngData.write(to: URL(fileURLWithPath: path))
}

try render(scale: 1, to: out1x, includeFinderMockup: false)
try render(scale: 2, to: out2x, includeFinderMockup: false)
if mockupOutPath != "-" {
    try render(scale: 2, to: mockupOutPath, includeFinderMockup: true)
}
'''


def run(*args, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def read_app_version(app: Path) -> str:
    info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    return str(info.get('CFBundleShortVersionString') or '0.0.0')


def resolve_brand_assets() -> tuple[str, str, str]:
    ink_candidates = [
        ROOT / 'docs/design/brand/dmg-ink-frame.jpg',
        ROOT / 'docs/design/brand/dmg-ink-frame.png',
    ]
    wordmark_candidates = [
        ROOT / 'Apps/iPhoneApp/Resources/Assets.xcassets/PhoneWordmark.imageset/PhoneWordmark.svg',
    ]
    badge_candidates = [
        ROOT / 'docs/assets/readme-icon-rounded.png',
    ]
    ink = next((str(p) for p in ink_candidates if p.is_file()), '-')
    wordmark = next((str(p) for p in wordmark_candidates if p.is_file()), '-')
    badge = next((str(p) for p in badge_candidates if p.is_file()), '-')
    return ink, wordmark, badge


def render_background_tiff(
    version: str,
    work_dir: Path,
    preview_bg: Path | None = None,
    preview_mockup: Path | None = None,
    app_for_mockup: Path | None = None,
) -> Path:
    swift_file = work_dir / 'render_dmg_bg.swift'
    swift_file.write_text(BACKGROUND_RENDERER_SWIFT)
    bg_1x = work_dir / 'background@1x.png'
    bg_2x = work_dir / 'background@2x.png'
    bg_tiff = work_dir / 'background.tiff'
    ink, wordmark, badge = resolve_brand_assets()
    mockup_arg = str(preview_mockup) if preview_mockup is not None else '-'
    if preview_mockup is not None:
        preview_mockup.parent.mkdir(parents=True, exist_ok=True)
    cmd = ['swift', swift_file, version, bg_1x, bg_2x, ink, wordmark, badge, mockup_arg]
    if app_for_mockup is not None and app_for_mockup.exists():
        cmd.append(str(app_for_mockup))
    run(*cmd)
    run('tiffutil', '-cathidpicheck', bg_1x, bg_2x, '-out', bg_tiff)
    if preview_bg is not None:
        preview_bg.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(bg_2x, preview_bg)
    return bg_tiff


def detach_volume(device: str | None, mount_point: Path) -> None:
    targets = [t for t in (device, str(mount_point)) if t]
    for _ in range(4):
        if not mount_point.exists():
            return
        for target in targets:
            res = subprocess.run(['hdiutil', 'detach', target], capture_output=True, text=True)
            if res.returncode == 0:
                time.sleep(0.5)
                if not mount_point.exists():
                    return
        time.sleep(1.0)
    if mount_point.exists():
        for target in targets:
            subprocess.run(['hdiutil', 'detach', '-force', target], capture_output=True, text=True)
        time.sleep(0.5)


def configure_finder_window(volume_name: str, app_name: str, mount_point: Path) -> None:
    from ds_store import DSStore
    from mac_alias import Alias

    bg_path = mount_point / '.background' / 'background.tiff'
    if not bg_path.is_file():
        raise FileNotFoundError(f'Missing DMG background inside mounted image: {bg_path}')

    bg_alias = Alias.for_file(str(bg_path))
    bounds_string = f'{{{{200, 140}}, {{{WINDOW_WIDTH}, {WINDOW_HEIGHT + TITLEBAR_HEIGHT}}}}}'

    bwsp = {
        'ShowStatusBar': False,
        'WindowBounds': bounds_string,
        'ContainerShowSidebar': False,
        'PreviewPaneVisibility': False,
        'SidebarWidth': 180,
        'ShowTabView': False,
        'ShowToolbar': False,
        'ShowPathbar': False,
        'ShowSidebar': False,
    }
    icvp = {
        'viewOptionsVersion': 1,
        'backgroundType': 2,
        'backgroundColorRed': 0.9686,
        'backgroundColorGreen': 0.9569,
        'backgroundColorBlue': 0.9333,
        'backgroundImageAlias': bg_alias.to_bytes(),
        'gridOffsetX': 0.0,
        'gridOffsetY': 0.0,
        'gridSpacing': 100.0,
        'arrangeBy': 'none',
        'showIconPreview': True,
        'showItemInfo': False,
        'labelOnBottom': True,
        'textSize': 13.0,
        'iconSize': float(ICON_SIZE),
        'scrollPositionX': 0.0,
        'scrollPositionY': 0.0,
    }

    ds_store_path = mount_point / '.DS_Store'
    with DSStore.open(str(ds_store_path), 'w+') as d:
        d['.']['vSrn'] = ('long', 1)
        d['.']['bwsp'] = bwsp
        d['.']['icvp'] = icvp
        d['.']['icvl'] = (b'type', b'icnv')
        d[app_name]['Iloc'] = APP_ICON_POS
        d['Applications']['Iloc'] = APPLICATIONS_ICON_POS

    shutil.rmtree(mount_point / '.Trashes', ignore_errors=True)
    run('sync')


def build_dmg(
    app: Path,
    dmg_out: Path,
    volume_name: str,
    version: str | None,
    sign_identity: str | None,
    notarize_profile: str | None,
    zip_out: Path | None,
    preview_bg: Path | None,
    preview_mockup: Path | None,
) -> dict:
    app = app.resolve()
    if not (app / 'Contents/Info.plist').is_file():
        raise FileNotFoundError(f'Not a valid macOS .app bundle: {app}')

    resolved_version = version or read_app_version(app)
    dmg_out = dmg_out.resolve()
    dmg_out.parent.mkdir(parents=True, exist_ok=True)
    if dmg_out.exists():
        dmg_out.unlink()

    existing_mount = Path('/Volumes') / volume_name
    if existing_mount.exists():
        detach_volume(None, existing_mount)
        if existing_mount.exists():
            raise RuntimeError(f'Volume path already mounted and could not be detached: {existing_mount}')

    with tempfile.TemporaryDirectory(prefix='momo-dmg-build-') as temp:
        work = Path(temp)

        # Render multi-resolution Retina TIFF background before allocating the DMG.
        bg_tiff = render_background_tiff(
            resolved_version,
            work,
            preview_bg=preview_bg,
            preview_mockup=preview_mockup,
            app_for_mockup=app,
        )

        icns_candidates = [
            app / 'Contents/Resources/MacAppIcon.icns',
            app / 'Contents/Resources/AppIcon.icns',
        ]
        icns_source = next((p for p in icns_candidates if p.is_file()), None)

        # Account for both payload bytes and HFS+ 4 KiB block + catalog B-tree overhead across many small files.
        payload_bytes = 0
        file_count = 0
        for p in app.rglob('*'):
            file_count += 1
            if p.is_file() and not p.is_symlink():
                payload_bytes += p.stat().st_size
        size_mb = max(96, int((payload_bytes + file_count * 8192) / (1024 * 1024) * 1.35) + 128)

        rw_dmg = work / 'rw.dmg'
        run(
            'hdiutil', 'create',
            '-volname', volume_name,
            '-fs', 'HFS+',
            '-fsargs', '-c c=64,a=16,e=16',
            '-type', 'UDIF',
            '-size', f'{size_mb}m',
            rw_dmg,
        )

        attach_xml = run(
            'hdiutil', 'attach',
            '-readwrite', '-noverify', '-noautoopen', '-plist',
            rw_dmg,
            capture_output=True,
        ).stdout
        attach_info = plistlib.loads(attach_xml)
        mount_point: Path | None = None
        device: str | None = None
        for entity in attach_info.get('system-entities', []):
            if entity.get('mount-point'):
                mount_point = Path(entity['mount-point'])
                device = entity.get('dev-entry')
                break
        if mount_point is None:
            raise RuntimeError('Failed to determine mounted DMG path')

        try:
            # Copy app directly into the mounted DMG preserving signatures, symlinks, and extended attributes.
            run('ditto', app, mount_point / app.name)
            os.symlink('/Applications', mount_point / 'Applications')

            bg_dir = mount_point / '.background'
            bg_dir.mkdir(exist_ok=True)
            shutil.copy2(bg_tiff, bg_dir / 'background.tiff')

            if icns_source is not None:
                shutil.copy2(icns_source, mount_point / '.VolumeIcon.icns')

            setfile = shutil.which('SetFile')
            if setfile:
                if (mount_point / '.VolumeIcon.icns').exists():
                    run(setfile, '-a', 'C', mount_point)
                    run(setfile, '-a', 'V', mount_point / '.VolumeIcon.icns')
                run(setfile, '-a', 'V', bg_dir)

            configure_finder_window(volume_name, app.name, mount_point)

            # Verify we did not introduce FinderInfo/xattr detritus onto the signed .app bundle.
            run('codesign', '--verify', '--deep', '--strict', mount_point / app.name)

            fsevents = mount_point / '.fseventsd'
            if fsevents.exists():
                shutil.rmtree(fsevents, ignore_errors=True)
            run('sync')
        finally:
            detach_volume(device, mount_point)

        run(
            'hdiutil', 'convert', rw_dmg,
            '-format', 'UDZO',
            '-imagekey', 'zlib-level=9',
            '-o', dmg_out,
        )
        run('hdiutil', 'verify', dmg_out)

    if sign_identity:
        run('codesign', '--force', '--sign', sign_identity, dmg_out)
        run('codesign', '--verify', '--verbose=2', dmg_out)

    if notarize_profile:
        run('xcrun', 'notarytool', 'submit', dmg_out, '--keychain-profile', notarize_profile, '--wait')
        run('xcrun', 'stapler', 'staple', dmg_out)
        run('xcrun', 'stapler', 'validate', dmg_out)

    result: dict[str, object] = {
        'version': resolved_version,
        'dmg': {
            'path': str(dmg_out),
            'bytes': dmg_out.stat().st_size,
            'sha256': sha256_file(dmg_out),
        },
    }

    if zip_out is not None:
        zip_out = zip_out.resolve()
        zip_out.parent.mkdir(parents=True, exist_ok=True)
        if zip_out.exists():
            zip_out.unlink()
        run('ditto', '-c', '-k', '--sequesterRsrc', '--keepParent', app, zip_out)
        result['zip'] = {
            'path': str(zip_out),
            'bytes': zip_out.stat().st_size,
            'sha256': sha256_file(zip_out),
        }

    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app', required=True, type=Path, help='Path to signed MoMo Agent.app')
    parser.add_argument('--dmg-out', required=True, type=Path, help='Output .dmg file path')
    parser.add_argument('--zip-out', type=Path, help='Optional companion .zip archive path')
    parser.add_argument('--volume-name', default='MoMo Agent', help='Mounted DMG volume name')
    parser.add_argument('--version', help='Override displayed version string (defaults to Info.plist)')
    parser.add_argument('--sign', help='Optional codesign identity for the final .dmg')
    parser.add_argument('--notarize-profile', help='Optional notarytool keychain profile for Developer ID notarization')
    parser.add_argument('--preview-bg', type=Path, help='Optional path to save rendered @2x background PNG')
    parser.add_argument('--preview-mockup', type=Path, help='Optional path to save @2x Finder mockup PNG with icons')
    parser.add_argument('--render-bg-only', action='store_true', help='Only render preview image(s) and exit')
    args = parser.parse_args()

    if args.render_bg_only:
        if not args.preview_bg and not args.preview_mockup:
            parser.error('--render-bg-only requires --preview-bg or --preview-mockup')
        with tempfile.TemporaryDirectory(prefix='momo-dmg-bg-') as temp:
            ver = args.version or (read_app_version(args.app) if args.app.exists() else '0.8.34')
            render_background_tiff(
                ver,
                Path(temp),
                preview_bg=args.preview_bg,
                preview_mockup=args.preview_mockup,
                app_for_mockup=args.app if args.app.exists() else None,
            )
        print(json.dumps({
            'preview_bg': str(args.preview_bg.resolve()) if args.preview_bg else None,
            'preview_mockup': str(args.preview_mockup.resolve()) if args.preview_mockup else None,
        }))
        return

    summary = build_dmg(
        app=args.app,
        dmg_out=args.dmg_out,
        volume_name=args.volume_name,
        version=args.version,
        sign_identity=args.sign,
        notarize_profile=args.notarize_profile,
        zip_out=args.zip_out,
        preview_bg=args.preview_bg,
        preview_mockup=args.preview_mockup,
    )
    print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()
