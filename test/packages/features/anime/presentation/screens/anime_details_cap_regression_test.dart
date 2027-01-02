import 'package:anistar/providers.dart';
import 'package:anistar_tv/packages/features/anime/anime_providers.dart';
import 'package:anistar_tv/packages/features/anime/domain/models/anime_details.dart';
import 'package:anistar_tv/packages/features/anime/domain/models/anime_episode.dart';
import 'package:anistar_tv/packages/features/anime/domain/models/anime_screen_data.dart';
import 'package:anistar_tv/packages/features/anime/presentation/screens/anime_screen.dart';
import 'package:anistar_tv/packages/features/anime/presentation/widgets/anime_description.dart';
import 'package:anistar_tv/packages/features/anime/presentation/widgets/anime_detail_filter_actions.dart';
import 'package:anistar_tv/packages/features/anime/presentation/widgets/anime_detail_filter_groups.dart';
import 'package:anistar_tv/packages/features/anime/presentation/widgets/episode_card.dart';
import 'package:anistar_tv/packages/features/auth/auth_providers.dart';
import 'package:anistar_tv/packages/features/catalog/domain/models/catalog_filter.dart';
import 'package:anistar_tv/packages/features/favorites/presentation/favorite_button.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_episode.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_session.dart';
import 'package:anistar_tv/packages/features/watch_history/watched_episodes.dart';
import 'package:core/data.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../../../mocks/features/anime/fake_anime_screen_repository.dart';
import '../../../../../mocks/features/player/fake_playback_repository.dart';
import '../../../../../support/test_app.dart';

