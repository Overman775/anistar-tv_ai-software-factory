import 'anistar_episode_key.dart';
import 'anistar_video_source_dto.dart';

/// The opaque key identifies a release; its number is display metadata.
final class AnistarEpisodeDto {
  final int number;
  final bool isWatched;
  final Uri? previewUri;
  final List<AnistarVideoSourceDto> sources;
  final String title;

  /// Null only for legacy fixtures or ambiguous source records.
  final AnistarEpisodeKey? key;
  final int sourceIndex;

  /// Exact numeric text, or null for a named episode.
  final String? numberText;
  final bool isAvailable;

  AnistarEpisodeDto({
    required this.number,
    required this.title,
    required List<AnistarVideoSourceDto> sources,
    this.previewUri,
    this.isWatched = false,
    this.key,
    this.sourceIndex = 0,
    this.numberText,
    bool? isAvailable,
  }) : sources = List.unmodifiable(sources),
       isAvailable = isAvailable ?? sources.isNotEmpty;
}
