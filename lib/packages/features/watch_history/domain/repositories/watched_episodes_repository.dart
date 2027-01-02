import 'package:core/data.dart';

abstract interface class WatchedEpisodesRepository {
  Future<Result<Set<String>, Failure>> getWatched(int animeId);
  Future<Result<Set<String>, Failure>> markStarted({required int animeId, required String episodeKey});
}
