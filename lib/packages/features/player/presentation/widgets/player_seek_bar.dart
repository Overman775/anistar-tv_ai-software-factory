import 'dart:math' as math;

import 'package:flutter/foundation.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import 'player_progress.dart';

/// One coordinate system for the line, pointer input and semantic range.
class PlayerSeekBar extends StatefulWidget {
  const PlayerSeekBar({
    required this.value,
    required this.onPoint,
    required this.onDrag,
    required this.onRelease,
    required this.onCancel,
    this.onIncrease,
    this.onDecrease,
    this.tvScale = 1,
    this.isTv = true,
    this.focused = false,
    super.key,
  });

  final ValueListenable<PlayerSeekVisual> value;
  final ValueChanged<double> onPoint;
  final ValueChanged<double> onDrag;
  final VoidCallback onRelease;
  final VoidCallback onCancel;
  final VoidCallback? onIncrease;
  final VoidCallback? onDecrease;
  final double tvScale;
  final bool isTv;
  final bool focused;

  @override
  State<PlayerSeekBar> createState() => _PlayerSeekBarState();
}

class _PlayerSeekBarState extends State<PlayerSeekBar> {
  int? _pointer;
  double? _downX;
  bool _dragging = false;
  late int _captureGeneration;

  @override
  void initState() {
    super.initState();
    _captureGeneration = widget.value.value.captureGeneration;
    widget.value.addListener(_syncCapture);
  }

