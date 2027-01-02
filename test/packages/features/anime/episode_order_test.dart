import 'package:anistar_tv/packages/features/anime/domain/models/anime_episode.dart';
import 'package:anistar_tv/packages/features/anime/domain/models/episode_number.dart';
import 'package:anistar_tv/packages/features/anime/domain/models/episode_order.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('episode labels use exact positive decimal ordering and full-label matches', () {
    final labels = ['1005', '1004,50', '1004', 'Серия 12 END', 'Спешл 1'];
    final values = labels.map(EpisodeNumber.parse).whereType<EpisodeNumber>().toList()..sort();
    expect(values.map((value) => value.toString()), ['1', '12', '1004', '1004.5', '1005']);
    expect(EpisodeNumber.parse('1120,5'), EpisodeNumber.parse('1120.50'));
    expect(EpisodeNumber.parse('Фильм 2021 года'), isNull);
    expect(EpisodeNumber.parse('Эпизод о Сабо'), isNull);
    expect(EpisodeNumber.parse('0.00'), isNull);
    expect(EpisodeNumber.parse('Серия 1 Эпизод'), isNull);
  });

  test('numbered order and neighbours retain decimal identity and skip unavailable', () {
    final episodes = [
      const AnimeEpisode(number: 1005, title: '1005', numberText: '1005', key: 'c', isAvailable: true),
      const AnimeEpisode(number: 1004, title: '1004', numberText: '1004', key: 'a', sourceIndex: 1, isAvailable: true),
      const AnimeEpisode(number: 0, title: '1004.5', numberText: '1004.5', key: 'b', sourceIndex: 2, isAvailable: true),
      const AnimeEpisode(number: 1006, title: '1006', numberText: '1006', key: 'd', sourceIndex: 3),
    ];
    final order = EpisodeOrder<AnimeEpisode>(
      episodes,
      numberOf: (e) => e.exactNumber,
      sourceIndexOf: (e) => e.sourceIndex,
      keyOf: (e) => e.key,
      available: (e) => e.canPlay,
    );
    expect(order.sequence.map((e) => e.key), ['a', 'b', 'c', 'd']);
    expect(order.displayed(reversed: true).map((e) => e.key), ['d', 'c', 'b', 'a']);
    expect(order.neighbour('a', next: true)?.key, 'b');
    expect(order.neighbour('c', next: true), isNull);
  });

  test('a named release keeps source order independent of display reversal', () {
    final episodes = [
      const AnimeEpisode(number: 7, title: '7', numberText: '7', key: 'a', isAvailable: true),
      const AnimeEpisode(number: 0, title: 'Спешл', key: 'b', sourceIndex: 1, isAvailable: true),
      const AnimeEpisode(number: 3, title: '3', numberText: '3', key: 'c', sourceIndex: 2, isAvailable: true),
    ];
    final order = EpisodeOrder<AnimeEpisode>(
      episodes,
      numberOf: (e) => e.exactNumber,
      sourceIndexOf: (e) => e.sourceIndex,
      keyOf: (e) => e.key,
      available: (e) => e.canPlay,
    );
    expect(order.displayed(reversed: true).map((e) => e.key), ['c', 'b', 'a']);
    expect(order.neighbour('a', next: true)?.key, 'b');
    expect(order.neighbour('b', next: true)?.key, 'c');
  });
}
