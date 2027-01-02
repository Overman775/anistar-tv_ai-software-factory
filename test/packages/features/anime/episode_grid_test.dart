import 'package:anistar_tv/packages/features/anime/anime_providers.dart';
import 'package:anistar_tv/packages/features/anime/domain/models/anime_details.dart';
import 'package:anistar_tv/packages/features/anime/domain/models/anime_episode.dart';
import 'package:anistar_tv/packages/features/anime/domain/models/anime_screen_data.dart';
import 'package:anistar_tv/packages/features/anime/presentation/screens/anime_screen.dart';
import 'package:anistar_tv/packages/features/anime/presentation/widgets/episode_card.dart';
import 'package:anistar_tv/packages/features/anime/presentation/widgets/episode_grid.dart';
import 'package:core/data.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';

import '../../../mocks/features/anime/fake_anime_screen_repository.dart';
import '../../../mocks/features/player/fake_playback_repository.dart';
import '../../../support/test_app.dart';

List<AnimeEpisode> _episodes(int count, {bool preview = false}) => List.generate(
  count,
  (index) => AnimeEpisode(
    number: index + 1,
    numberText: '${index + 1}',
    title: 'Серия ${index + 1}',
    key: playbackFixtureKey(index + 1),
    sourceIndex: index,
    isAvailable: true,
    previewUri: preview ? Uri.parse('https://fixture.test/$index.jpg') : null,
  ),
);

void main() {
  testWidgets('TV column thresholds, shared row offset and loading geometry', (tester) async {
    await pumpTvApp(
      tester,
      Builder(
        builder: (context) {
          expect(EpisodeGrid.measure(context, 1200, _episodes(10, preview: true), tv: true).columns, 4);
          expect(EpisodeGrid.measure(context, 1200, _episodes(11, preview: true), tv: true).columns, 5);
          expect(EpisodeGrid.measure(context, 1200, _episodes(10), tv: true).columns, 5);
          final dense = EpisodeGrid.measure(context, 1200, _episodes(11), tv: true);
          expect(dense.columns, 6);
          expect(dense.rowOffset(7), dense.tileHeight + dense.rowGap);
          expect(EpisodeGrid.measure(context, 1200, const [], tv: true, loading: true).columns, 4);
          expect(EpisodeGrid.measure(context, 600, _episodes(12), tv: true, panel: true).columns, 3);
          expect(EpisodeGrid.measure(context, 600, _episodes(13), tv: true, panel: true).columns, 4);
          expect(EpisodeGrid.measure(context, 600, _episodes(13, preview: true), tv: true, panel: true).columns, 3);
          expect(EpisodeGrid.measure(context, 600, _episodes(100), tv: true, panel: true).columns, 3);
          return const SizedBox();
        },
      ),
      size: wideTvSize,
    );
  });

  testWidgets('phone uses surface width and exact preview geometry', (tester) async {
    await pumpMobileApp(
      tester,
      Builder(
        builder: (context) {
          final portrait = EpisodeGrid.measure(context, 358, _episodes(1, preview: true), tv: false);
          expect(portrait.columns, 1);
          expect(EpisodeGrid.mobileImageWidth(358), closeTo(143.64, 0.01));
          expect(portrait.tileHeight, closeTo(143.64 * 9 / 16, 0.1));
          expect(EpisodeGrid.measure(context, 812, _episodes(2, preview: true), tv: false).columns, 2);
          expect(EpisodeGrid.measure(context, 384, _episodes(2, preview: true), tv: false).columns, 1);
          return const SizedBox();
        },
      ),
    );
  });

  testWidgets('519 episode surface builds only nearby tiles', (tester) async {
    final episodes = _episodes(519, preview: true);
    await pumpTvApp(
      tester,
      AnimeScreen(
        animeId: 1,
        slug: '1-test',
        fallbackTitle: 'Тест',
        onEpisodeTap: (_) => fail('Unexpected episode activation'),
      ),
      wrapInScaffold: false,
      overrides: [
        animeRepositoryProvider.overrideWithValue(
          FakeAnimeScreenRepository(
            load: (_, _) async => Result.success(
              AnimeScreenData(
                details: AnimeDetails(id: 1, slug: '1-test', title: 'Тест', genres: const [], isOngoing: false),
                episodes: episodes,
              ),
            ),
          ),
        ),
      ],
    );
    await tester.pumpAndSettle();
    expect(find.byType(EpisodeCard), findsWidgets);
    expect(tester.widgetList<EpisodeCard>(find.byType(EpisodeCard)).length, lessThan(40));
  });
}
