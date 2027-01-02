import 'player_seek_queue.dart';
import 'player_seek_state.dart';

/// Coordinates local seek gestures using a caller-supplied monotonic clock.
final class PlayerSeekCoordinator {
  final PlayerSeekQueue queue;
  final Duration Function() now;
  final void Function()? onChanged;
  final double duration;
  double confirmed;
  PlayerSeekState? _draft;
  double? _releasedTarget;
  Duration? _commitAt;
  double? _echoTarget;
  double? _echoOrigin;
  Duration? _echoUntil;
  bool _echoRelative = false;
  double? _absoluteTarget;
  double? _absoluteFrom;
  double? _absoluteOrigin;
  Duration? _absoluteStart;
  bool _dragging = false;
  bool _held = false;

  PlayerSeekCoordinator({
    required this.queue,
    required this.now,
    required this.duration,
    required this.confirmed,
    this.onChanged,
  }) : assert(duration > 0 && duration.isFinite);

  bool get isHeld => _held;

  /// Frames are needed for a directional hold or an unfinished visual tween.
  bool needsFrames({required bool reducedMotion}) {
    final draft = _draft;
    if (_held && draft != null) return true;
    if (reducedMotion) return false;
    if (draft != null && now() - draft.startedAt < PlayerSeekState.movement) return true;
    final absoluteStart = _absoluteStart;
    return _absoluteTarget != null &&
        !_dragging &&
        absoluteStart != null &&
        now() - absoluteStart < PlayerSeekState.movement;
  }

  bool get isAccelerating {
    final draft = _draft;
    return _held && draft != null && !draft.isShortAt(now());
  }

  bool get hasDraft => _draft != null || _absoluteTarget != null;
  bool get isBusy => hasDraft || queue.pending != null;
  bool get echoIsRelative => _echoRelative;
  Duration? get nextDeadline => _commitAt ?? _echoUntil;
  double? get echoTarget => _echoTarget;
  double? get origin => _draft?.origin ?? _absoluteOrigin ?? _echoOrigin;
  double get target {
    final absoluteTarget = _absoluteTarget;
    if (absoluteTarget != null) return absoluteTarget;
    final draft = _draft;
    if (draft == null) return queue.pending ?? confirmed;
    if (_held) return draft.targetAt(now());
    return _releasedTarget ?? (throw StateError('Released seek target is missing'));
  }

  double shown({bool reducedMotion = false}) {
    if (_absoluteTarget case final value?) {
      if (_dragging || reducedMotion) return value;
      final start = _absoluteStart ?? (throw StateError('Absolute seek start is missing'));
      final from = _absoluteFrom ?? (throw StateError('Absolute seek origin is missing'));
      final progress = ((now() - start).inMicroseconds / PlayerSeekState.movement.inMicroseconds).clamp(0.0, 1.0);
      final remaining = 1 - progress;
      return from + (value - from) * (1 - remaining * remaining * remaining);
    }
    if (_draft case final draft?) {
      if (_held) return draft.shownAt(now(), reducedMotion: reducedMotion);
      final releasedTarget = _releasedTarget ?? (throw StateError('Released seek target is missing'));
      if (reducedMotion) return releasedTarget;
      final progress = ((now() - draft.startedAt).inMicroseconds / PlayerSeekState.movement.inMicroseconds).clamp(
        0.0,
        1.0,
      );
      final remaining = 1 - progress;
      return draft.from + (releasedTarget - draft.from) * (1 - remaining * remaining * remaining);
    }
    return queue.pending ?? confirmed;
  }

  /// Process due deadlines before reading state or accepting a new gesture.
  void advance() {
    final instant = now();
    if (_commitAt case final deadline? when instant >= deadline) {
      _commit(deadline);
    }
    if (_echoUntil case final deadline? when instant >= deadline) {
      _echoUntil = null;
      _echoTarget = null;
      _echoOrigin = null;
      _echoRelative = false;
      onChanged?.call();
    }
  }

