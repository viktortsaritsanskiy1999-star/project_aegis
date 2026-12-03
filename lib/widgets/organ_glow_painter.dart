import 'dart:ui' as ui;
import 'package:flutter/material.dart';
import '../models/health_dashboard_models.dart';

/// Procedural volumetric organ glow painter operating in the exact same
/// normalized `(0.0..1.0)` coordinate space as `assets/images/anatomy_base.png`.
///
/// Rendering architecture ("volume without flat blobs"):
/// - Zero additional PNG overlays (`organ_overlay_<id>.png` strictly forbidden).
/// - Pass 1 (`BlendMode.color` + soft `MaskFilter.blur`): recolors the original
///   3D vessels, organ walls, and bright anatomical ridges of `anatomy_base.png`
///   into the organ's anatomical palette while leaving dark shadows and depth
///   relief intact.
/// - Pass 2 (`BlendMode.overlay` at subtle opacity): deepens chromatic richness
///   on mid-tone tissue without lifting dark shadows.
/// - Pass 3 (`BlendMode.screen` + anatomical `RadialGradient` + soft blur):
///   adds soft internal bioluminescent volume (capped at ~0.45-0.55 peak alpha
///   so the highlight never burns into a flat white spot).
/// - Optional fine anatomical accent strokes (aortic arch vessels, bronchi,
///   ureters, knee patella highlights, vascular network).
class OrganGlowPainter extends CustomPainter {
  const OrganGlowPainter({
    required this.activeSystem,
    required this.glowIntensity,
  });

  final OrganSystemId? activeSystem;

  /// Current normalized intensity in `0.0..1.0`.
  /// In IDLE state `glowIntensity == 0.0` (zero rendering).
  final double glowIntensity;

  /// Helper lookup for system config by [OrganSystemId].
  static OrganSystemConfig configFor(OrganSystemId id) {
    return kOrganSystemConfigs.firstWhere((c) => c.id == id);
  }

  @override
  void paint(Canvas canvas, Size size) {
    final OrganSystemId? system = activeSystem;
    final double intensity = glowIntensity.clamp(0.0, 1.0);
    if (system == null || intensity <= 0.001 || size.isEmpty) {
      return;
    }

    final OrganSystemConfig config = configFor(system);
    switch (system) {
      case OrganSystemId.cardiovascular:
        _paintCardiovascular(canvas, size, config, intensity);
        break;
      case OrganSystemId.nervous:
        _paintNervous(canvas, size, config, intensity);
        break;
      case OrganSystemId.respiratory:
        _paintRespiratory(canvas, size, config, intensity);
        break;
      case OrganSystemId.endocrine:
        _paintEndocrine(canvas, size, config, intensity);
        break;
      case OrganSystemId.giTract:
        _paintGiTract(canvas, size, config, intensity);
        break;
      case OrganSystemId.renal:
        _paintRenal(canvas, size, config, intensity);
        break;
      case OrganSystemId.musculoskeletal:
        _paintMusculoskeletal(canvas, size, config, intensity);
        break;
      case OrganSystemId.immuneBlood:
        _paintImmuneBlood(canvas, size, config, intensity);
        break;
    }
  }

  static Offset _pt(Size size, double nx, double ny) =>
      Offset(nx * size.width, ny * size.height);

  /// Multi-pass volumetric fill for a closed anatomical contour [path].
  void _paintVolumetricOrganRegion({
    required Canvas canvas,
    required Size size,
    required Path path,
    required Color baseColor,
    required Color coreColor,
    required Offset coreCenterNorm,
    required double coreRadiusNormX,
    required double intensity,
    double tintBlurNorm = 0.008,
    double coreBlurNorm = 0.016,
    double auraBlurNorm = 0.026,
    double tintAlpha = 0.94,
    double chromaBoostAlpha = 0.30,
    double corePeakAlpha = 0.48,
    double auraAlpha = 0.14,
  }) {
    final double w = size.width;
    final double tintSigma = (w * tintBlurNorm).clamp(1.0, 24.0);
    final double coreSigma = (w * coreBlurNorm).clamp(1.8, 34.0);
    final double auraSigma = (w * auraBlurNorm).clamp(2.5, 46.0);

    // Pass 1: Anatomy hue/saturation tinting (BlendMode.color) preserving 3D relief
    final Paint tintPaint = Paint()
      ..color =
          baseColor.withValues(alpha: (tintAlpha * intensity).clamp(0.0, 1.0))
      ..blendMode = BlendMode.color
      ..style = PaintingStyle.fill
      ..maskFilter = MaskFilter.blur(BlurStyle.normal, tintSigma);
    canvas.drawPath(path, tintPaint);

    // Pass 2: Subtle chromatic mid-tone boost (BlendMode.overlay)
    if (chromaBoostAlpha > 0.0) {
      final Paint chromaPaint = Paint()
        ..color = baseColor.withValues(
          alpha: (chromaBoostAlpha * intensity).clamp(0.0, 1.0),
        )
        ..blendMode = BlendMode.overlay
        ..style = PaintingStyle.fill
        ..maskFilter = MaskFilter.blur(BlurStyle.normal, tintSigma * 1.1);
      canvas.drawPath(path, chromaPaint);
    }

    // Pass 3: Volumetric bioluminescent internal core (BlendMode.screen + RadialGradient)
    final Offset coreCenter = _pt(size, coreCenterNorm.dx, coreCenterNorm.dy);
    final double coreRadius = (w * coreRadiusNormX).clamp(6.0, w);
    final Paint corePaint = Paint()
      ..blendMode = BlendMode.screen
      ..style = PaintingStyle.fill
      ..maskFilter = MaskFilter.blur(BlurStyle.normal, coreSigma)
      ..shader = ui.Gradient.radial(
        coreCenter,
        coreRadius,
        <Color>[
          coreColor.withValues(
            alpha: (corePeakAlpha * intensity).clamp(0.0, 0.55),
          ),
          baseColor.withValues(
            alpha: (corePeakAlpha * 0.52 * intensity).clamp(0.0, 0.34),
          ),
          baseColor.withValues(alpha: 0.0),
        ],
        const <double>[0.0, 0.58, 1.0],
      );
    canvas.drawPath(path, corePaint);

    // Pass 4: Soft localized sub-surface scatter tightly hugging contour
    if (auraAlpha > 0.0) {
      final Paint auraPaint = Paint()
        ..color =
            baseColor.withValues(alpha: (auraAlpha * intensity).clamp(0.0, 0.28))
        ..blendMode = BlendMode.screen
        ..style = PaintingStyle.fill
        ..maskFilter = MaskFilter.blur(BlurStyle.normal, auraSigma);
      canvas.drawPath(path, auraPaint);
    }
  }

