import 'dart:async';

import 'package:anistar_tv/packages/features/watch_history/domain/repositories/watched_episodes_repository.dart';
import 'package:core/data.dart';
import 'package:networking/networking.dart';

final class FakeWatchedEpisodesRepository implements WatchedEpisodesRepository {
  final Map<int, Set<String>> watched = {};
  int writes = 0;
  bool failRead = false;
  bool failWrite = false;
  Completer<void>? writeGate;

  @override
  Future<Result<Set<String>, Failure>> getWatched(int animeId) async => failRead
      ? const Result.failure(RequestFailure(message: 'Read rejected'))
      : Result.success({...?watched[animeId]});

  @override
  Future<Result<Set<String>, Failure>> markStarted({required int animeId, required String episodeKey}) async {
    if (watched[animeId]?.contains(episodeKey) == true) {
      return Result.success({...watched[animeId]!});
    }
    writes++;
    await writeGate?.future;
    if (failWrite) {
      return const Result.failure(RequestFailure(message: 'Mark rejected'));
    }
    final confirmed = watched.putIfAbsent(animeId, () => {})..add(episodeKey);

    return Result.success({...confirmed});
  }
}
