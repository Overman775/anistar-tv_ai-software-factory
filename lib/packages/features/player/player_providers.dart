import 'package:flutter_riverpod/flutter_riverpod.dart';

import 'domain/repositories/playback_repository.dart';

/// Optional monotonic clock override for deterministic seek interaction tests.
final playbackSeekClockProvider = Provider<Duration Function()?>((ref) => null);

final playbackRepositoryProvider = Provider<PlaybackRepository>(
  (ref) => throw StateError('PlaybackRepository must be supplied by the application.'),
);

/// The active origin is supplied by app composition for every access scope.
final playbackOriginProvider = Provider<String>(
  (ref) => throw StateError('Playback origin must be supplied by the application.'),
);
