import 'dart:async';

import 'package:flutter_riverpod/flutter_riverpod.dart';

import 'watch_history_providers.dart';

/// The application supplies an account/origin identity; null denies account operations.
final watchHistoryAccountProvider = Provider<String?>((ref) => null);

final watchedEpisodesProvider = AsyncNotifierProvider.family<WatchedEpisodes, Set<String>, int>(
  WatchedEpisodes.new,
  retry: (_, _) => null,
);

final class WatchedEpisodes extends AsyncNotifier<Set<String>> {
  final int animeId;
  String? _account;
  int _generation = 0;
  Future<void> _pending = Future<void>.value();
  final Map<(int, String), Future<bool>> _inFlight = {};

  WatchedEpisodes(this.animeId);

  @override
  Future<Set<String>> build() async {
    _account = ref.watch(watchHistoryAccountProvider);
    _generation++;
    if (_account == null) {
      return const {};
    }
    final result = await ref.watch(watchedEpisodesRepositoryProvider).getWatched(animeId);

    return result.when(success: Set<String>.unmodifiable, failure: (failure) => throw failure);
  }

  /// Site-confirmed writes are serialized; no device-only marks are published.
  Future<bool> markStarted(String episodeKey) {
    final generation = _generation;
    final identity = (generation, episodeKey);
    final existing = _inFlight[identity];
    if (existing != null) return existing;
    late final Future<bool> result;
    result = _pending.then((_) => _mark(episodeKey, generation)).whenComplete(() {
      if (identical(_inFlight[identity], result)) unawaited(_inFlight.remove(identity));
    });
    _inFlight[identity] = result;
    _pending = result.then<void>((_) => Future<void>.value());

    return result;
  }

  Future<bool> _mark(String episodeKey, int generation) async {
    try {
      if (state.isLoading && !state.hasError) {
        await future.onError((_, _) => const <String>{});
      }
      if (!ref.mounted ||
          episodeKey.isEmpty ||
          _account == null ||
          generation != _generation ||
          ref.read(watchHistoryAccountProvider) != _account) {
        return false;
      }
      if (state.asData?.value.contains(episodeKey) == true) return true;
      final result = await ref
          .read(watchedEpisodesRepositoryProvider)
          .markStarted(animeId: animeId, episodeKey: episodeKey);
      if (!ref.mounted || generation != _generation || ref.read(watchHistoryAccountProvider) != _account) {
        return false;
      }

      return await result.when(
        success: (confirmed) {
          state = AsyncData(Set.unmodifiable(confirmed));

          return confirmed.contains(episodeKey);
        },
        failure: (_) => false,
      );
    } on Object {
      return false;
    }
  }
}
