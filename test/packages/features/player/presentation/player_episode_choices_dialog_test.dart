import 'dart:async';

import 'package:anistar_tv/packages/features/anime/presentation/widgets/episode_card.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_episode.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_episode_choices_dialog.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../../mocks/features/player/fake_playback_repository.dart';
import '../../../../support/test_app.dart';

void main() {
  testWidgets('long keyed panel lazily focuses current release and keeps summary fixed', (tester) async {
    final values = List.generate(
      519,
      (index) => PlaybackEpisode(
        number: index + 1,
        numberText: '${index + 1}',
        title: 'Серия ${index + 1}',
        key: playbackFixtureKey(index + 1),
        sourceIndex: index,
        isAvailable: true,
      ),
    );
    await pumpTvApp(
      tester,
      Builder(
        builder: (context) => FilledButton(
          autofocus: true,
          onPressed: () => unawaited(
            showTvSideSheet<String>(
              context: context,
              builder: (_) => PlayerEpisodeChoicesDialog(episodes: values, selectedKey: playbackFixtureKey(500)),
            ),
          ),
          child: const Text('Серии'),
        ),
      ),
    );
    await tester.pumpAndSettle();
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    final current = find.byWidgetPredicate(
      (widget) => widget is EpisodeCard && widget.episode.key == playbackFixtureKey(500),
    );
    expect(current, findsOneWidget);
    expect(tester.widget<EpisodeCard>(current).selected, isTrue);
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Серия 500');
    expect(tester.widgetList<EpisodeCard>(find.byType(EpisodeCard)).length, lessThan(40));
    expect(find.text('Выпусков: 519'), findsOneWidget);
  });

  const selectedEpisodeLabel = 'Серия 20, Текущая серия с длинным названием, текущая, просмотрена';

  Finder selectedCard() => find.byWidgetPredicate(
    (widget) => widget is EpisodeCard && widget.selected && widget.episode.key == playbackFixtureKey(20),
  );

  List<PlaybackEpisode> episodes() => List.generate(
    32,
    (index) => PlaybackEpisode(
      number: index + 1,
      numberText: '${index + 1}',
      key: playbackFixtureKey(index + 1),
      sourceIndex: index,
      isAvailable: true,
      title: index == 19 ? 'Текущая серия с длинным названием' : 'Серия ${index + 1}',
      isWatched: index == 19,
    ),
  );

  Future<void> pumpChoices(
    WidgetTester tester, {
    required GoldenTextScale textScale,
    bool reducedMotion = false,
    double? textScaleOverride,
  }) async {
    final settle = tester.pumpAndSettle;
    await pumpScreenGolden(
      tester,
      Builder(
        builder: (context) => FilledButton(
          autofocus: true,
          onPressed: () => unawaited(
            showTvSideSheet<String>(
              context: context,
              builder: (context) => MediaQuery(
                data: MediaQuery.of(context).copyWith(
                  disableAnimations: reducedMotion,
                  textScaler: textScaleOverride == null ? null : TextScaler.linear(textScaleOverride),
                ),
                child: PlayerEpisodeChoicesDialog(
                  episodes: episodes(),
                  selectedKey: playbackFixtureKey(20),
                  watchedKeys: {playbackFixtureKey(2)},
                ),
              ),
            ),
          ),
          child: const Text('Серии'),
        ),
      ),
      textScale: textScale,
    );
    await settle();
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle();
  }

  void expectSelectedCard(WidgetTester tester) {
    final selected = selectedCard();
    final card = tester.widget<EpisodeCard>(selected);
    expect(selected.hitTestable(), findsOneWidget);
    expect(card.selected, isTrue);
    expect(card.autofocus, isTrue);
    expect(card.episode.title, 'Текущая серия с длинным названием');
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Текущая серия с длинным названием');
  }

  testWidgets('current long-list episode receives focus, scrolls into view and keeps metadata states distinct', (
    tester,
  ) async {
    await pumpChoices(tester, textScale: GoldenTextScale.normal);

    expectSelectedCard(tester);
    final position = tester.state<ScrollableState>(find.byType(Scrollable)).position;
    expect(position.pixels, greaterThan(0));
    expect(find.bySemanticsLabel(selectedEpisodeLabel), findsOneWidget);
    expect(tester.widget<EpisodeCard>(selectedCard()).episode.previewUri, isNull);
    expect(tester.takeException(), isNull);
  });

  testWidgets('episode choices golden at tv', (tester) async {
    await pumpChoices(tester, textScale: GoldenTextScale.normal);
    expectSelectedCard(tester);
    await expectScreenGolden('player_episode_choices');
  }, tags: ['golden']);

  for (final (size, scale, reduced) in [
    (const Size(640, 360), 1.3, false),
    (const Size(640, 360), 1.3, true),
    (const Size(960, 540), 1.3, false),
    (const Size(960, 540), 1.3, true),
    (const Size(640, 360), 2.0, false),
    (const Size(640, 360), 2.0, true),
  ]) {
    testWidgets('episode panel keeps the whole focus ring visible at $size scale=$scale reduced=$reduced', (
      tester,
    ) async {
      await pumpChoices(tester, textScale: GoldenTextScale.normal, textScaleOverride: scale, reducedMotion: reduced);
      tester.view.physicalSize = size;
      await tester.pumpAndSettle();
      final list = find.ancestor(of: selectedCard(), matching: find.byType(GridView)).first;
      final viewport = tester.getRect(list);
      final border = find.descendant(
        of: selectedCard(),
        matching: find.byWidgetPredicate((widget) => widget is AppFocusBorder && widget.focused),
      );
      expect(border, findsOneWidget);
      final ringBox = tester.renderObject<RenderBox>(border);
      final contour = MatrixUtils.transformRect(ringBox.getTransformTo(null), Offset.zero & ringBox.size);
      final cardBounds = tester.getRect(selectedCard());
      final padding = tester.widget<GridView>(list).padding;
      final reason = 'list=$viewport card=$cardBounds contour=$contour padding=$padding';
      expect(contour.left, greaterThanOrEqualTo(viewport.left), reason: reason);
      expect(contour.right, lessThanOrEqualTo(viewport.right), reason: reason);
      expect(contour.top, greaterThanOrEqualTo(viewport.top), reason: reason);
      expect(contour.bottom, lessThanOrEqualTo(viewport.bottom), reason: reason);
      expect(tester.takeException(), isNull);
    });
  }

  testWidgets('late selected episode stays visible and focused after a TV window resize', (tester) async {
    await pumpChoices(tester, textScale: GoldenTextScale.normal);
    expectSelectedCard(tester);

    tester.view.physicalSize = wideTvSize;
    tester.view.devicePixelRatio = 1;
    await tester.pumpAndSettle();
    expectSelectedCard(tester);
    expect(selectedCard().hitTestable(), findsOneWidget);
    expect(tester.getRect(selectedCard()).bottom, lessThanOrEqualTo(wideTvSize.height));
    expect(tester.takeException(), isNull);

    tester.view.physicalSize = compactTvSize;
    tester.view.devicePixelRatio = 1;
    await tester.pumpAndSettle();
    expectSelectedCard(tester);
    expect(selectedCard().hitTestable(), findsOneWidget);
    expect(tester.getRect(selectedCard()).bottom, lessThanOrEqualTo(compactTvSize.height));
    expect(tester.takeException(), isNull);
  });

  testWidgets('resizing preserves focused late episode when current episode differs', (tester) async {
    await pumpChoices(tester, textScale: GoldenTextScale.normal);
    expectSelectedCard(tester);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowRight);
    await tester.pumpAndSettle();
    final focused = FocusManager.instance.primaryFocus;
    expect(focused?.debugLabel, contains('Серия 19'));
    expect(tester.widget<EpisodeCard>(selectedCard()).selected, isTrue);
    tester.view.physicalSize = wideTvSize;
    await tester.pumpAndSettle();
    expect(FocusManager.instance.primaryFocus?.debugLabel, focused?.debugLabel);
    expect(find.text('Серия 19').hitTestable(), findsOneWidget);
    expect(tester.widget<EpisodeCard>(selectedCard()).selected, isTrue);
    expect(tester.takeException(), isNull);
  });

  testWidgets('mobile episode panel retains selected key and measured layout after rotation', (tester) async {
    final values = List.generate(
      32,
      (index) => PlaybackEpisode(
        number: index + 1,
        numberText: '${index + 1}',
        title: 'Серия ${index + 1}',
        key: playbackFixtureKey(index + 1),
        sourceIndex: index,
        isAvailable: true,
        previewUri: Uri.parse('https://fixture.test/preview.jpg'),
      ),
    );
    await pumpMobileApp(
      tester,
      Builder(
        builder: (context) => FilledButton(
          onPressed: () => unawaited(
            showPlayerEpisodePanel<String>(
              context: context,
              builder: (_) => PlayerEpisodeChoicesDialog(episodes: values, selectedKey: playbackFixtureKey(20)),
            ),
          ),
          child: const Text('Открыть серии'),
        ),
      ),
    );
    await tester.tap(find.text('Открыть серии'));
    await tester.pumpAndSettle();
    final panel = find.byType(PlayerEpisodeChoicesDialog);
    final originalState = tester.state(panel);
    final grid = find.descendant(of: panel, matching: find.byType(GridView));
    expect(tester.getSize(grid).width, closeTo(342, 0.01));
    final preview = find.descendant(of: selectedCard(), matching: find.byType(AppNetworkImage));
    expect(tester.getSize(preview).width, closeTo(137, 1));
    expect(tester.getSize(preview).height, closeTo(77, 1));
    final list = find.descendant(of: panel, matching: find.byType(Scrollable));
    final position = tester.state<ScrollableState>(list).position;
    position.jumpTo(position.maxScrollExtent * 0.7);
    await tester.pumpAndSettle();
    expect(position.pixels, greaterThan(0));
    tester.view.physicalSize = const Size(844, 390);
    await tester.pumpAndSettle();
    expect(tester.state(panel), same(originalState));
    expect(tester.getSize(grid).width, closeTo(384, 0.01));
    expect(tester.getRect(grid).right, closeTo(820, 0.01));
    expect((tester.widget<GridView>(grid).gridDelegate as SliverGridDelegateWithFixedCrossAxisCount).crossAxisCount, 1);
    expect(selectedCard().hitTestable(), findsOneWidget);
    tester.view.physicalSize = const Size(390, 844);
    await tester.pumpAndSettle();
    expect(tester.state(panel), same(originalState));
    expect(tester.getSize(grid).width, closeTo(342, 0.01));
    expect(selectedCard().hitTestable(), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('300 episode sheet keeps distant focused row across both resize directions', (tester) async {
    final longList = List.generate(
      300,
      (index) => PlaybackEpisode(
        number: index + 1,
        numberText: '${index + 1}',
        key: playbackFixtureKey(index + 1),
        sourceIndex: index,
        isAvailable: true,
        title: 'Эпизод ${index + 1}',
      ),
    );
    String? chosenEpisode;
    await pumpTvApp(
      tester,
      Builder(
        builder: (context) => FilledButton(
          autofocus: true,
          onPressed: () => unawaited(
            showTvSideSheet<String>(
              context: context,
              builder: (_) => PlayerEpisodeChoicesDialog(episodes: longList, selectedKey: playbackFixtureKey(150)),
            ).then((value) => chosenEpisode = value),
          ),
          child: const Text('Открыть серии'),
        ),
      ),
      size: wideTvSize,
      disableAnimations: true,
    );
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    for (var index = 0; index < 30; index++) {
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pumpAndSettle();
    }
    final focus = FocusManager.instance.primaryFocus;
    final focusedLabel = focus?.debugLabel;
    expect(focusedLabel, isNotNull);
    final focusedEpisode = longList.singleWhere((episode) => episode.title == focusedLabel);
    final row = find.byWidgetPredicate((widget) => widget is EpisodeCard && widget.episode.key == focusedEpisode.key);
    expect(row.hitTestable(), findsOneWidget);
    for (final size in [compactTvSize, wideTvSize]) {
      tester.view.physicalSize = size;
      await tester.pumpAndSettle();
      expect(FocusManager.instance.primaryFocus?.debugLabel, focusedLabel);
      expect(row.hitTestable(), findsOneWidget);
      final bounds = tester.getRect(row);
      expect(bounds.top, greaterThanOrEqualTo(0));
      expect(bounds.bottom, lessThanOrEqualTo(size.height));
    }
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    expect(chosenEpisode, focusedEpisode.key);
    expect(tester.takeException(), isNull);
  });

  testWidgets('reduced motion keeps the selected card available without focus scaling', (tester) async {
    await pumpChoices(tester, textScale: GoldenTextScale.normal, reducedMotion: true);

    expectSelectedCard(tester);
    final scale = tester.widget<AnimatedScale>(
      find.descendant(of: selectedCard(), matching: find.byType(AnimatedScale)),
    );
    expect(scale.scale, 1);
    expect(scale.duration, Duration.zero);
    expect(tester.takeException(), isNull);
  });
}