  /// Paints anatomical vessel / duct / neural tract strokes using the same
  /// BlendMode.color + BlendMode.screen volumetric pair.
  void _paintVolumetricVesselPath({
    required Canvas canvas,
    required Size size,
    required Path path,
    required Color baseColor,
    required Color coreColor,
    required double strokeWidthNorm,
    required double intensity,
    double blurFactor = 0.85,
    double tintAlpha = 0.90,
    double screenAlpha = 0.38,
  }) {
    final double w = size.width;
    final double strokeWidth = (w * strokeWidthNorm).clamp(1.0, 22.0);

    final Paint tintPaint = Paint()
      ..color =
          baseColor.withValues(alpha: (tintAlpha * intensity).clamp(0.0, 1.0))
      ..blendMode = BlendMode.color
      ..style = PaintingStyle.stroke
      ..strokeWidth = strokeWidth * 1.35
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round
      ..maskFilter = MaskFilter.blur(
        BlurStyle.normal,
        (strokeWidth * 0.45 * blurFactor).clamp(0.8, 14.0),
      );
    canvas.drawPath(path, tintPaint);

    final Paint screenGlowPaint = Paint()
      ..color = baseColor.withValues(
        alpha: (screenAlpha * 0.60 * intensity).clamp(0.0, 0.42),
      )
      ..blendMode = BlendMode.screen
      ..style = PaintingStyle.stroke
      ..strokeWidth = strokeWidth * 1.2
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round
      ..maskFilter = MaskFilter.blur(
        BlurStyle.normal,
        (strokeWidth * 0.80 * blurFactor).clamp(1.2, 20.0),
      );
    canvas.drawPath(path, screenGlowPaint);

    final Paint coreStrokePaint = Paint()
      ..color =
          coreColor.withValues(alpha: (screenAlpha * intensity).clamp(0.0, 0.50))
      ..blendMode = BlendMode.screen
      ..style = PaintingStyle.stroke
      ..strokeWidth = strokeWidth * 0.50
      ..strokeCap = StrokeCap.round
      ..strokeJoin = StrokeJoin.round
      ..maskFilter = MaskFilter.blur(
        BlurStyle.normal,
        (strokeWidth * 0.30 * blurFactor).clamp(0.6, 8.0),
      );
    canvas.drawPath(path, coreStrokePaint);
  }

  /// Localized radial bioluminescent accent spot (for joints, nodes, core focus).
  void _paintRadialBiolumAccent({
    required Canvas canvas,
    required Size size,
    required Offset centerNorm,
    required double radiusNormX,
    required Color baseColor,
    required Color coreColor,
    required double intensity,
    double peakAlpha = 0.48,
    double blurNorm = 0.014,
  }) {
    final Offset center = _pt(size, centerNorm.dx, centerNorm.dy);
    final double radius = (size.width * radiusNormX).clamp(4.0, size.width);
    final double sigma = (size.width * blurNorm).clamp(1.2, 28.0);

    final Paint paint = Paint()
      ..blendMode = BlendMode.screen
      ..maskFilter = MaskFilter.blur(BlurStyle.normal, sigma)
      ..shader = ui.Gradient.radial(
        center,
        radius,
        <Color>[
          coreColor.withValues(alpha: (peakAlpha * intensity).clamp(0.0, 0.54)),
          baseColor.withValues(
            alpha: (peakAlpha * 0.45 * intensity).clamp(0.0, 0.32),
          ),
          baseColor.withValues(alpha: 0.0),
        ],
        const <double>[0.0, 0.55, 1.0],
      );
    canvas.drawCircle(center, radius, paint);
  }

  // ===========================================================================
  // 1. CARDIOVASCULAR (CALIBRATED REFERENCE SYSTEM)
  // Heart chambers + aortic arch + pulmonary trunk + SVC roots.
  // ===========================================================================
  static Path buildHeartChamberPath(Size size) {
    final p = Path();
    p.moveTo(0.492 * size.width, 0.312 * size.height);
    // Right atrium outer curve (viewer's left)
    p.cubicTo(
      0.476 * size.width, 0.310 * size.height,
      0.471 * size.width, 0.326 * size.height,
      0.479 * size.width, 0.340 * size.height,
    );
    // Inferior ventricular border sweeping to cardiac apex
    p.cubicTo(
      0.490 * size.width, 0.351 * size.height,
      0.517 * size.width, 0.359 * size.height,
      0.537 * size.width, 0.358 * size.height,
    );
    // Apex curving up along left ventricular wall
    p.cubicTo(
      0.549 * size.width, 0.356 * size.height,
      0.550 * size.width, 0.336 * size.height,
      0.540 * size.width, 0.322 * size.height,
    );
    // Left atrial & pulmonary outflow base
    p.cubicTo(
      0.534 * size.width, 0.313 * size.height,
      0.524 * size.width, 0.308 * size.height,
      0.512 * size.width, 0.310 * size.height,
    );
    p.close();
    return p;
  }

