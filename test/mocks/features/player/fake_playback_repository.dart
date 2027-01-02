import 'dart:async';

import 'package:anistar_tv/packages/features/player/domain/models/playback_episode.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_failure.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_quality.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_session.dart';
import 'package:anistar_tv/packages/features/player/domain/repositories/playback_repository.dart';
import 'package:core/data.dart';

String playbackFixtureKey(int number) => 'v1m_${number.toRadixString(16).padLeft(64, '0')}';

List<PlaybackEpisode> playbackFixtureEpisodes(List<int> numbers) => [
  for (final (index, number) in numbers.indexed)
    PlaybackEpisode(
      number: number,
      numberText: '$number',
      title: 'Episode $number',
      key: playbackFixtureKey(number),
      sourceIndex: index,
      isAvailable: true,
    ),
];

final class FakePlaybackRepository implements PlaybackRepository {
  List<PlaybackEpisode> episodes = playbackFixtureEpisodes([1, 2]);
  int calls = 0;
  String selectedKey = playbackFixtureKey(1);
  int anime = 10938;
  PlaybackQuality quality = PlaybackQuality.high;
  PlaybackQuality? selectedQuality;
  List<PlaybackQuality> availableQualities = PlaybackQuality.values;
  Completer<Result<PlaybackSession, Failure>>? pending;

  PlaybackSession get session => PlaybackSession(
    manifestUri: Uri.parse('https://cdn.test/$calls/720.mp4'),
    requestedQuality: quality,
    selectedQuality: selectedQuality ?? quality,
    availableQualities: availableQualities,
    selectedEpisodeKey: selectedKey,
    episodes: episodes,
    httpHeaders: const {'Referer': 'https://v30.astar.bz/player?id=10938'},
  );

  @override
  Future<Result<PlaybackSession, Failure>> createSession({
    required int animeId,
    int? episodeNumber,
    String? episodeKey,
    PlaybackQuality quality = PlaybackQuality.high,
  }) {
    if (animeId <= 0 || (episodeKey == null && episodeNumber != null && episodeNumber <= 0)) {
      return Future.value(const Result.failure(PlaybackFailure(message: 'Некорректный номер аниме или серии.')));
    }
    calls++;
    anime = animeId;
    final matches = episodes
        .where(
          (item) => episodeKey != null
              ? item.key == episodeKey
              : episodeNumber != null && item.numberText == '$episodeNumber',
        )
        .toList();
    if (matches.length != 1) {
      if (episodeKey == null) {
        return Future.value(Result.failure(PlaybackSelectionFailure(episodes)));
      }
      return Future.value(const Result.failure(PlaybackFailure(message: 'Эта серия пока недоступна.')));
    }
    final key = matches.single.key;
    if (key == null || !matches.single.canPlay) {
      return Future.value(const Result.failure(PlaybackFailure(message: 'Эта серия пока недоступна.')));
    }
    selectedKey = key;
    this.quality = quality;

    return pending?.future ?? Future.value(Result.success(session));
  }
}
