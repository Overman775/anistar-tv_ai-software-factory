import 'package:core/data.dart';

import 'playback_episode.dart';

/// A native playback error expressed without transport or signed media details.
final class PlaybackFailure extends Failure {
  const PlaybackFailure({required String message}) : super(message);
}

/// A legacy number did not identify one playable release; the options contain no media URLs.
final class PlaybackSelectionFailure extends Failure {
  PlaybackSelectionFailure(List<PlaybackEpisode> episodes)
    : episodes = List.unmodifiable(episodes),
      super('Выберите доступную серию.');

  final List<PlaybackEpisode> episodes;
}