void main() {
  testWidgets('TV order reaches long story and arrows scroll it without another read', (tester) async {
    var reads = 0;
    final story = List.filled(100, 'История о друзьях и путешествиях.').join(' ');
    await pumpTvApp(
      tester,
      const AnimeScreen(
        animeId: 1,
        slug: 'details',
        fallbackTitle: 'Детали',
        onEpisodeTap: _ignoreEpisode,
        onFilterTap: _ignoreFilter,
      ),
      wrapInScaffold: false,
      overrides: [
        authAccessProvider.overrideWithValue(const AnonymousAccess()),
        animeRepositoryProvider.overrideWithValue(
          FakeAnimeScreenRepository(
            load: (_, _) async {
              reads++;
              return Result.success(
                AnimeScreenData(
                  details: AnimeDetails(
                    id: 1,
                    slug: 'details',
                    title: 'Детали',
                    genres: const ['Комедия'],
                    filters: const [CatalogFilter(label: 'Комедия', path: '/anime/comedy/')],
                    isOngoing: false,
                    description: story,
                  ),
                  episodes: [animeFixtureEpisode(1), animeFixtureEpisode(2)],
                ),
              );
            },
          ),
        ),
      ],
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('Подробнее'));
    await tester.pumpAndSettle();
    final order = find.widgetWithText(AppButton, 'С конца списка');
    await tester.scrollUntilVisible(order, 400, scrollable: find.byType(Scrollable).first);
    await tester.pumpAndSettle();
    (tester.widget<AppButton>(order).focusNode ?? fail('Missing order focus')).requestFocus();
    await tester.pump();
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pumpAndSettle();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Сюжет');
    expect(find.byKey(const ValueKey('story-focus-line')), findsOneWidget);
    final scroll = tester.state<ScrollableState>(find.byType(Scrollable).first).position;
    final before = scroll.pixels;
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pumpAndSettle();
    expect(scroll.pixels, lessThan(before));
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Сюжет');
    expect(reads, 1);
  });

  testWidgets('order keeps focus on resize and skips an unavailable first row without another read', (tester) async {
    var reads = 0;
    final numbers = [...List.generate(27, (index) => 674 + index), 1180];
    final episodes = [
      for (final (index, number) in numbers.indexed)
        AnimeEpisode(
          number: number,
          numberText: '$number',
          title: 'Серия $number',
          key: playbackFixtureKey(number),
          sourceIndex: index,
          isAvailable: index >= 6,
        ),
    ];
    await pumpTvApp(
      tester,
      const AnimeScreen(animeId: 1, slug: 'details', fallbackTitle: 'Детали', onEpisodeTap: _ignoreEpisode),
      size: const Size(1180, 720),
      wrapInScaffold: false,
      overrides: [
        animeRepositoryProvider.overrideWithValue(
          FakeAnimeScreenRepository(
            load: (_, _) async {
              reads++;
              return Result.success(
                AnimeScreenData(
                  details: AnimeDetails(id: 1, slug: 'details', title: 'Детали', genres: const [], isOngoing: false),
                  episodes: episodes,
                ),
              );
            },
          ),
        ),
      ],
    );
    await tester.pumpAndSettle();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Серия 1180');
    final order = find.widgetWithText(AppButton, 'С конца списка');
    final orderNode = (tester.widget<AppButton>(order).focusNode ?? fail('Missing order focus'))..requestFocus();
    await tester.pump();
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    expect(find.text('С начала списка'), findsOneWidget);
    expect(FocusManager.instance.primaryFocus, same(orderNode));
    tester.view.physicalSize = const Size(674, 540);
    await tester.pumpAndSettle();
    expect(FocusManager.instance.primaryFocus, same(orderNode));
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pumpAndSettle();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Серия 680');
    final focused = tester.widget<EpisodeCard>(
      find.byWidgetPredicate((widget) => widget is EpisodeCard && widget.focusNode?.hasFocus == true),
    );
    expect(focused.episode.key, playbackFixtureKey(680));
    expect(reads, 1);
  });

  testWidgets('short mobile story has no expansion control', (tester) async {
    await pumpMobileApp(tester, const AnimeDescription(description: 'Короткий сюжет.'));
    await tester.pumpAndSettle();
    expect(find.text('Короткий сюжет.'), findsOneWidget);
    expect(find.text('Читать дальше'), findsNothing);
    expect(find.text('Свернуть'), findsNothing);
  });

  testWidgets('mobile expands only genuinely long story without another read', (tester) async {
    var reads = 0;
    final story = List.filled(20, 'История о друзьях и путешествиях.').join(' ');
    await pumpMobileApp(
      tester,
      const AnimeScreen(animeId: 1, slug: 'details', fallbackTitle: 'Детали', onEpisodeTap: _ignoreEpisode),
      wrapInScaffold: false,
      overrides: [
        animeRepositoryProvider.overrideWithValue(
          FakeAnimeScreenRepository(
            load: (_, _) async {
              reads++;
              return Result.success(
                AnimeScreenData(
                  details: AnimeDetails(
                    id: 1,
                    slug: 'details',
                    title: 'Детали',
                    genres: const [],
                    isOngoing: false,
                    description: story,
                  ),
                  episodes: [animeFixtureEpisode(1)],
                ),
              );
            },
          ),
        ),
      ],
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('Подробнее'));
    await tester.pumpAndSettle();
    await tester.ensureVisible(find.text('Читать дальше'));
    expect(tester.widget<Text>(find.text(story)).maxLines, 4);
    await tester.tap(find.text('Читать дальше'));
    await tester.pumpAndSettle();
    expect(tester.widget<Text>(find.text(story)).maxLines, isNull);
    expect(find.text('Свернуть'), findsWidgets);
    expect(reads, 1);
  });

  testWidgets('player return installs newly confirmed list and key without another detail read', (tester) async {
    var reads = 0;
    final initial = [
      AnimeEpisode(number: 1, title: 'Серия 1', numberText: '1', key: playbackFixtureKey(1), isAvailable: true),
      AnimeEpisode(
        number: 3,
        title: 'Серия 3',
        numberText: '3',
        key: playbackFixtureKey(3),
        sourceIndex: 1,
        isAvailable: true,
      ),
    ];
    final returned = [
      PlaybackEpisode(number: 1, title: 'Серия 1', numberText: '1', key: playbackFixtureKey(1), isAvailable: true),
      PlaybackEpisode(
        number: 3,
        title: 'Серия 3',
        numberText: '3',
        key: playbackFixtureKey(3),
        sourceIndex: 1,
        isAvailable: true,
      ),
      PlaybackEpisode(
        number: 7,
        title: 'Серия 7',
        numberText: '7',
        key: playbackFixtureKey(7),
        sourceIndex: 2,
        isAvailable: true,
      ),
    ];
    await pumpTvApp(
      tester,
      Consumer(
        builder: (context, ref, _) => AnimeScreen(
          animeId: 1,
          slug: '1-test',
          fallbackTitle: 'Тест',
          onEpisodePlay: (episode, reversed, token) async => PlayerReturn(
            animeId: 1,
            episodeKey: playbackFixtureKey(7),
            reversed: reversed,
            episodes: returned,
            routeToken: token,
            origin: ref.read(anistarActiveMirrorProvider).origin,
            accessScope: ref.read(watchHistoryAccountProvider),
            accessGeneration: ref.read(authControllerProvider).value?.profileContextGeneration,
          ),
        ),
      ),
      wrapInScaffold: false,
      overrides: [
        animeRepositoryProvider.overrideWithValue(
          FakeAnimeScreenRepository(
            load: (_, _) async {
              reads++;
              return Result.success(
                AnimeScreenData(
                  details: AnimeDetails(id: 1, slug: '1-test', title: 'Тест', genres: const [], isOngoing: false),
                  episodes: initial,
                ),
              );
            },
          ),
        ),
      ],
    );
    await tester.pumpAndSettle();
    await tester.tap(
      find.byWidgetPredicate((widget) => widget is EpisodeCard && widget.episode.key == playbackFixtureKey(3)),
    );
    await tester.pumpAndSettle();
    final selected = tester.widget<EpisodeCard>(
      find.byWidgetPredicate((widget) => widget is EpisodeCard && widget.episode.key == playbackFixtureKey(7)),
    );
    expect(selected.selected, isTrue);
    final container = ProviderScope.containerOf(tester.element(find.byType(AnimeScreen)));
    expect(container.read(animeKnownEpisodesProvider).available(1, '1-test').map((item) => item.key), [
      playbackFixtureKey(1),
      playbackFixtureKey(3),
      playbackFixtureKey(7),
    ]);
    expect(reads, 1);
  });

  testWidgets('order toggle retains selected key and does not reload detail', (tester) async {
    var reads = 0;
    final episodes = [
      AnimeEpisode(number: 1, title: 'Серия 1', numberText: '1', key: playbackFixtureKey(1), isAvailable: true),
      AnimeEpisode(
        number: 2,
        title: 'Серия 2',
        numberText: '2',
        key: playbackFixtureKey(2),
        sourceIndex: 1,
        isAvailable: true,
      ),
      AnimeEpisode(
        number: 3,
        title: 'Серия 3',
        numberText: '3',
        key: playbackFixtureKey(3),
        sourceIndex: 2,
        isAvailable: true,
      ),
    ];
    await pumpTvApp(
      tester,
      const AnimeScreen(animeId: 1, slug: '1-test', fallbackTitle: 'Тест', onEpisodeTap: _ignoreEpisode),
      wrapInScaffold: false,
      overrides: [
        animeRepositoryProvider.overrideWithValue(
          FakeAnimeScreenRepository(
            load: (_, _) async {
              reads++;
              return Result.success(
                AnimeScreenData(
                  details: AnimeDetails(id: 1, slug: '1-test', title: 'Тест', genres: const [], isOngoing: false),
                  episodes: episodes,
                ),
              );
            },
          ),
        ),
      ],
    );
    await tester.pumpAndSettle();
    expect(tester.widgetList<EpisodeCard>(find.byType(EpisodeCard)).map((card) => card.episode.key), [
      playbackFixtureKey(3),
      playbackFixtureKey(2),
      playbackFixtureKey(1),
    ]);
    await tester.tap(
      find.byWidgetPredicate((widget) => widget is EpisodeCard && widget.episode.key == playbackFixtureKey(2)),
    );
    await tester.pumpAndSettle();
    await tester.tap(find.text('С конца списка'));
    await tester.pumpAndSettle();
    expect(tester.widgetList<EpisodeCard>(find.byType(EpisodeCard)).map((card) => card.episode.key), [
      playbackFixtureKey(1),
      playbackFixtureKey(2),
      playbackFixtureKey(3),
    ]);
    expect(
      tester
          .widget<EpisodeCard>(
            find.byWidgetPredicate((widget) => widget is EpisodeCard && widget.episode.key == playbackFixtureKey(2)),
          )
          .selected,
      isTrue,
    );
    (tester.widget<AppButton>(find.widgetWithText(AppButton, 'С начала списка')).focusNode ??
            fail('Order control has no focus node'))
        .requestFocus();
    await tester.pump();
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pumpAndSettle();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Серия 1');
    expect(reads, 1);
  });

  testWidgets('duplicate labels expose distinct source-order variants across reversal', (tester) async {
    final episodes = [
      AnimeEpisode(number: 1, title: 'Серия 1', numberText: '1', key: playbackFixtureKey(101), isAvailable: true),
      AnimeEpisode(
        number: 1,
        title: 'Серия 1',
        numberText: '1',
        key: playbackFixtureKey(102),
        sourceIndex: 1,
        isAvailable: true,
      ),
    ];
    await pumpTvApp(
      tester,
      const AnimeScreen(animeId: 1, slug: '1-test', fallbackTitle: 'Тест', onEpisodeTap: _ignoreEpisode),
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
    final semantics = tester.ensureSemantics();
    expect(find.text('Серия 1, вариант 1'), findsOneWidget);
    expect(find.text('Серия 1, вариант 2'), findsOneWidget);
    expect(find.bySemanticsLabel('Серия 1, вариант 1'), findsOneWidget);
    expect(find.bySemanticsLabel('Серия 1, вариант 2'), findsOneWidget);
    await tester.tap(find.text('С конца списка'));
    await tester.pumpAndSettle();
    expect(
      tester
          .widget<EpisodeCard>(
            find.byWidgetPredicate((widget) => widget is EpisodeCard && widget.episode.key == playbackFixtureKey(101)),
          )
          .variant,
      1,
    );
    expect(
      tester
          .widget<EpisodeCard>(
            find.byWidgetPredicate((widget) => widget is EpisodeCard && widget.episode.key == playbackFixtureKey(102)),
          )
          .variant,
      2,
    );
    semantics.dispose();
  });

  test('metadata groups consume matching filters once and retain unmatched paths', () {
    const year = CatalogFilter(label: '2026', path: '/filter/year/2026/');
    const comedy = CatalogFilter(label: 'Комедия', path: '/filter/janrs/comedy/');
    const fantasy = CatalogFilter(label: 'Фэнтези', path: '/filter/janrs/fantasy/');
    const director = CatalogFilter(label: 'Режиссёр: Наоко Ямада', path: '/filter/director/yamada/');
    const studio = CatalogFilter(label: 'Студия Kyoto Animation', path: '/studio/kyoani/');
    final groups = AnimeDetailFilterGroups.fromDetails(
      AnimeDetails(
        id: 1,
        slug: 'details',
        title: 'Детали',
        genres: const ['Комедия', 'Фэнтези'],
        isOngoing: false,
        year: '2026',
        director: 'Наоко Ямада',
      ),
      const [year, comedy, fantasy, director, studio],
    );

    expect(groups.year, same(year));
    expect(groups.genres, [comedy, fantasy]);
    expect(groups.director, same(director));
    expect(groups.genreText, isEmpty);
    expect(groups.directorText, isNull);
    expect(groups.remaining, [studio]);
    expect(groups.indices, {year.path: 0, comedy.path: 1, fantasy.path: 2, director.path: 3, studio.path: 4});
  });

  test('same named author and director match their own roles in either source order', () {
    const author = CatalogFilter(label: 'Синохара Тиэ', path: '/filter/author/%f1%E8+%fd/');
    const director = CatalogFilter(label: 'Синохара Тиэ', path: '/filter/director/%f1%E8+%fd/');
    for (final filters in [
      <CatalogFilter>[author, director],
      <CatalogFilter>[director, author],
    ]) {
      final groups = AnimeDetailFilterGroups.fromDetails(
        AnimeDetails(
          id: 1,
          slug: 'details',
          title: 'Детали',
          genres: const [],
          isOngoing: false,
          author: 'Синохара Тиэ',
          director: 'Синохара Тиэ',
        ),
        filters,
      );
      expect(groups.rows.singleWhere((row) => row.heading == 'Автор').values.single.filter, same(author));
      expect(groups.director, same(director));
      expect(groups.remaining, isEmpty);
    }
  });

  testWidgets('unsupported genre target stays plain and cannot activate a filter', (tester) async {
    const unsupported = CatalogFilter(label: 'Фэнтези', path: '/filter/janrs/%2f/');
    final groups = AnimeDetailFilterGroups.fromDetails(
      AnimeDetails(id: 1, slug: 'details', title: 'Детали', genres: const ['Фэнтези'], isOngoing: false),
      const [unsupported],
    );
    final selected = <CatalogFilter>[];
    final focusNodes = <String, FocusNode>{};
    await pumpTvApp(tester, AnimeDetailFilterActions(groups: groups, focusNodes: focusNodes, onSelected: selected.add));
    await tester.pumpAndSettle();
    expect(groups.genreText, ['Фэнтези']);
    expect(find.text('Фэнтези'), findsOneWidget);
    await tester.tap(find.text('Фэнтези'));
    expect(selected, isEmpty);
    expect(find.bySemanticsLabel('Показать аниме: Фэнтези'), findsNothing);
    expect(tester.takeException(), isNull);
  });

  testWidgets('metadata filters keep their source paths, icons, and unmatched category', (tester) async {
    const year = CatalogFilter(label: '2026', path: '/filter/year/2026/');
    const comedy = CatalogFilter(label: 'Комедия', path: '/filter/janrs/comedy/');
    const director = CatalogFilter(label: 'Режиссёр: Наоко Ямада', path: '/filter/director/yamada/');
    const studio = CatalogFilter(label: 'Студия Kyoto Animation', path: '/studio/kyoani/');
    CatalogFilter? selected;
    final focusNodes = <String, FocusNode>{};
    var focusedIndex = -1;
    final groups = AnimeDetailFilterGroups.fromDetails(
      AnimeDetails(
        id: 1,
        slug: 'details',
        title: 'Детали',
        genres: const ['Комедия'],
        isOngoing: false,
        year: '2026',
        director: 'Наоко Ямада',
      ),
      const [year, comedy, director, studio],
    );
    await pumpTvApp(
      tester,
      SingleChildScrollView(
        child: AnimeDetailFilterActions(
          groups: groups,
          focusNodes: focusNodes,
          onSelected: (filter) => selected = filter,
          onFocused: (index) => focusedIndex = index,
        ),
      ),
    );
    await tester.pumpAndSettle();

    expect(find.text('Жанры'), findsOneWidget);
    expect(find.text('Режиссёр'), findsOneWidget);
    expect(find.text('Категории'), findsNothing);
    expect(find.text('2026'), findsOneWidget);
    expect(find.text('Комедия'), findsOneWidget);
    expect(find.text('Наоко Ямада'), findsOneWidget);
    expect(find.text('Студия Kyoto Animation'), findsNothing);
    expect(find.byType(AppIcon), findsNWidgets(3));
    await tester.tap(find.text('Комедия'));
    expect(selected, same(comedy));
    expect(focusedIndex, 1);
    expect(tester.takeException(), isNull);
  });

  for (final mobile in [false, true]) {
    testWidgets('${mobile ? 'mobile' : 'TV'} opens collapsed with compact nonconsecutive episode cards', (
      tester,
    ) async {
      final pumpAndSettle = tester.pumpAndSettle;
      final opened = <int>[];
      final data = _detailsData(
        episodes: [
          animeFixtureEpisode(1, title: 'Первая'),
          animeFixtureEpisode(3, title: 'Третья'),
          animeFixtureEpisode(8, title: 'Восьмая'),
        ],
      );
      final screen = AnimeScreen(
        animeId: 1,
        slug: 'details',
        fallbackTitle: 'Детали',
        onEpisodeTap: (episode) => opened.add(episode.number),
      );
      final overrides = [
        authAccessProvider.overrideWithValue(const AnonymousAccess()),
        animeRepositoryProvider.overrideWithValue(
          FakeAnimeScreenRepository(load: (_, _) async => Result.success(data)),
        ),
      ];
      if (mobile) {
        await pumpMobileApp(tester, screen, textScale: 2, wrapInScaffold: false, overrides: overrides);
      } else {
        await pumpTvApp(tester, screen, wrapInScaffold: false, overrides: overrides);
      }
      await pumpAndSettle();

      expect(find.textContaining('В списке'), findsNothing);
      expect(find.text('Подробнее'), findsOneWidget);
      expect(find.byType(Hero), findsNothing);
      expect(find.textContaining('Смотреть серию'), findsNothing);
      if (!mobile) expect(find.byType(AppBar), findsNothing);
      expect(find.byType(FavoriteButton), findsNothing);
      if (mobile) {
        final firstEpisode = find.byKey(ValueKey('mobile-episode-${playbackFixtureKey(8)}'));
        final scrollable = find.byType(Scrollable).first;
        await tester.scrollUntilVisible(firstEpisode, 160, scrollable: scrollable);
        for (final number in [8, 3, 1]) {
          final row = find.byKey(ValueKey('mobile-episode-${playbackFixtureKey(number)}'));
          await tester.scrollUntilVisible(row, 160, scrollable: scrollable);
          expect(row, findsOneWidget);
        }
        await tester.scrollUntilVisible(firstEpisode, -160, scrollable: scrollable);
        await tester.tap(firstEpisode);
      } else {
        final grid = tester.widget<SliverGrid>(find.byType(SliverGrid));
        expect((grid.gridDelegate as SliverGridDelegateWithFixedCrossAxisCount).crossAxisCount, 5);
        await tester.sendKeyEvent(LogicalKeyboardKey.select);
      }
      expect(opened, [8]);
      expect(tester.takeException(), isNull);
    });
  }

  for (final mobile in [false, true]) {
    testWidgets('${mobile ? 'mobile' : 'TV'} guest empty details expose confirmed empty state', (tester) async {
      const screen = AnimeScreen(
        animeId: 1,
        slug: 'details',
        fallbackTitle: 'Детали',
        onEpisodeTap: _unexpectedEpisode,
      );
      final overrides = [
        authAccessProvider.overrideWithValue(const AnonymousAccess()),
        animeRepositoryProvider.overrideWithValue(
          FakeAnimeScreenRepository(load: (_, _) async => Result.success(_detailsData())),
        ),
      ];
      if (mobile) {
        await pumpMobileApp(tester, screen, wrapInScaffold: false, overrides: overrides);
      } else {
        await pumpTvApp(tester, screen, wrapInScaffold: false, overrides: overrides);
      }
      await tester.pumpAndSettle();

      expect(find.text('Список серий недоступен'), findsOneWidget);
      expect(find.text('Подробнее'), findsNothing);
      expect(find.byType(FavoriteButton), findsNothing);
      expect(find.text('В избранное'), findsNothing);
      expect(find.text('Повторить'), findsNothing);
      expect(find.text('С конца списка'), findsNothing);
      if (!mobile) expect(FocusManager.instance.primaryFocus?.debugLabel, 'Вернуться');
      expect(tester.takeException(), isNull);
    });
  }
}

AnimeScreenData _detailsData({List<AnimeEpisode> episodes = const []}) => AnimeScreenData(
  details: AnimeDetails(id: 1, slug: 'details', title: 'Детали', genres: const [], isOngoing: false),
  episodes: episodes,
);

void _unexpectedEpisode(AnimeEpisode episode) => fail('Unexpected episode ${episode.number}');

void _ignoreEpisode(AnimeEpisode episode) => expect(episode.canPlay, isTrue);

void _ignoreFilter(CatalogFilter filter) => fail('Unexpected filter ${filter.label}');