  /// Slightly expanded heart cutout used by Respiratory so lung glow never
  /// bleeds into the heart or aortic arch.
  static Path _buildHeartExclusionMask(Size size) {
    final p = Path();
    p.moveTo(0.490 * size.width, 0.292 * size.height);
    p.cubicTo(
      0.468 * size.width, 0.298 * size.height,
      0.465 * size.width, 0.328 * size.height,
      0.476 * size.width, 0.346 * size.height,
    );
    p.cubicTo(
      0.490 * size.width, 0.360 * size.height,
      0.524 * size.width, 0.366 * size.height,
      0.542 * size.width, 0.362 * size.height,
    );
    p.cubicTo(
      0.556 * size.width, 0.356 * size.height,
      0.554 * size.width, 0.328 * size.height,
      0.542 * size.width, 0.312 * size.height,
    );
    p.cubicTo(
      0.532 * size.width, 0.298 * size.height,
      0.516 * size.width, 0.288 * size.height,
      0.490 * size.width, 0.292 * size.height,
    );
    p.close();
    return p;
  }

  static Path buildHeartGreatVesselsPath(Size size) {
    final p = Path();
    // Aortic arch tightly traced to anatomy_base.png
    p.moveTo(0.498 * size.width, 0.315 * size.height);
    p.cubicTo(
      0.496 * size.width, 0.301 * size.height,
      0.502 * size.width, 0.293 * size.height,
      0.511 * size.width, 0.293 * size.height,
    );
    p.cubicTo(
      0.519 * size.width, 0.294 * size.height,
      0.521 * size.width, 0.302 * size.height,
      0.517 * size.width, 0.313 * size.height,
    );
    // Pulmonary trunk curving toward left hilum
    p.moveTo(0.510 * size.width, 0.320 * size.height);
    p.cubicTo(
      0.515 * size.width, 0.310 * size.height,
      0.522 * size.width, 0.306 * size.height,
      0.534 * size.width, 0.308 * size.height,
    );
    // Superior vena cava entering right atrium (kept strictly below lung apex)
    p.moveTo(0.486 * size.width, 0.312 * size.height);
    p.cubicTo(
      0.485 * size.width, 0.304 * size.height,
      0.486 * size.width, 0.297 * size.height,
      0.488 * size.width, 0.292 * size.height,
    );
    // Short aortic arch carotid roots
    p.moveTo(0.505 * size.width, 0.293 * size.height);
    p.lineTo(0.504 * size.width, 0.286 * size.height);
    p.moveTo(0.513 * size.width, 0.294 * size.height);
    p.lineTo(0.514 * size.width, 0.287 * size.height);
    return p;
  }