  @override
  void didUpdateWidget(covariant PlayerSeekBar oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.value != widget.value) {
      oldWidget.value.removeListener(_syncCapture);
      _pointer = null;
      _downX = null;
      _dragging = false;
      _captureGeneration = widget.value.value.captureGeneration;
      widget.value.addListener(_syncCapture);
    }
  }

  void _syncCapture() {
    final value = widget.value.value;
    if (_captureGeneration != value.captureGeneration || !value.enabled) {
      _captureGeneration = value.captureGeneration;
      _pointer = null;
      _downX = null;
      _dragging = false;
    }
  }

  @override
  void dispose() {
    widget.value.removeListener(_syncCapture);
    super.dispose();
  }

  double _seconds(Offset local, double width, Duration duration) {
    if (width <= 0) return 0;
    return (local.dx / width).clamp(0.0, 1.0) * duration.inMicroseconds / Duration.microsecondsPerSecond;
  }

  @override
  Widget build(BuildContext context) => ValueListenableBuilder<PlayerSeekVisual>(
    valueListenable: widget.value,
    builder: (context, value, _) => LayoutBuilder(
      builder: (context, constraints) {
        final total = value.duration.inMicroseconds;
        final ready = value.enabled && total > 0 && constraints.maxWidth > 0;
        final shown = total > 0 ? (value.shown.inMicroseconds / total).clamp(0.0, 1.0) : 0.0;
        final buffered = total > 0 ? (value.buffered.inMicroseconds / total).clamp(0.0, 1.0) : 0.0;
        final originPosition = value.origin;
        final origin = originPosition == null || total <= 0
            ? null
            : (originPosition.inMicroseconds / total).clamp(0.0, 1.0);
        final height = widget.isTv ? (MediaQuery.sizeOf(context).height * .06).clamp(48.0, 82.0) : 48.0;
        final thumb = widget.isTv ? (MediaQuery.sizeOf(context).height * .0195).clamp(13.0, 26.0) : 12.0;
        final active = value.showTip || (widget.isTv && widget.focused);
        final lineHeight = 4 * widget.tvScale * (active ? 1.55 : 1);
        final thumbSize = thumb * (active ? 1.35 : 1);
        final x = constraints.maxWidth * shown;
        final tipWidth = math.min<double>(160, constraints.maxWidth);
        final targetText = formatPlayerTime(value.target, duration: value.duration);
        String adjustedValue(int deltaSeconds) {
          final micros = (value.target.inMicroseconds + deltaSeconds * Duration.microsecondsPerSecond).clamp(0, total);
          return '${formatPlayerTime(Duration(microseconds: micros), duration: value.duration)} из ${formatPlayerTime(value.duration, duration: value.duration)}';
        }

        return Semantics(
          container: true,
          excludeSemantics: true,
          slider: true,
          enabled: ready,
          label: 'Позиция воспроизведения',
          value: '$targetText из ${formatPlayerTime(value.duration, duration: value.duration)}',
          hint: value.showTip && originPosition != null
              ? formatSeekOffset(value.target, originPosition, value.duration)
              : null,
          onIncrease: ready ? widget.onIncrease : null,
          onDecrease: ready ? widget.onDecrease : null,
          increasedValue: ready && widget.onIncrease != null ? adjustedValue(10) : null,
          decreasedValue: ready && widget.onDecrease != null ? adjustedValue(-10) : null,
          child: GestureDetector(
            behavior: HitTestBehavior.opaque,
            onTap: () {
              if (_pointer == null) _dragging = false;
            },
            child: Listener(
              behavior: HitTestBehavior.opaque,
              onPointerDown: (event) {
                if (!ready || _pointer != null || event.buttons != 1) return;
                _pointer = event.pointer;
                _downX = event.localPosition.dx;
                _dragging = false;
                widget.onPoint(_seconds(event.localPosition, constraints.maxWidth, value.duration));
              },
              onPointerMove: (event) {
                if (event.pointer != _pointer) return;
                final downX = _downX;
                if (downX == null || (!_dragging && (event.localPosition.dx - downX).abs() < 2)) return;
                _dragging = true;
                widget.onDrag(_seconds(event.localPosition, constraints.maxWidth, value.duration));
              },
              onPointerUp: (event) {
                if (event.pointer != _pointer) return;
                final downX = _downX;
                if (downX != null && (_dragging || (event.localPosition.dx - downX).abs() >= 2)) {
                  widget.onDrag(_seconds(event.localPosition, constraints.maxWidth, value.duration));
                }
                _pointer = null;
                _downX = null;
                _dragging = false;
                widget.onRelease();
              },
              onPointerCancel: (event) {
                if (event.pointer != _pointer) return;
                _pointer = null;
                _downX = null;
                _dragging = false;
                widget.onCancel();
              },
              child: SizedBox(
                height: height,
                child: Stack(
                  clipBehavior: Clip.none,
                  alignment: Alignment.centerLeft,
                  children: [
                    Container(key: const ValueKey('player-seek-track'), height: lineHeight, color: AppPalette.outline),
                    FractionallySizedBox(
                      widthFactor: buffered,
                      child: Container(height: lineHeight, color: Colors.white54),
                    ),
                    FractionallySizedBox(
                      widthFactor: shown,
                      child: Container(height: lineHeight, color: AppPalette.primary),
                    ),
                    if (origin != null && value.showTip)
                      Positioned(
                        left: (constraints.maxWidth * origin - 1).clamp(
                          0.0,
                          math.max<double>(0, constraints.maxWidth - 2),
                        ),
                        child: Container(width: 2, height: 12, color: Colors.white),
                      ),
                    Positioned(
                      left: x - thumbSize / 2,
                      child: Container(
                        key: const ValueKey('player-seek-thumb'),
                        width: thumbSize,
                        height: thumbSize,
                        decoration: BoxDecoration(
                          color: AppPalette.primary,
                          shape: BoxShape.circle,
                          boxShadow: active
                              ? [BoxShadow(color: AppPalette.primary.withValues(alpha: .2), spreadRadius: 5)]
                              : null,
                        ),
                      ),
                    ),
                    if (value.showTip)
                      Positioned(
                        left: (x - tipWidth / 2).clamp(0.0, constraints.maxWidth - tipWidth),
                        bottom: height,
                        width: tipWidth,
                        child: DecoratedBox(
                          decoration: BoxDecoration(
                            color: AppPalette.playerBackground.withValues(alpha: .94),
                            borderRadius: const BorderRadius.all(Radius.circular(10)),
                            border: const Border.fromBorderSide(BorderSide(color: Colors.white24)),
                          ),
                          child: Padding(
                            padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                            child: Wrap(
                              alignment: WrapAlignment.center,
                              crossAxisAlignment: WrapCrossAlignment.center,
                              spacing: 8,
                              children: [
                                Text(
                                  targetText,
                                  textAlign: TextAlign.center,
                                  style: const TextStyle(color: AppPalette.playerText),
                                ),
                                if (originPosition != null)
                                  Text(
                                    formatSeekOffset(value.target, originPosition, value.duration),
                                    textAlign: TextAlign.center,
                                    style: const TextStyle(color: AppPalette.primary),
                                  ),
                              ],
                            ),
                          ),
                        ),
                      ),
                  ],
                ),
              ),
            ),
          ),
        );
      },
    ),
  );
}

/// Render-only snapshot; native positions and gesture state stay with the player.
@immutable
final class PlayerSeekVisual {
  const PlayerSeekVisual({
    required this.duration,
    required this.target,
    required this.shown,
    required this.buffered,
    this.origin,
    this.showTip = false,
    this.enabled = true,
    this.scrubbing = false,
    this.captureGeneration = 0,
  });

  final Duration duration;
  final Duration target;
  final Duration shown;
  final Duration buffered;
  final Duration? origin;
  final bool showTip;
  final bool enabled;
  final bool scrubbing;
  final int captureGeneration;
}

class PlayerBufferIndicator extends StatelessWidget {
  const PlayerBufferIndicator({super.key});

  @override
  Widget build(BuildContext context) => Semantics(
    label: 'Буферизация видео',
    liveRegion: true,
    child: const ExcludeSemantics(
      child: SizedBox.square(dimension: 16, child: CircularProgressIndicator(strokeWidth: 2)),
    ),
  );
}
