import 'dart:math' as math;

import 'package:flutter/foundation.dart';

/// A single directional seek, calculated from monotonic elapsed time.
@immutable
final class PlayerSeekState {
  static const hold = Duration(milliseconds: 310);
  static const group = Duration(milliseconds: 160);
  static const echo = Duration(milliseconds: 410);
  static const movement = Duration(milliseconds: 165);

  final double duration;
  final double origin;
  final double base;
  final double step;
  final double from;
  final int direction;
  final Duration startedAt;
  final Duration lead;

  const PlayerSeekState._({
    required this.duration,
    required this.origin,
    required this.base,
    required this.step,
    required this.from,
    required this.direction,
    required this.startedAt,
    required this.lead,
  });

  factory PlayerSeekState.start({
    required double duration,
    required double position,
    required int direction,
    required Duration now,
    double? origin,
    double? base,
    double? shown,
    bool recognized = false,
  }) {
    assert(duration.isFinite && duration > 0);
    assert(direction == -1 || direction == 1);
    final bounded = position.clamp(0.0, duration);
    return PlayerSeekState._(
      duration: duration,
      origin: origin ?? bounded,
      base: base ?? bounded,
      step: (bounded + direction * 10).clamp(0.0, duration),
      from: shown ?? bounded,
      direction: direction,
      startedAt: now,
      lead: recognized ? hold : Duration.zero,
    );
  }

  Duration elapsedAt(Duration now) => now > startedAt ? now - startedAt : Duration.zero;

  bool isShortAt(Duration now) => elapsedAt(now) + lead < hold;

  double targetAt(Duration now) {
    final elapsedMs = (elapsedAt(now) + lead).inMicroseconds / 1000;
    final t = math.max<double>(0, (elapsedMs - hold.inMilliseconds) / 1000);
    final peak = math.min<double>(duration * .15, 900);
    final normal = math.min<double>(180, peak);
    final low = math.min<double>(8, normal * .4);
    final rise = 3.3 + math.min(duration / 450, 3.2);
    final start = low * (t < .24 ? t * t / .48 : t - .12);
    final travel = start + (normal - low) * _area(t, .35, rise) + (peak - normal) * _area(t, 2.5, 4.35);
    return (step + direction * travel).clamp(0.0, duration);
  }

  double shownAt(Duration now, {bool reducedMotion = false}) {
    final target = targetAt(now);
    if (reducedMotion) return target;
    final progress = (elapsedAt(now).inMicroseconds / movement.inMicroseconds).clamp(0.0, 1.0);
    final remaining = 1 - progress;
    return from + (target - from) * (1 - remaining * remaining * remaining);
  }

  PlayerSeekState reverse(Duration now) => PlayerSeekState.start(
    duration: duration,
    position: targetAt(now),
    direction: -direction,
    now: now,
    origin: origin,
    base: base,
    shown: shownAt(now),
    recognized: !isShortAt(now),
  );

  static double _area(double time, double delay, double rise) {
    final run = math.max<double>(0, time - delay);
    final u = math.min<double>(1, run / rise);
    return rise * u * u * u * (1 - u / 2) + math.max<double>(0, run - rise);
  }
}
