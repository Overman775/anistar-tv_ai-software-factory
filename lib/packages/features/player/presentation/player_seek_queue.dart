import 'dart:async';

/// Serializes native seeks and retains only the latest pending target.
final class PlayerSeekQueue {
  final Future<void> Function(double seconds) seek;
  final void Function(Object error, StackTrace stackTrace) onError;
  final void Function()? onChanged;
  double? _inFlight;
  double? _queued;
  int _generation = 0;
  bool _failed = false;
  bool _exclusive = false;
  Completer<void>? _activeDone;

  PlayerSeekQueue({required this.seek, required this.onError, this.onChanged});

  double? get inFlight => _inFlight;
  double? get queued => _queued;
  double? get pending => _queued ?? _inFlight;

  void submit(double target, {required double confirmed}) {
    if (_failed || !target.isFinite) return;
    final current = _queued ?? _inFlight ?? confirmed;
    if ((target - current).abs() < .001) return;
    if (_inFlight != null || _exclusive) {
      _queued = target;
      onChanged?.call();
      return;
    }
    _start(target, _generation);
  }

  void _start(double target, int generation) {
    _inFlight = target;
    _activeDone = Completer<void>();
    onChanged?.call();
    unawaited(_run(target, generation));
  }

  Future<void> _run(double target, int generation) async {
    try {
      await seek(target);
    } on Object catch (error, stackTrace) {
      if (generation != _generation) return;
      _inFlight = null;
      _queued = null;
      _failed = true;
      _finishActive();
      onChanged?.call();
      onError(error, stackTrace);
      return;
    }
    if (generation != _generation) return;
    final next = _queued;
    _inFlight = null;
    _finishActive();
    if (_exclusive) {
      onChanged?.call();
    } else if (next != null && (next - target).abs() >= .001) {
      _queued = null;
      _start(next, generation);
    } else {
      _queued = null;
      onChanged?.call();
    }
  }

  void _finishActive() {
    final done = _activeDone;
    _activeDone = null;
    if (done != null && !done.isCompleted) done.complete();
  }

  /// Reserve the decoder until a command such as completed-video replay finishes.
  Future<void> runExclusive(Future<void> Function() action) async {
    if (_exclusive || _failed) return;
    final generation = _generation;
    _exclusive = true;
    try {
      await _activeDone?.future;
      if (generation != _generation || _failed) return;
      await action();
    } on Object {
      if (generation == _generation) {
        _failed = true;
        _queued = null;
      }
      rethrow;
    } finally {
      if (generation == _generation) {
        _exclusive = false;
        final next = _queued;
        _queued = null;
        if (!_failed && next != null) {
          _start(next, generation);
        } else {
          onChanged?.call();
        }
      }
    }
  }

  /// Discard only the unsent target; an active native command remains serialized.
  void cancelQueued() {
    _queued = null;
    onChanged?.call();
  }

  /// Invalidate late results before replacing or disposing a controller.
  void reset() {
    _generation++;
    _inFlight = null;
    _queued = null;
    _failed = false;
    _exclusive = false;
    _finishActive();
    onChanged?.call();
  }
}
