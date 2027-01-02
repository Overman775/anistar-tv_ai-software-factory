import 'package:anistar_tv/packages/features/player/domain/models/playback_episode.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_quality.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_session.dart';
import 'package:flutter_test/flutter_test.dart';

import '../../../../../mocks/features/player/fake_playback_repository.dart';

void main() {
  PlaybackSession session(List<PlaybackEpisode> episodes) => PlaybackSession(
    manifestUri: Uri.parse('https://cdn.test/master.m3u8'),
    requestedQuality: PlaybackQuality.high,
    selectedQuality: PlaybackQuality.high,
    availableQualities: const [PlaybackQuality.low, PlaybackQuality.high],
    episodes: episodes,
  );

  test('episode metadata and watched keys are immutable snapshots', () {
    final input = [
      PlaybackEpisode(
        number: 2,
        numberText: '2',
        key: playbackFixtureKey(2),
        isAvailable: true,
        title: 'Начало',
        previewUri: Uri.parse('https://cdn.test/2.jpg'),
        isWatched: true,
      ),
    ];
    final value = session(input);
    input.clear();
    final episode = value.episodes.single;
    expect(episode.key, playbackFixtureKey(2));
    expect(episode.title, 'Начало');
    expect(episode.previewUri, Uri.parse('https://cdn.test/2.jpg'));
    expect(value.watchedKeys, {playbackFixtureKey(2)});
    expect(value.episodes.clear, throwsUnsupportedError);
    expect(() => value.watchedKeys.add(playbackFixtureKey(3)), throwsUnsupportedError);
  });

  test('key neighbours use exact numeric order with gaps and skip unavailable entries', () {
    final values = playbackFixtureEpisodes([9, 1, 5, 3]);
    final value = session(values);
    values.clear();
    expect(value.previousByKey(playbackFixtureKey(5))?.key, playbackFixtureKey(3));
    expect(value.nextByKey(playbackFixtureKey(5))?.key, playbackFixtureKey(9));
    expect(value.previousByKey(playbackFixtureKey(1)), isNull);
    expect(value.nextByKey(playbackFixtureKey(9)), isNull);
    expect(value.nextByKey(playbackFixtureKey(4)), isNull);
  });

  test('named episodes preserve source order regardless of number', () {
    final numbered = playbackFixtureEpisodes([7, 3]);
    final special = PlaybackEpisode(
      number: 0,
      title: 'Спешл',
      key: playbackFixtureKey(99),
      sourceIndex: 1,
      isAvailable: true,
    );
    final value = session([
      numbered.first,
      special,
      PlaybackEpisode(
        number: 3,
        numberText: '3',
        title: 'Episode 3',
        key: playbackFixtureKey(3),
        sourceIndex: 2,
        isAvailable: true,
      ),
    ]);
    expect(value.nextByKey(playbackFixtureKey(7))?.key, playbackFixtureKey(99));
    expect(value.nextByKey(playbackFixtureKey(99))?.key, playbackFixtureKey(3));
  });
}
