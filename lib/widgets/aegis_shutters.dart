import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/scheduler.dart';
import 'package:flutter/services.dart';

/// Reusable Aegis Obsidian Shutters transition overlay (NEO-03).
///
/// Renders two opaque `#080B10` panels (50% top / 50% bottom) with glowing 2px
/// `#2CE8F5` meeting edges (`blurRadius: 12`, opacity `0.45`) in the root
/// [Overlay] (`rootOverlay: true`).
///
/// Timeline:
/// - Close: 220 ms (`Curves.easeInCubic`) with [AbsorbPointer] blocking input.
/// - Hold closed: `HapticFeedback.mediumImpact()`, minimum 60 ms + full
///   completion of [onClosed] + next rendered frame so the target screen is
///   hydrated and painted behind the shutters before opening.
/// - Open: 260 ms (`Curves.easeOutCubic`), then guaranteed [OverlayEntry]
///   removal and controller disposal in `finally`.
///
/// Hosting the [AnimationController] inside the root overlay widget itself
/// guarantees safe completion even when the caller's widget or route is
/// disposed during [onClosed] (e.g., when `RootGateScreen` swaps `AtlasScreen`
/// for `AnamnesisScreen` or `AnamnesisScreen` for `SmartWatchImportScreen`).
class AegisShutters {
  AegisShutters._();

  static const Color shutterFill = Color(0xFF080B10);
  static const Color cyanEdge = Color(0xFF2CE8F5);
  static const double cyanEdgeThickness = 2.0;
  static const double cyanEdgeGlowOpacity = 0.45;
  static const double cyanEdgeGlowBlurRadius = 12.0;

  static const Duration closeDuration = Duration(milliseconds: 220);
  static const Duration minHoldDuration = Duration(milliseconds: 60);
  static const Duration openDuration = Duration(milliseconds: 260);

  static bool _isTransitioning = false;
  static int _transitionToken = 0;

  /// True while an Aegis Shutters transition overlay is active.
  static bool get isActive => _isTransitioning;

  @visibleForTesting
  static void resetForTesting() {
    _isTransitioning = false;
    _transitionToken++;
  }

  /// Executes a full close -> hold + [onClosed] -> open shutter transition.
  ///
  /// Returns the value produced by [onClosed], or `null` if suppressed by the
  /// re-entrancy guard. If [onClosed] throws, the shutters STILL open cleanly,
  /// remove the [OverlayEntry], unlock input, and rethrow the original error.
  static Future<T?> transition<T>(
    BuildContext context, {
    required Future<T> Function() onClosed,
  }) async {
    if (_isTransitioning) {
      return null;
    }

    final OverlayState? rootOverlay =
        Overlay.maybeOf(context, rootOverlay: true);
    if (rootOverlay == null) {
      return await onClosed();
    }

    _isTransitioning = true;
    final int myToken = ++_transitionToken;
    final GlobalKey<_AegisShuttersOverlayState> overlayKey =
        GlobalKey<_AegisShuttersOverlayState>();
    final Completer<void> mountedCompleter = Completer<void>();

    late final OverlayEntry entry;
    entry = OverlayEntry(
      opaque: false,
      maintainState: true,
      builder: (BuildContext _) => _AegisShuttersOverlay(
        key: overlayKey,
        onMounted: () {
          if (!mountedCompleter.isCompleted) {
            mountedCompleter.complete();
          }
        },
        onUnexpectedDispose: () {
          if (!mountedCompleter.isCompleted) {
            mountedCompleter.complete();
          }
          if (_transitionToken == myToken) {
            _isTransitioning = false;
          }
        },
      ),
    );

    Object? caughtError;
    StackTrace? caughtStack;
    T? result;

    try {
      rootOverlay.insert(entry);
      await mountedCompleter.future.timeout(
        const Duration(milliseconds: 250),
        onTimeout: () {},
      );

      final _AegisShuttersOverlayState? state = overlayKey.currentState;
      if (state != null && state.mounted) {
        await state.closeShutters();
      }

      try {
        HapticFeedback.mediumImpact();
      } catch (_) {}

      final Future<void> minHoldFuture = Future<void>.delayed(minHoldDuration);
      try {
        result = await onClosed();
      } catch (e, st) {
        caughtError = e;
        caughtStack = st;
      }

      await minHoldFuture;
      // Ensure the swapped/hydrated target screen paints at least one frame
      // behind the opaque closed shutters before revealing it.
      await _waitForRenderedFrame();

      final _AegisShuttersOverlayState? openState = overlayKey.currentState;
      if (openState != null && openState.mounted) {
        await openState.openShutters();
      }
    } finally {
      if (entry.mounted) {
        entry.remove();
      }
      if (_transitionToken == myToken) {
        _isTransitioning = false;
      }
    }

    if (caughtError != null) {
      Error.throwWithStackTrace(caughtError, caughtStack ?? StackTrace.current);
    }
    return result;
  }

  static Future<void> _waitForRenderedFrame() {
    final Completer<void> frameCompleter = Completer<void>();
    final SchedulerBinding scheduler = SchedulerBinding.instance;
    scheduler.addPostFrameCallback((_) {
      if (!frameCompleter.isCompleted) {
        frameCompleter.complete();
      }
    });
    scheduler.ensureVisualUpdate();
    return frameCompleter.future.timeout(
      const Duration(milliseconds: 120),
      onTimeout: () {},
    );
  }
}

