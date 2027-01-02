import '../../../anime/domain/models/episode_order.dart';

import 'playback_episode.dart';
import 'playback_quality.dart';

final class PlaybackSession {
  final List<PlaybackQuality> availableQualities;
  final Uri manifestUri;
  final PlaybackQuality requestedQuality;
  final PlaybackQuality selectedQuality;
  final Map<String, String> httpHeaders;
  final List<PlaybackEpisode> episodes;
  final DateTime? expiresAt;
  final String? selectedEpisodeKey;

  PlaybackSession({
    required this.manifestUri,
    required this.requestedQuality,
    required this.selectedQuality,
    required List<PlaybackQuality> availableQualities,
    required List<PlaybackEpisode> episodes,
    Map<String, String> httpHeaders = const {},
    this.expiresAt,
    this.selectedEpisodeKey,
  }) : availableQualities = List.unmodifiable(availableQualities),
       httpHeaders = Map.unmodifiable(httpHeaders),
       episodes = List.unmodifiable(episodes);

  Set<String> get watchedKeys => Set.unmodifiable(
    episodes.where((episode) => episode.isWatched).map((episode) => episode.key).whereType<String>(),
  );

  EpisodeOrder<PlaybackEpisode> get episodeOrder => EpisodeOrder(
    episodes,
    numberOf: (episode) => episode.exactNumber,
    sourceIndexOf: (episode) => episode.sourceIndex,
    keyOf: (episode) => episode.key,
    available: (episode) => episode.canPlay,
  );

  PlaybackEpisode? previousByKey(String key) => episodeOrder.neighbour(key, next: false);
  PlaybackEpisode? nextByKey(String key) => episodeOrder.neighbour(key, next: true);
}

/// Safe route result: no manifests, headers or source media identifiers.
final class PlayerReturn {
  final int animeId;
  final String episodeKey;
  final bool reversed;
  final List<PlaybackEpisode> episodes;
  final String origin;
  final String? accessScope;
  final int? accessGeneration;
  final Object routeToken;

  PlayerReturn({
    required this.animeId,
    required this.episodeKey,
    required this.reversed,
    required List<PlaybackEpisode> episodes,
    required this.origin,
    required this.accessScope,
    required this.routeToken,
    required this.accessGeneration,
  }) : episodes = List.unmodifiable(episodes);
}
