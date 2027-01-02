import '../../../anime/domain/models/episode_number.dart';

/// Immutable episode metadata available to the player for one anime.
final class PlaybackEpisode {
  final int number;
  final String title;
  final Uri? previewUri;
  final bool isWatched;
  final String? key;
  final String? numberText;
  final int sourceIndex;
  final bool isAvailable;

  const PlaybackEpisode({
    required this.number,
    required this.title,
    this.previewUri,
    this.isWatched = false,
    this.key,
    this.numberText,
    this.sourceIndex = 0,
    this.isAvailable = false,
  });

  EpisodeNumber? get exactNumber => EpisodeNumber.parse(numberText ?? (key == null ? '$number' : ''));
  bool get canPlay => key != null && isAvailable;
}