class _AegisShuttersOverlay extends StatefulWidget {
  const _AegisShuttersOverlay({
    super.key,
    required this.onMounted,
    required this.onUnexpectedDispose,
  });

  final VoidCallback onMounted;
  final VoidCallback onUnexpectedDispose;

  @override
  State<_AegisShuttersOverlay> createState() => _AegisShuttersOverlayState();
}

class _AegisShuttersOverlayState extends State<_AegisShuttersOverlay>
    with SingleTickerProviderStateMixin {
  late final AnimationController _controller;
  late final CurvedAnimation _curvedAnimation;
  late final Animation<Offset> _topSlide;
  late final Animation<Offset> _bottomSlide;

  @override
  void initState() {
    super.initState();
    _controller = AnimationController(
      vsync: this,
      duration: AegisShutters.closeDuration,
      reverseDuration: AegisShutters.openDuration,
    );
    _curvedAnimation = CurvedAnimation(
      parent: _controller,
      curve: Curves.easeInCubic,
      reverseCurve: Curves.easeOutCubic,
    );
    _topSlide = Tween<Offset>(
      begin: const Offset(0.0, -1.0),
      end: Offset.zero,
    ).animate(_curvedAnimation);
    _bottomSlide = Tween<Offset>(
      begin: const Offset(0.0, 1.0),
      end: Offset.zero,
    ).animate(_curvedAnimation);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      widget.onMounted();
    });
  }

  Future<void> closeShutters() async {
    if (!mounted) return;
    try {
      await _controller.forward(from: 0.0).orCancel;
    } on TickerCanceled {
      // Safe exit if overlay is torn down mid-animation.
    }
  }

  Future<void> openShutters() async {
    if (!mounted) return;
    try {
      await _controller.reverse(from: 1.0).orCancel;
    } on TickerCanceled {
      // Safe exit if overlay is torn down mid-animation.
    }
  }

  @override
  void dispose() {
    widget.onUnexpectedDispose();
    _curvedAnimation.dispose();
    _controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return AbsorbPointer(
      key: const Key('aegis_shutters_absorb_pointer'),
      absorbing: true,
      child: Material(
        type: MaterialType.transparency,
        child: LayoutBuilder(
          builder: (BuildContext context, BoxConstraints constraints) {
            final double fullHeight = constraints.maxHeight;
            final double topHeight = (fullHeight / 2.0).ceilToDouble();
            final double bottomHeight =
                (fullHeight - topHeight).clamp(0.0, fullHeight);

            return Stack(
              key: const Key('aegis_shutters_root_overlay'),
              fit: StackFit.expand,
              children: <Widget>[
                // Top shutter panel (50% full height, cyan line on bottom meeting edge)
                Positioned(
                  top: 0.0,
                  left: 0.0,
                  right: 0.0,
                  height: topHeight,
                  child: SlideTransition(
                    key: const Key('aegis_shutters_top_slide'),
                    position: _topSlide,
                    child: Container(
                      key: const Key('aegis_shutters_top_panel'),
                      color: AegisShutters.shutterFill,
                      alignment: Alignment.bottomCenter,
                      child: Container(
                        key: const Key('aegis_shutters_top_cyan_edge'),
                        height: AegisShutters.cyanEdgeThickness,
                        width: double.infinity,
                        decoration: BoxDecoration(
                          color: AegisShutters.cyanEdge,
                          boxShadow: <BoxShadow>[
                            BoxShadow(
                              color: AegisShutters.cyanEdge.withValues(
                                alpha: AegisShutters.cyanEdgeGlowOpacity,
                              ),
                              blurRadius: AegisShutters.cyanEdgeGlowBlurRadius,
                            ),
                          ],
                        ),
                      ),
                    ),
                  ),
                ),

                // Bottom shutter panel (50% full height, cyan line on top meeting edge)
                Positioned(
                  bottom: 0.0,
                  left: 0.0,
                  right: 0.0,
                  height: bottomHeight,
                  child: SlideTransition(
                    key: const Key('aegis_shutters_bottom_slide'),
                    position: _bottomSlide,
                    child: Container(
                      key: const Key('aegis_shutters_bottom_panel'),
                      color: AegisShutters.shutterFill,
                      alignment: Alignment.topCenter,
                      child: Container(
                        key: const Key('aegis_shutters_bottom_cyan_edge'),
                        height: AegisShutters.cyanEdgeThickness,
                        width: double.infinity,
                        decoration: BoxDecoration(
                          color: AegisShutters.cyanEdge,
                          boxShadow: <BoxShadow>[
                            BoxShadow(
                              color: AegisShutters.cyanEdge.withValues(
                                alpha: AegisShutters.cyanEdgeGlowOpacity,
                              ),
                              blurRadius: AegisShutters.cyanEdgeGlowBlurRadius,
                            ),
                          ],
                        ),
                      ),
                    ),
                  ),
                ),
              ],
            );
          },
        ),
      ),
    );
  }
}