  void begin(int direction, {bool recognized = false}) {
    advance();
    if (_held && _draft?.direction == direction) return;
    if (_absoluteTarget != null) cancel();
    final instant = now();
    final previous = _draft;
    final fallback = (_echoRelative ? _echoTarget : null) ?? queue.pending ?? confirmed;
    final value = previous == null ? fallback : target;
    final displayed = previous == null ? value : shown();
    final reversing = _held && previous != null && previous.direction != direction && !previous.isShortAt(instant);
    _draft = PlayerSeekState.start(
      duration: duration,
      position: value,
      direction: direction,
      now: instant,
      origin: previous?.origin ?? (_echoRelative ? _echoOrigin : null) ?? value,
      base: previous?.base ?? value,
      shown: displayed,
      recognized: recognized || reversing,
    );
    _held = true;
    _releasedTarget = null;
    _commitAt = null;
    _echoTarget = null;
    _echoOrigin = null;
    _echoUntil = null;
    _echoRelative = false;
    onChanged?.call();
  }

  /// Begin a track point; values are exact seconds and are clamped to duration.
  void beginAbsolute(double value) {
    advance();
    cancel();
    _absoluteOrigin = queue.pending ?? confirmed;
    _absoluteFrom = _absoluteOrigin;
    _absoluteTarget = value.clamp(0.0, duration);
    _absoluteStart = now();
    _held = true;
    _dragging = false;
    onChanged?.call();
  }

  void dragAbsolute(double value) {
    if (!_held || _absoluteTarget == null) return;
    _dragging = true;
    _absoluteTarget = value.clamp(0.0, duration);
    onChanged?.call();
  }

  void releaseAbsolute({required bool reducedMotion}) {
    if (!_held || _absoluteTarget == null) return;
    _held = false;
    final start = _absoluteStart ?? (throw StateError('Absolute seek start is missing'));
    final finishAt = start + PlayerSeekState.movement;
    if (!_dragging && !reducedMotion && now() < finishAt) {
      _commitAt = finishAt;
    } else {
      _commit(now());
    }
    onChanged?.call();
  }

  void release({required bool paused}) {
    final draft = _draft;
    if (!_held || draft == null) return;
    final instant = now();
    var value = draft.targetAt(instant);
    if (paused && value > 0 && value < duration && (value - draft.base).abs() < .2) {
      value = draft.base;
    }
    _held = false;
    _releasedTarget = value;
    if (draft.isShortAt(instant)) {
      _commitAt = instant + PlayerSeekState.group;
    } else {
      _commit(instant);
    }
    onChanged?.call();
  }

  void _commit(Duration instant) {
    if (_absoluteTarget case final value?) {
      queue.submit(value, confirmed: confirmed);
      _echoTarget = value;
      _echoOrigin = _absoluteOrigin;
      _echoUntil = instant + PlayerSeekState.echo;
      _echoRelative = false;
      _absoluteTarget = null;
      _absoluteFrom = null;
      _absoluteOrigin = null;
      _absoluteStart = null;
      _commitAt = null;
      _dragging = false;
      onChanged?.call();
      return;
    }
    final draft = _draft;
    final value = _releasedTarget;
    if (draft == null || value == null) return;
    final wasShort = _commitAt != null;
    _draft = null;
    _releasedTarget = null;
    _commitAt = null;
    if (!wasShort || (value - draft.base).abs() >= .001) {
      queue.submit(value, confirmed: confirmed);
    }
    _echoTarget = value;
    _echoOrigin = draft.origin;
    _echoUntil = instant + PlayerSeekState.echo;
    _echoRelative = wasShort;
    onChanged?.call();
  }

  /// Cancel an unfinished gesture without disturbing an active native seek.
  void cancel() {
    _held = false;
    _draft = null;
    _releasedTarget = null;
    _commitAt = null;
    _echoTarget = null;
    _echoOrigin = null;
    _echoUntil = null;
    _echoRelative = false;
    _absoluteTarget = null;
    _absoluteFrom = null;
    _absoluteOrigin = null;
    _absoluteStart = null;
    _dragging = false;
    onChanged?.call();
  }

  /// Another action on this video commits a released group but cancels a hold.
  void interrupt() {
    if (_draft != null && !_held && _releasedTarget != null) {
      _commit(now());
    } else {
      cancel();
    }
  }

  /// An exit or background transition drops unsent work but not in-flight work.
  void cancelPending() {
    cancel();
    queue.cancelQueued();
  }

  /// Called only after the old controller is retired.
  void resetController() {
    cancel();
    queue.reset();
  }
}
