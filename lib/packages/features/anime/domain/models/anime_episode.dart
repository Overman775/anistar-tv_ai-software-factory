import 'episode_number.dart';

final class AnimeEpisode {
  final int number;
  final bool isWatched;
  final Uri? previewUri;
  final String title;
  final String? key;
  final String? numberText;
  final int sourceIndex;
  final bool isAvailable;

  const AnimeEpisode({
    required this.number,
    required this.title,
    this.previewUri,
    this.isWatched = false,
    this.key,
    this.numberText,
    this.sourceIndex = 0,
    this.isAvailable = false,
  });

  EpisodeNumber? get exactNumber => EpisodeNumber.parse(numberText ?? '');
  bool get canPlay => key != null && isAvailable;
}
