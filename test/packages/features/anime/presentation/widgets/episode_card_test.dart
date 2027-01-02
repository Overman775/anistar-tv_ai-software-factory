import 'package:anistar_tv/packages/features/anime/domain/models/anime_episode.dart';
import 'package:anistar_tv/packages/features/anime/presentation/widgets/episode_card.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../../../mocks/features/anime/fake_anime_screen_repository.dart';
import '../../../../../support/test_app.dart';

void main() {
  testWidgets('disabled named episodes and exact number aliases retain distinct captions', (tester) async {
    var activations = 0;
    await pumpMobileApp(
      tester,
      ListView(
        children: [
          for (final index in [0, 1])
            EpisodeCard(
              episode: AnimeEpisode(number: 0, title: 'Эпизод о Сабо', sourceIndex: index),
              onTap: () => activations++,
            ),
          EpisodeCard(
            episode: animeFixtureEpisode(12, title: 'Эпизод 12'),
            onTap: () => activations++,
          ),
          EpisodeCard(
            episode: animeFixtureEpisode(12, title: 'Серия 12 END'),
            onTap: () => activations++,
          ),
          EpisodeCard(
            episode: animeFixtureEpisode(12, title: 'Серия 13'),
            onTap: () => activations++,
          ),
        ],
      ),
    );
    await tester.pumpAndSettle();
    expect(find.text('Эпизод о Сабо'), findsNWidgets(2));
    expect(find.text('Серия 0'), findsNothing);
    expect(find.text('Эпизод 12'), findsNothing);
    expect(find.text('Серия 12 END'), findsNothing);
    expect(find.text('Серия 13'), findsOneWidget);
    expect(find.bySemanticsLabel('Серия 12'), findsNWidgets(2));
    expect(find.bySemanticsLabel('Серия 12, Серия 13'), findsOneWidget);
    await tester.tap(find.text('Эпизод о Сабо').first);
    expect(activations, 0);
  });

  for (final (scale, reduced) in [(1.0, false), (1.3, false), (1.3, true)]) {
    testWidgets('current stroke and waveform persist beside focused play: $scale / $reduced', (tester) async {
      await pumpTvApp(
        tester,
        Row(
          children: [
            SizedBox(
              width: 220,
              height: 120,
              child: EpisodeCard(
                episode: animeFixtureEpisode(1),
                selected: true,
                onTap: () => fail('Unexpected activation'),
              ),
            ),
            SizedBox(
              width: 220,
              height: 120,
              child: EpisodeCard(
                episode: animeFixtureEpisode(2),
                autofocus: true,
                onTap: () => fail('Unexpected activation'),
              ),
            ),
          ],
        ),
        textScale: scale,
        disableAnimations: reduced,
      );
      await tester.pumpAndSettle();
      final current = find.byType(EpisodeCard).first;
      expect(
        find.descendant(
          of: current,
          matching: find.byWidgetPredicate(
            (widget) =>
                widget is DecoratedBox &&
                widget.decoration is BoxDecoration &&
                (widget.decoration as BoxDecoration).border?.top.color == AppPalette.primary &&
                (widget.decoration as BoxDecoration).border?.top.width == 2,
          ),
        ),
        findsOneWidget,
      );
      expect(
        find.byWidgetPredicate((widget) => widget is AppIcon && widget.icon == AppIconType.audioLines),
        findsOneWidget,
      );
      expect(find.byWidgetPredicate((widget) => widget is AppIcon && widget.icon == AppIconType.play), findsOneWidget);
      expect(tester.takeException(), isNull);
    });
  }

  testWidgets('standalone mobile card grows beyond its nominal height for scaled text', (tester) async {
    await pumpMobileApp(
      tester,
      ListView(
        children: [
          EpisodeCard(
            episode: animeFixtureEpisode(7, title: 'Очень длинное название серии о путешествии друзей через города'),
            episodeHeight: 92,
            onTap: () => fail('Unexpected episode activation'),
          ),
        ],
      ),
      textScale: 2,
    );
    await tester.pumpAndSettle();
    expect(tester.getSize(find.byType(EpisodeCard)).height, greaterThan(92));
    expect(tester.takeException(), isNull);
    expect(
      find.bySemanticsLabel('Серия 7, Очень длинное название серии о путешествии друзей через города'),
      findsOneWidget,
    );
  });

  testWidgets('only watched episodes show a check; the semantic label includes status', (tester) async {
    final check = find.byWidgetPredicate(
      (widget) => widget is AppIcon && (widget.color == AppPalette.success || widget.color == AppPalette.primary),
    );
    Widget card({bool watched = false, bool siteWatched = false, bool selected = false}) => SizedBox(
      width: 360,
      height: 220,
      child: EpisodeCard(
        episode: animeFixtureEpisode(1, watched: siteWatched),
        isWatched: watched,
        selected: selected,
        onTap: () => fail('No tap expected'),
      ),
    );
    await pumpTvApp(tester, card());
    expect(check, findsNothing);
    await pumpTvApp(tester, card(selected: true));
    expect(check, findsNothing);
    await pumpTvApp(tester, card(watched: true));
    expect(check, findsOneWidget);
    expect(
      find.byWidgetPredicate((widget) => widget is Semantics && widget.properties.label == 'Серия 1, просмотрена'),
      findsOneWidget,
    );
    await pumpTvApp(tester, card(siteWatched: true, selected: true));
    // Recheck the independently supplied HTML mark after replacing local status.
    expect(check, findsOneWidget);
    expect(tester.getCenter(check).dx, greaterThan(tester.getCenter(find.byType(EpisodeCard)).dx));
  });
}
