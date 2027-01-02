import 'package:anistar/anistar.dart';
import 'package:core/data.dart';
import 'package:networking/networking.dart';

import '../../../anime/domain/models/episode_number.dart';
import '../../../anime/domain/models/episode_order.dart';
import '../../../common/data/anistar_errors.dart';
import '../../domain/models/playback_episode.dart';
import '../../domain/models/playback_failure.dart';
import '../../domain/models/playback_quality.dart';
import '../../domain/models/playback_session.dart';
import '../../domain/repositories/playback_repository.dart';

final class AnistarPlaybackRepository extends BaseRepository implements PlaybackRepository {
  final AnistarClient _client;
  final bool Function() _canUseAccount;

  AnistarPlaybackRepository(this._client, [super.logger, bool Function()? canUseAccount])
    : _canUseAccount = canUseAccount ?? (() => false);

  @override
  Future<Result<PlaybackSession, Failure>> createSession({
    required int animeId,
    int? episodeNumber,
    String? episodeKey,
    PlaybackQuality quality = PlaybackQuality.high,
  }) => makeApiCall(
    () => mapAnistarErrors(() async {
      if (animeId <= 0 || (episodeKey == null && episodeNumber != null && episodeNumber <= 0)) {
        throw const PlaybackFailure(message: 'Некорректный номер аниме или серии.');
      }
      final episodes = await _client.episodes(animeId);
      final legacyNumber = episodeNumber == null || episodeNumber <= 0 ? null : EpisodeNumber.parse('$episodeNumber');
      final matches = episodes.where((episode) {
        if (episodeKey != null) return episode.key?.value == episodeKey;
        final numberText = episode.numberText;
        return legacyNumber != null &&
            numberText != null &&
            EpisodeNumber.parse(numberText) == legacyNumber &&
            !numberText.contains(RegExp('[.,]'));
      }).toList();
      if (matches.length != 1) {
        if (episodeKey == null) {
          final choices = episodes.map(
            (episode) => PlaybackEpisode(
              number: episode.number,
              title: episode.title,
              key: episode.key?.value,
              numberText: episode.numberText,
              sourceIndex: episode.sourceIndex,
              isAvailable: episode.isAvailable,
              isWatched: _canUseAccount() && episode.isWatched,
            ),
          );
          final ordered = EpisodeOrder<PlaybackEpisode>(
            choices,
            numberOf: (episode) => episode.exactNumber,
            sourceIndexOf: (episode) => episode.sourceIndex,
            keyOf: (episode) => episode.key,
            available: (episode) => episode.canPlay,
          ).sequence;
          throw PlaybackSelectionFailure(ordered);
        }
        throw const PlaybackFailure(message: 'Эта серия пока недоступна.');
      }
      final selectedKey = matches.single.key;
      if (selectedKey == null || !matches.single.isAvailable) {
        throw const PlaybackFailure(message: 'Эта серия пока недоступна.');
      }
      final sources = matches.first.sources;
      final available = PlaybackQuality.values
          .where((value) => sources.any((source) => source.height == value.height))
          .toList(growable: false);
      if (available.isEmpty) {
        throw const PlaybackFailure(message: 'Для этой серии не найден HLS-поток.');
      }
      final selected = available.contains(quality) ? quality : available.last;
      final source = sources.firstWhere((source) => source.height == selected.height);

      final mapped = episodes.map(
        (episode) => PlaybackEpisode(
          number: episode.number,
          title: episode.title,
          key: episode.key?.value,
          numberText: episode.numberText,
          sourceIndex: episode.sourceIndex,
          isAvailable: episode.isAvailable,
          previewUri: episode.previewUri,
          isWatched: _canUseAccount() && episode.isWatched,
        ),
      );
      final ordered = EpisodeOrder<PlaybackEpisode>(
        mapped,
        numberOf: (episode) => episode.exactNumber,
        sourceIndexOf: (episode) => episode.sourceIndex,
        keyOf: (episode) => episode.key,
        available: (episode) => episode.canPlay,
      ).sequence;
      return PlaybackSession(
        selectedEpisodeKey: selectedKey.value,
        manifestUri: source.manifestUri,
        requestedQuality: quality,
        selectedQuality: selected,
        availableQualities: available,
        episodes: ordered,
        httpHeaders: {
          for (final entry in source.httpHeaders.entries)
            if (entry.key.toLowerCase() != 'cookie') entry.key: entry.value,
        },
        expiresAt: source.expiresAt,
      );
    }),
  );
}