  void _paintCardiovascular(
    Canvas canvas,
    Size size,
    OrganSystemConfig config,
    double intensity,
  ) {
    final Path heartPath = buildHeartChamberPath(size);
    final Path vesselsPath = buildHeartGreatVesselsPath(size);

    _paintVolumetricVesselPath(
      canvas: canvas,
      size: size,
      path: vesselsPath,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      strokeWidthNorm: 0.0115,
      intensity: intensity,
      blurFactor: 0.65,
      tintAlpha: 0.90,
      screenAlpha: 0.34,
    );

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: heartPath,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.516, 0.334),
      coreRadiusNormX: 0.048,
      intensity: intensity,
      tintBlurNorm: 0.0065,
      coreBlurNorm: 0.013,
      auraBlurNorm: 0.020,
      tintAlpha: 0.96,
      chromaBoostAlpha: 0.36,
      corePeakAlpha: 0.50,
      auraAlpha: 0.13,
    );
  }

  // ===========================================================================
  // 2. NERVOUS (Cerebral Hemispheres inside skull + Descending Brainstem)
  // ===========================================================================
  void _paintNervous(
    Canvas canvas,
    Size size,
    OrganSystemConfig config,
    double intensity,
  ) {
    // Left cerebral hemisphere (viewer's left)
    final leftHemi = Path()
      ..moveTo(0.496 * size.width, 0.138 * size.height)
      ..cubicTo(
        0.472 * size.width, 0.137 * size.height,
        0.453 * size.width, 0.148 * size.height,
        0.454 * size.width, 0.165 * size.height,
      )
      ..cubicTo(
        0.455 * size.width, 0.176 * size.height,
        0.470 * size.width, 0.181 * size.height,
        0.496 * size.width, 0.177 * size.height,
      )
      ..close();

    // Right cerebral hemisphere (viewer's right)
    final rightHemi = Path()
      ..moveTo(0.504 * size.width, 0.138 * size.height)
      ..cubicTo(
        0.528 * size.width, 0.137 * size.height,
        0.547 * size.width, 0.148 * size.height,
        0.546 * size.width, 0.165 * size.height,
      )
      ..cubicTo(
        0.545 * size.width, 0.176 * size.height,
        0.530 * size.width, 0.181 * size.height,
        0.504 * size.width, 0.177 * size.height,
      )
      ..close();

    // Descending brainstem & upper cervical cord (kept subtle behind lower face/neck
    // so it never illuminates the nose tip or thyroid cartilage)
    final brainstem = Path()
      ..moveTo(0.500 * size.width, 0.178 * size.height)
      ..cubicTo(
        0.500 * size.width, 0.194 * size.height,
        0.500 * size.width, 0.212 * size.height,
        0.500 * size.width, 0.228 * size.height,
      );

    _paintVolumetricVesselPath(
      canvas: canvas,
      size: size,
      path: brainstem,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      strokeWidthNorm: 0.009,
      intensity: intensity,
      blurFactor: 1.0,
      tintAlpha: 0.55,
      screenAlpha: 0.16,
    );

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: leftHemi,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.478, 0.157),
      coreRadiusNormX: 0.036,
      intensity: intensity,
      tintBlurNorm: 0.006,
      coreBlurNorm: 0.012,
      auraBlurNorm: 0.020,
      tintAlpha: 0.96,
      chromaBoostAlpha: 0.34,
      corePeakAlpha: 0.48,
      auraAlpha: 0.14,
    );

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: rightHemi,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.522, 0.157),
      coreRadiusNormX: 0.036,
      intensity: intensity,
      tintBlurNorm: 0.006,
      coreBlurNorm: 0.012,
      auraBlurNorm: 0.020,
      tintAlpha: 0.96,
      chromaBoostAlpha: 0.34,
      corePeakAlpha: 0.48,
      auraAlpha: 0.14,
    );
  }

  // ===========================================================================
  // 3. RESPIRATORY (Both Lungs + Trachea + Bronchi, Heart strictly excluded)
  // ===========================================================================
  void _paintRespiratory(
    Canvas canvas,
    Size size,
    OrganSystemConfig config,
    double intensity,
  ) {
    final heartExclusion = _buildHeartExclusionMask(size);

    // Right lung (viewer's left)
    final rightLungRaw = Path()
      ..moveTo(0.468 * size.width, 0.273 * size.height)
      ..cubicTo(
        0.436 * size.width, 0.281 * size.height,
        0.408 * size.width, 0.312 * size.height,
        0.402 * size.width, 0.348 * size.height,
      )
      ..cubicTo(
        0.401 * size.width, 0.366 * size.height,
        0.406 * size.width, 0.380 * size.height,
        0.415 * size.width, 0.376 * size.height,
      )
      ..cubicTo(
        0.432 * size.width, 0.360 * size.height,
        0.456 * size.width, 0.354 * size.height,
        0.474 * size.width, 0.352 * size.height,
      )
      ..cubicTo(
        0.480 * size.width, 0.330 * size.height,
        0.480 * size.width, 0.296 * size.height,
        0.468 * size.width, 0.273 * size.height,
      )
      ..close();

    // Left lung (viewer's right)
    final leftLungRaw = Path()
      ..moveTo(0.534 * size.width, 0.274 * size.height)
      ..cubicTo(
        0.566 * size.width, 0.283 * size.height,
        0.592 * size.width, 0.315 * size.height,
        0.596 * size.width, 0.352 * size.height,
      )
      ..cubicTo(
        0.597 * size.width, 0.370 * size.height,
        0.592 * size.width, 0.382 * size.height,
        0.582 * size.width, 0.376 * size.height,
      )
      ..cubicTo(
        0.566 * size.width, 0.362 * size.height,
        0.548 * size.width, 0.358 * size.height,
        0.536 * size.width, 0.356 * size.height,
      )
      ..cubicTo(
        0.548 * size.width, 0.344 * size.height,
        0.546 * size.width, 0.318 * size.height,
        0.530 * size.width, 0.300 * size.height,
      )
      ..cubicTo(
        0.525 * size.width, 0.289 * size.height,
        0.526 * size.width, 0.279 * size.height,
        0.534 * size.width, 0.274 * size.height,
      )
      ..close();

    // Guarantee central cardiac zone remains completely untouched
    final rightLung = Path.combine(
      PathOperation.difference,
      rightLungRaw,
      heartExclusion,
    );
    final leftLung = Path.combine(
      PathOperation.difference,
      leftLungRaw,
      heartExclusion,
    );

    // Trachea & main bronchial tree
    final tracheaBronchi = Path()
      ..moveTo(0.500 * size.width, 0.256 * size.height)
      ..lineTo(0.500 * size.width, 0.302 * size.height)
      // Right main bronchus & lobar branches (viewer's left)
      ..moveTo(0.497 * size.width, 0.301 * size.height)
      ..quadraticBezierTo(
        0.474 * size.width, 0.310 * size.height,
        0.452 * size.width, 0.316 * size.height,
      )
      ..moveTo(0.464 * size.width, 0.312 * size.height)
      ..lineTo(0.436 * size.width, 0.306 * size.height)
      ..moveTo(0.464 * size.width, 0.313 * size.height)
      ..lineTo(0.434 * size.width, 0.334 * size.height)
      // Left main bronchus & lobar branches (viewer's right)
      ..moveTo(0.504 * size.width, 0.301 * size.height)
      ..quadraticBezierTo(
        0.532 * size.width, 0.309 * size.height,
        0.556 * size.width, 0.315 * size.height,
      )
      ..moveTo(0.546 * size.width, 0.312 * size.height)
      ..lineTo(0.568 * size.width, 0.304 * size.height)
      ..moveTo(0.546 * size.width, 0.314 * size.height)
      ..lineTo(0.570 * size.width, 0.336 * size.height);

    // Paint right & left lung volumetric fills
    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: rightLung,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.436, 0.326),
      coreRadiusNormX: 0.056,
      intensity: intensity,
      tintBlurNorm: 0.007,
      coreBlurNorm: 0.015,
      auraBlurNorm: 0.022,
      tintAlpha: 0.90,
      chromaBoostAlpha: 0.22,
      corePeakAlpha: 0.44,
      auraAlpha: 0.11,
    );

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: leftLung,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.566, 0.328),
      coreRadiusNormX: 0.054,
      intensity: intensity,
      tintBlurNorm: 0.007,
      coreBlurNorm: 0.015,
      auraBlurNorm: 0.022,
      tintAlpha: 0.90,
      chromaBoostAlpha: 0.22,
      corePeakAlpha: 0.44,
      auraAlpha: 0.11,
    );

    // Delicate glowing trachea & bronchi (clipped outside heart exclusion)
    canvas.save();
    final Path clipOutsideHeart = Path.combine(
      PathOperation.difference,
      Path()..addRect(Offset.zero & size),
      heartExclusion,
    );
    canvas.clipPath(clipOutsideHeart);
    _paintVolumetricVesselPath(
      canvas: canvas,
      size: size,
      path: tracheaBronchi,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      strokeWidthNorm: 0.0085,
      intensity: intensity,
      blurFactor: 0.75,
      tintAlpha: 0.88,
      screenAlpha: 0.42,
    );
    canvas.restore();
  }

  // ===========================================================================
  // 4. ENDOCRINE (Symmetric Thyroid Butterfly at base of neck over trachea)
  // ===========================================================================
  void _paintEndocrine(
    Canvas canvas,
    Size size,
    OrganSystemConfig config,
    double intensity,
  ) {
    final thyroidButterfly = Path()
      // Left lobe upper pole
      ..moveTo(0.489 * size.width, 0.236 * size.height)
      ..cubicTo(
        0.481 * size.width, 0.240 * size.height,
        0.482 * size.width, 0.256 * size.height,
        0.491 * size.width, 0.260 * size.height,
      )
      // Lower isthmus arch
      ..cubicTo(
        0.496 * size.width, 0.260 * size.height,
        0.497 * size.width, 0.254 * size.height,
        0.500 * size.width, 0.254 * size.height,
      )
      ..cubicTo(
        0.503 * size.width, 0.254 * size.height,
        0.504 * size.width, 0.260 * size.height,
        0.509 * size.width, 0.260 * size.height,
      )
      // Right lobe outer wing
      ..cubicTo(
        0.518 * size.width, 0.256 * size.height,
        0.519 * size.width, 0.240 * size.height,
        0.511 * size.width, 0.236 * size.height,
      )
      // Upper isthmus notch
      ..cubicTo(
        0.505 * size.width, 0.237 * size.height,
        0.504 * size.width, 0.245 * size.height,
        0.500 * size.width, 0.245 * size.height,
      )
      ..cubicTo(
        0.496 * size.width, 0.245 * size.height,
        0.495 * size.width, 0.237 * size.height,
        0.489 * size.width, 0.236 * size.height,
      )
      ..close();

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: thyroidButterfly,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.500, 0.248),
      coreRadiusNormX: 0.028,
      intensity: intensity,
      tintBlurNorm: 0.005,
      coreBlurNorm: 0.011,
      auraBlurNorm: 0.018,
      tintAlpha: 0.98,
      chromaBoostAlpha: 0.36,
      corePeakAlpha: 0.52,
      auraAlpha: 0.16,
    );
  }

  // ===========================================================================
  // 5. GI TRACT (Liver + Stomach + Colon & Small Intestine Loops)
  // ===========================================================================
  void _paintGiTract(
    Canvas canvas,
    Size size,
    OrganSystemConfig config,
    double intensity,
  ) {
    // Liver wedge (upper right abdomen / viewer's left)
    final liverPath = Path()
      ..moveTo(0.448 * size.width, 0.360 * size.height)
      ..cubicTo(
        0.422 * size.width, 0.362 * size.height,
        0.409 * size.width, 0.382 * size.height,
        0.415 * size.width, 0.410 * size.height,
      )
      ..cubicTo(
        0.436 * size.width, 0.405 * size.height,
        0.466 * size.width, 0.391 * size.height,
        0.496 * size.width, 0.382 * size.height,
      )
      ..cubicTo(
        0.520 * size.width, 0.376 * size.height,
        0.542 * size.width, 0.375 * size.height,
        0.545 * size.width, 0.368 * size.height,
      )
      ..cubicTo(
        0.524 * size.width, 0.362 * size.height,
        0.484 * size.width, 0.358 * size.height,
        0.448 * size.width, 0.360 * size.height,
      )
      ..close();

    // Stomach J-curve tucked beneath left liver lobe
    final stomachPath = Path()
      ..moveTo(0.522 * size.width, 0.374 * size.height)
      ..cubicTo(
        0.556 * size.width, 0.374 * size.height,
        0.568 * size.width, 0.394 * size.height,
        0.552 * size.width, 0.412 * size.height,
      )
      ..cubicTo(
        0.532 * size.width, 0.421 * size.height,
        0.494 * size.width, 0.418 * size.height,
        0.474 * size.width, 0.408 * size.height,
      )
      ..cubicTo(
        0.470 * size.width, 0.398 * size.height,
        0.492 * size.width, 0.394 * size.height,
        0.506 * size.width, 0.390 * size.height,
      )
      ..cubicTo(
        0.514 * size.width, 0.384 * size.height,
        0.514 * size.width, 0.377 * size.height,
        0.522 * size.width, 0.374 * size.height,
      )
      ..close();

    // Colon frame + small intestine coils + sigmoid/rectum
    final bowelPath = Path()
      ..moveTo(0.422 * size.width, 0.418 * size.height)
      ..cubicTo(
        0.464 * size.width, 0.420 * size.height,
        0.532 * size.width, 0.420 * size.height,
        0.568 * size.width, 0.413 * size.height,
      )
      ..cubicTo(
        0.584 * size.width, 0.424 * size.height,
        0.584 * size.width, 0.468 * size.height,
        0.574 * size.width, 0.492 * size.height,
      )
      ..cubicTo(
        0.558 * size.width, 0.506 * size.height,
        0.530 * size.width, 0.506 * size.height,
        0.516 * size.width, 0.514 * size.height,
      )
      ..cubicTo(
        0.512 * size.width, 0.530 * size.height,
        0.506 * size.width, 0.548 * size.height,
        0.499 * size.width, 0.550 * size.height,
      )
      ..cubicTo(
        0.492 * size.width, 0.544 * size.height,
        0.486 * size.width, 0.518 * size.height,
        0.486 * size.width, 0.500 * size.height,
      )
      ..cubicTo(
        0.466 * size.width, 0.492 * size.height,
        0.440 * size.width, 0.494 * size.height,
        0.426 * size.width, 0.488 * size.height,
      )
      ..cubicTo(
        0.414 * size.width, 0.476 * size.height,
        0.414 * size.width, 0.436 * size.height,
        0.422 * size.width, 0.418 * size.height,
      )
      ..close();

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: liverPath,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.456, 0.378),
      coreRadiusNormX: 0.064,
      intensity: intensity,
      tintBlurNorm: 0.008,
      coreBlurNorm: 0.016,
      auraBlurNorm: 0.022,
      tintAlpha: 0.94,
      chromaBoostAlpha: 0.30,
      corePeakAlpha: 0.44,
      auraAlpha: 0.11,
    );

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: stomachPath,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.526, 0.398),
      coreRadiusNormX: 0.048,
      intensity: intensity,
      tintBlurNorm: 0.007,
      coreBlurNorm: 0.014,
      auraBlurNorm: 0.020,
      tintAlpha: 0.95,
      chromaBoostAlpha: 0.32,
      corePeakAlpha: 0.48,
      auraAlpha: 0.12,
    );

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: bowelPath,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.498, 0.452),
      coreRadiusNormX: 0.088,
      intensity: intensity,
      tintBlurNorm: 0.009,
      coreBlurNorm: 0.018,
      auraBlurNorm: 0.024,
      tintAlpha: 0.92,
      chromaBoostAlpha: 0.28,
      corePeakAlpha: 0.44,
      auraAlpha: 0.10,
    );
  }

  // ===========================================================================
  // 6. RENAL (Symmetric Bean-Shaped Kidneys + Ureters with Deep ~30% Extra Blur)
  // ===========================================================================
  static Path _buildBeanKidneyPath(
    Size size, {
    required Offset centerNorm,
    required bool isLeftSideOfScreen,
  }) {
    final double cx = centerNorm.dx * size.width;
    final double cy = centerNorm.dy * size.height;
    final double rx = 0.024 * size.width;
    final double ry = 0.029 * size.height;
    final double dir = isLeftSideOfScreen ? 1.0 : -1.0;

    return Path()
      // Top pole
      ..moveTo(cx - dir * rx * 0.15, cy - ry)
      // Outer convex lateral border
      ..cubicTo(
        cx - dir * rx * 1.15, cy - ry * 0.85,
        cx - dir * rx * 1.15, cy + ry * 0.85,
        cx - dir * rx * 0.15, cy + ry,
      )
      // Inferior pole curving into concave medial hilum
      ..cubicTo(
        cx + dir * rx * 0.72, cy + ry * 0.92,
        cx + dir * rx * 0.75, cy + ry * 0.38,
        cx + dir * rx * 0.34, cy + ry * 0.12,
      )
      // Renal hilum indentation
      ..cubicTo(
        cx + dir * rx * 0.22, cy,
        cx + dir * rx * 0.22, cy - ry * 0.05,
        cx + dir * rx * 0.34, cy - ry * 0.16,
      )
      // Upper medial border back to top pole
      ..cubicTo(
        cx + dir * rx * 0.75, cy - ry * 0.42,
        cx + dir * rx * 0.72, cy - ry * 0.92,
        cx - dir * rx * 0.15, cy - ry,
      )
      ..close();
  }

  void _paintRenal(
    Canvas canvas,
    Size size,
    OrganSystemConfig config,
    double intensity,
  ) {
    final rightKidney = _buildBeanKidneyPath(
      size,
      centerNorm: const Offset(0.450, 0.422),
      isLeftSideOfScreen: true,
    );
    final leftKidney = _buildBeanKidneyPath(
      size,
      centerNorm: const Offset(0.550, 0.412),
      isLeftSideOfScreen: false,
    );

    // Delicate retroperitoneal ureters descending smoothly toward pelvis
    final ureters = Path()
      ..moveTo(0.460 * size.width, 0.425 * size.height)
      ..cubicTo(
        0.474 * size.width, 0.452 * size.height,
        0.478 * size.width, 0.482 * size.height,
        0.488 * size.width, 0.508 * size.height,
      )
      ..moveTo(0.540 * size.width, 0.415 * size.height)
      ..cubicTo(
        0.526 * size.width, 0.445 * size.height,
        0.522 * size.width, 0.480 * size.height,
        0.512 * size.width, 0.508 * size.height,
      );

    // Extra soft blur (+30%) conveys deep retroperitoneal placement behind GI tract
    _paintVolumetricVesselPath(
      canvas: canvas,
      size: size,
      path: ureters,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      strokeWidthNorm: 0.0075,
      intensity: intensity,
      blurFactor: 1.35,
      tintAlpha: 0.82,
      screenAlpha: 0.34,
    );

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: rightKidney,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.448, 0.422),
      coreRadiusNormX: 0.036,
      intensity: intensity,
      tintBlurNorm: 0.012,
      coreBlurNorm: 0.022,
      auraBlurNorm: 0.034,
      tintAlpha: 0.92,
      chromaBoostAlpha: 0.28,
      corePeakAlpha: 0.48,
      auraAlpha: 0.16,
    );

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: leftKidney,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.552, 0.412),
      coreRadiusNormX: 0.036,
      intensity: intensity,
      tintBlurNorm: 0.012,
      coreBlurNorm: 0.022,
      auraBlurNorm: 0.034,
      tintAlpha: 0.92,
      chromaBoostAlpha: 0.28,
      corePeakAlpha: 0.48,
      auraAlpha: 0.16,
    );
  }

  // ===========================================================================
  // 7. MUSCULOSKELETAL (Femurs, Tibias/Fibulas + Luminous Knee Joint Accents)
  // ===========================================================================
  void _paintMusculoskeletal(
    Canvas canvas,
    Size size,
    OrganSystemConfig config,
    double intensity,
  ) {
    // Primary femoral & tibial shafts traced directly along `04_pelvis_legs_msk.png`
    final bonesPath = Path()
      // Left leg on screen (anatomical right): greater trochanter -> femur -> tibia -> ankle
      ..moveTo(0.410 * size.width, 0.534 * size.height)
      ..cubicTo(
        0.418 * size.width, 0.585 * size.height,
        0.425 * size.width, 0.646 * size.height,
        0.427 * size.width, 0.696 * size.height,
      )
      ..moveTo(0.427 * size.width, 0.720 * size.height)
      ..cubicTo(
        0.428 * size.width, 0.768 * size.height,
        0.428 * size.width, 0.822 * size.height,
        0.426 * size.width, 0.876 * size.height,
      )
      // Right leg on screen (anatomical left): greater trochanter -> femur -> tibia -> ankle
      ..moveTo(0.590 * size.width, 0.534 * size.height)
      ..cubicTo(
        0.582 * size.width, 0.585 * size.height,
        0.575 * size.width, 0.646 * size.height,
        0.573 * size.width, 0.696 * size.height,
      )
      ..moveTo(0.573 * size.width, 0.720 * size.height)
      ..cubicTo(
        0.572 * size.width, 0.768 * size.height,
        0.572 * size.width, 0.822 * size.height,
        0.574 * size.width, 0.876 * size.height,
      );

    // Secondary fibular shafts & femoral necks
    final secondaryBonesPath = Path()
      ..moveTo(0.412 * size.width, 0.730 * size.height)
      ..lineTo(0.416 * size.width, 0.868 * size.height)
      ..moveTo(0.588 * size.width, 0.730 * size.height)
      ..lineTo(0.584 * size.width, 0.868 * size.height)
      ..moveTo(0.410 * size.width, 0.534 * size.height)
      ..lineTo(0.436 * size.width, 0.526 * size.height)
      ..moveTo(0.590 * size.width, 0.534 * size.height)
      ..lineTo(0.564 * size.width, 0.526 * size.height);

    // Crisp X-ray pearl shafts (BlendMode.color desaturates cyan -> pure bone pearl,
    // BlendMode.screen lifts radiographic bone luminance)
    _paintVolumetricVesselPath(
      canvas: canvas,
      size: size,
      path: bonesPath,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      strokeWidthNorm: 0.024,
      intensity: intensity,
      blurFactor: 0.85,
      tintAlpha: 0.96,
      screenAlpha: 0.50,
    );

    _paintVolumetricVesselPath(
      canvas: canvas,
      size: size,
      path: secondaryBonesPath,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      strokeWidthNorm: 0.011,
      intensity: intensity,
      blurFactor: 0.80,
      tintAlpha: 0.88,
      screenAlpha: 0.36,
    );

    // Distinct radiographic X-ray pearl highlights on BOTH knee joints & patellae
    final leftKneeJoint = Path()
      ..addOval(
        Rect.fromCenter(
          center: _pt(size, 0.427, 0.708),
          width: 0.052 * size.width,
          height: 0.036 * size.height,
        ),
      );
    final rightKneeJoint = Path()
      ..addOval(
        Rect.fromCenter(
          center: _pt(size, 0.575, 0.708),
          width: 0.052 * size.width,
          height: 0.036 * size.height,
        ),
      );

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: leftKneeJoint,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.427, 0.708),
      coreRadiusNormX: 0.044,
      intensity: intensity,
      tintBlurNorm: 0.008,
      coreBlurNorm: 0.015,
      auraBlurNorm: 0.028,
      tintAlpha: 0.96,
      chromaBoostAlpha: 0.24,
      corePeakAlpha: 0.55,
      auraAlpha: 0.24,
    );

    _paintVolumetricOrganRegion(
      canvas: canvas,
      size: size,
      path: rightKneeJoint,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      coreCenterNorm: const Offset(0.575, 0.708),
      coreRadiusNormX: 0.044,
      intensity: intensity,
      tintBlurNorm: 0.008,
      coreBlurNorm: 0.015,
      auraBlurNorm: 0.028,
      tintAlpha: 0.96,
      chromaBoostAlpha: 0.24,
      corePeakAlpha: 0.55,
      auraAlpha: 0.24,
    );

    // Subtle crisp patella center specular highlight
    for (final knee in const <Offset>[
      Offset(0.427, 0.708),
      Offset(0.575, 0.708),
    ]) {
      _paintRadialBiolumAccent(
        canvas: canvas,
        size: size,
        centerNorm: knee,
        radiusNormX: 0.024,
        baseColor: config.anatomicalGlowBaseColor,
        coreColor: config.anatomicalGlowCoreColor,
        intensity: intensity,
        peakAlpha: 0.46,
        blurNorm: 0.010,
      );
    }
  }

  // ===========================================================================
  // 8. IMMUNE & BLOOD (Branched Vascular & Lymphatic Network, wide focus)
  // ===========================================================================
  void _paintImmuneBlood(
    Canvas canvas,
    Size size,
    OrganSystemConfig config,
    double intensity,
  ) {
    // Primary central aorta / vena cava + iliac / femoral trunks
    final primaryVessels = Path()
      // Descending thoracic & abdominal aorta / IVC trunk
      ..moveTo(0.498 * size.width, 0.275 * size.height)
      ..lineTo(0.498 * size.width, 0.490 * size.height)
      // Left cervical/carotid vessels
      ..moveTo(0.486 * size.width, 0.280 * size.height)
      ..quadraticBezierTo(
        0.480 * size.width, 0.256 * size.height,
        0.474 * size.width, 0.232 * size.height,
      )
      // Right cervical/carotid vessels
      ..moveTo(0.514 * size.width, 0.280 * size.height)
      ..quadraticBezierTo(
        0.520 * size.width, 0.256 * size.height,
        0.526 * size.width, 0.232 * size.height,
      )
      // Left arm subclavian -> axillary -> brachial -> radial/ulnar (viewer's left)
      ..moveTo(0.486 * size.width, 0.278 * size.height)
      ..cubicTo(
        0.422 * size.width, 0.272 * size.height,
        0.366 * size.width, 0.284 * size.height,
        0.348 * size.width, 0.328 * size.height,
      )
      ..cubicTo(
        0.332 * size.width, 0.378 * size.height,
        0.308 * size.width, 0.440 * size.height,
        0.270 * size.width, 0.518 * size.height,
      )
      // Right arm subclavian -> axillary -> brachial -> radial/ulnar (viewer's right)
      ..moveTo(0.514 * size.width, 0.278 * size.height)
      ..cubicTo(
        0.578 * size.width, 0.272 * size.height,
        0.634 * size.width, 0.284 * size.height,
        0.652 * size.width, 0.328 * size.height,
      )
      ..cubicTo(
        0.668 * size.width, 0.378 * size.height,
        0.692 * size.width, 0.440 * size.height,
        0.730 * size.width, 0.518 * size.height,
      )
      // Left iliac -> femoral -> saphenous trunk (viewer's left)
      ..moveTo(0.494 * size.width, 0.486 * size.height)
      ..cubicTo(
        0.464 * size.width, 0.512 * size.height,
        0.452 * size.width, 0.546 * size.height,
        0.448 * size.width, 0.594 * size.height,
      )
      ..cubicTo(
        0.446 * size.width, 0.642 * size.height,
        0.440 * size.width, 0.684 * size.height,
        0.432 * size.width, 0.724 * size.height,
      )
      // Right iliac -> femoral -> saphenous trunk (viewer's right)
      ..moveTo(0.506 * size.width, 0.486 * size.height)
      ..cubicTo(
        0.536 * size.width, 0.512 * size.height,
        0.548 * size.width, 0.546 * size.height,
        0.552 * size.width, 0.594 * size.height,
      )
      ..cubicTo(
        0.554 * size.width, 0.642 * size.height,
        0.560 * size.width, 0.684 * size.height,
        0.568 * size.width, 0.724 * size.height,
      );

    // Secondary collateral femoral & forearm branches
    final secondaryBranches = Path()
      ..moveTo(0.450 * size.width, 0.556 * size.height)
      ..quadraticBezierTo(
        0.422 * size.width, 0.578 * size.height,
        0.402 * size.width, 0.614 * size.height,
      )
      ..moveTo(0.550 * size.width, 0.556 * size.height)
      ..quadraticBezierTo(
        0.578 * size.width, 0.578 * size.height,
        0.598 * size.width, 0.614 * size.height,
      )
      ..moveTo(0.324 * size.width, 0.402 * size.height)
      ..lineTo(0.286 * size.width, 0.514 * size.height)
      ..moveTo(0.676 * size.width, 0.402 * size.height)
      ..lineTo(0.714 * size.width, 0.514 * size.height);

    _paintVolumetricVesselPath(
      canvas: canvas,
      size: size,
      path: primaryVessels,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      strokeWidthNorm: 0.0115,
      intensity: intensity,
      blurFactor: 1.0,
      tintAlpha: 0.94,
      screenAlpha: 0.42,
    );

    _paintVolumetricVesselPath(
      canvas: canvas,
      size: size,
      path: secondaryBranches,
      baseColor: config.anatomicalGlowBaseColor,
      coreColor: config.anatomicalGlowCoreColor,
      strokeWidthNorm: 0.007,
      intensity: intensity,
      blurFactor: 0.95,
      tintAlpha: 0.84,
      screenAlpha: 0.30,
    );

    // Subtle lymphatic/vascular nodal highlights (inguinal & axillary junctions)
    for (final node in const <Offset>[
      Offset(0.452, 0.535),
      Offset(0.548, 0.535),
      Offset(0.374, 0.300),
      Offset(0.626, 0.300),
    ]) {
      _paintRadialBiolumAccent(
        canvas: canvas,
        size: size,
        centerNorm: node,
        radiusNormX: 0.024,
        baseColor: config.anatomicalGlowBaseColor,
        coreColor: config.anatomicalGlowCoreColor,
        intensity: intensity,
        peakAlpha: 0.38,
        blurNorm: 0.012,
      );
    }
  }

  @override
  bool shouldRepaint(covariant OrganGlowPainter oldDelegate) {
    return oldDelegate.activeSystem != activeSystem ||
        (oldDelegate.glowIntensity - glowIntensity).abs() > 0.001;
  }
}
