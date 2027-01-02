import 'package:anistar_tv/packages/features/catalog/domain/models/anime_summary.dart';
import 'package:anistar_tv/packages/features/catalog/presentation/mobile/mobile_anime_card.dart';
import 'package:anistar_tv/packages/features/catalog/presentation/widgets/anime_card.dart';
import 'package:flutter/semantics.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../../../support/test_app.dart';

void main() {
  testWidgets('nullable poster retains TV and mobile placeholders Hero and actions', (tester) async {
    const anime = AnimeSummary(id: 1, slug: '1-anime', title: 'Anime');
    var taps = 0;
    for (final mobile in [false, true]) {
      final card = SizedBox(
        width: 220,
        height: 330,
        child: mobile
            ? MobileAnimeCard(anime: anime, onTap: () => taps++, onActions: () => taps++)
            : AnimeCard(anime: anime, autofocus: true, onTap: () => taps++),
      );
      if (mobile) {
        await pumpMobileApp(tester, card);
      } else {
        await pumpTvApp(tester, card);
      }
      await tester.pumpAndSettle();
      final hero = tester.widget<TvPosterHero>(find.byType(TvPosterHero));
      expect(hero.imageUrl, isNull);
      expect(hero.tag, 'anime-poster-1');
      expect(find.byType(Image), findsNothing);
      if (mobile) {
        await tester.tap(find.text('Anime'));
      } else {
        await tester.sendKeyEvent(LogicalKeyboardKey.select);
      }
      expect(taps, mobile ? 2 : 1);
      expect(tester.takeException(), isNull);
    }
  });

  testWidgets('TV card delegates short and held OK to separate actions', (tester) async {
    var opens = 0;
    var actions = 0;
    final focusChanges = <bool>[];
    await pumpTvApp(
      tester,
      SizedBox(
        width: 220,
        height: 330,
        child: AnimeCard(
          anime: const AnimeSummary(id: 1, slug: 'anime', title: 'Anime'),
          autofocus: true,
          onTap: () => opens++,
          onLongPressed: () => actions++,
          onFocusChanged: focusChanges.add,
        ),
      ),
    );
    await tester.pumpAndSettle();
    expect(find.byType(TvFocusTile), findsOneWidget);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    expect(opens, 1);
    expect(actions, 0);
    await tester.sendKeyDownEvent(LogicalKeyboardKey.select);
    await tester.sendKeyRepeatEvent(LogicalKeyboardKey.select);
    await tester.pump(const Duration(milliseconds: 549));
    expect(opens, 1);
    expect(actions, 0);
    await tester.pump(const Duration(milliseconds: 1));
    expect(opens, 1);
    expect(actions, 1);
    await tester.sendKeyRepeatEvent(LogicalKeyboardKey.select);
    await tester.sendKeyUpEvent(LogicalKeyboardKey.select);
    expect(opens, 1);
    expect(actions, 1);
    expect(focusChanges, contains(true));
  });

  testWidgets('mobile poster tap and long press each activate exactly once', (tester) async {
    var opens = 0;
    var actions = 0;
    await pumpMobileApp(
      tester,
      SizedBox(
        width: 220,
        height: 330,
        child: MobileAnimeCard(
          anime: const AnimeSummary(id: 1, slug: 'anime', title: 'Anime', isFavorite: true),
          onTap: () => opens++,
          onActions: () => actions++,
        ),
      ),
    );
    await tester.pumpAndSettle();
    final poster = find.byType(TvPosterHero);
    await tester.tap(poster);
    final hold = await tester.startGesture(tester.getCenter(poster));
    await tester.pump(const Duration(milliseconds: 700));
    expect(opens, 1);
    expect(actions, 1);
    await hold.up();
    await tester.pump();
    expect(opens, 1);
    expect(actions, 1);
    expect(find.byType(MediaCardBookmark), findsOneWidget);
    expect(find.byType(TvFocusTile), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('mobile semantic tap opens the complete poster', (tester) async {
    final semantics = tester.ensureSemantics();
    var opens = 0;
    var actions = 0;
    await pumpMobileApp(
      tester,
      SizedBox(
        width: 220,
        height: 330,
        child: MobileAnimeCard(
          anime: const AnimeSummary(id: 1, slug: 'anime', title: 'Anime'),
          onTap: () => opens++,
          onActions: () => actions++,
        ),
      ),
    );
    await tester.pumpAndSettle();
    final node = tester.getSemantics(find.bySemanticsLabel('Anime'));
    expect(node.getSemanticsData().hasAction(SemanticsAction.tap), isTrue);
    node.owner?.performAction(node.id, SemanticsAction.tap);
    await tester.pump();
    expect(opens, 1);
    expect(actions, 0);
    semantics.dispose();
  });

  testWidgets('renders catalog metadata and opens the selected anime', (tester) async {
    var taps = 0;
    final anime = AnimeSummary(
      id: 1,
      slug: '1-anime',
      title: 'Красивое аниме',
      year: '2026',
      rating: 8.4,
      posterUri: Uri(),
    );

    await pumpTvApp(
      tester,
      SizedBox(
        width: 220,
        height: 330,
        child: AnimeCard(anime: anime, autofocus: true, onTap: () => taps++),
      ),
    );
    await tester.pumpAndSettle();

    expect(find.text('Красивое аниме'), findsOneWidget);
    expect(find.text('2026'), findsOneWidget);
    expect(find.text('8,4'), findsOneWidget);
    expect(
      find.byWidgetPredicate((widget) => widget is AppMetadataBadge && widget.icon == AppIconType.star),
      findsOneWidget,
    );
    expect(find.byIcon(Icons.play_arrow_rounded), findsNothing);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    expect(taps, 1);
  });
}
