// Pumps observe each routing and focus transition.

import 'dart:async';

import 'package:anistar/providers.dart';
import 'package:anistar_tv/app/app.dart';
import 'package:anistar_tv/app/app_router.dart';
import 'package:anistar_tv/app/app_routes.dart';
import 'package:anistar_tv/packages/features/anime/anime_providers.dart';
import 'package:anistar_tv/packages/features/anime/domain/models/anime_details.dart';
import 'package:anistar_tv/packages/features/anime/domain/models/anime_screen_data.dart';
import 'package:anistar_tv/packages/features/anime/presentation/screens/anime_screen.dart';
import 'package:anistar_tv/packages/features/auth/auth_providers.dart';
import 'package:anistar_tv/packages/features/auth/presentation/intro_screen.dart';
import 'package:anistar_tv/packages/features/auth/presentation/login_screen.dart';
import 'package:anistar_tv/packages/features/catalog/catalog_providers.dart';
import 'package:anistar_tv/packages/features/catalog/domain/models/anime_page.dart';
import 'package:anistar_tv/packages/features/catalog/domain/models/catalog_sort.dart';
import 'package:anistar_tv/packages/features/catalog/presentation/screens/catalog_screen.dart';
import 'package:anistar_tv/packages/features/catalog/presentation/widgets/anime_card.dart';
import 'package:anistar_tv/packages/features/catalog/presentation/widgets/catalog_navigation_rail.dart';
import 'package:anistar_tv/packages/features/favorites/favorites_providers.dart';
import 'package:anistar_tv/packages/features/home/presentation/screens/home_screen.dart';
import 'package:anistar_tv/packages/features/watch_history/watch_history_providers.dart';
import 'package:app_logging/app_logging.dart';
import 'package:core/data.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../mocks/features/anime/fake_anime_screen_repository.dart';
import '../mocks/features/auth/fake_auth_repository.dart';
import '../mocks/features/catalog/fake_catalog_browse_repository.dart';
import '../mocks/features/catalog/fake_catalog_screen_repository.dart';
import '../mocks/features/fake_watched_episodes_repository.dart';
import '../mocks/features/favorites/fake_favorites_repository.dart';
import '../support/test_app.dart';

final _testOrigin = NotifierProvider<_AppRouterRecoveryTest, Uri>(_AppRouterRecoveryTest.new);

class _AppRouterRecoveryTest extends Notifier<Uri> {
  @override
  Uri build() => Uri.parse('https://first.test/');

  Uri get origin => state;

  set origin(Uri origin) => state = origin;
}

void main() {
  testWidgets('TV profile opens account identity before logout and restores focus on Back', (tester) async {
    var signOuts = 0;
    await pumpTvApp(
      tester,
      HomeScreen(accountName: 'viewer', onAnimeTap: (_) => fail('Unexpected anime'), onSignOut: () => signOuts++),
      wrapInScaffold: false,
      overrides: [
        authAccessProvider.overrideWithValue(const AuthenticatedAccess('viewer')),
        favoritesAccountProvider.overrideWithValue('viewer'),
        catalogRepositoryProvider.overrideWithValue(const FakeCatalogScreenRepository()),
        favoritesRepositoryProvider.overrideWithValue(FakeFavoritesRepository()),
      ],
    );
    await tester.pumpAndSettle();
    await tester.sendKeyEvent(LogicalKeyboardKey.escape);
    await tester.pumpAndSettle();
    for (var i = 0; i < 6 && focusedControlLabel(tester) != 'Профиль'; i++) {
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pumpAndSettle();
    }
    expect(focusedControlLabel(tester), 'Профиль');
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    expect(find.text('viewer'), findsWidgets);
    expect(find.widgetWithText(AppButton, 'Выйти из аккаунта'), findsOneWidget);
    expect(signOuts, 0);
    await tester.binding.handlePopRoute();
    await tester.pumpAndSettle();
    expect(focusedControlLabel(tester), 'Профиль');
    expect(signOuts, 0);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    await tester.tap(find.widgetWithText(AppButton, 'Выйти из аккаунта'));
    await tester.pumpAndSettle();
    expect(signOuts, 1);
  });

  testWidgets('TV profile logout opens the safe confirmation before changing access', (tester) async {
    final auth = FakeAuthRepository()..restoreResult = const Result.success('viewer');
    addTearDown(auth.close);
    await pumpTvApp(
      tester,
      const App(),
      wrapInScaffold: false,
      overrides: [
        authRepositoryProvider.overrideWithValue(auth),
        catalogRepositoryProvider.overrideWithValue(const FakeCatalogScreenRepository()),
        favoritesRepositoryProvider.overrideWithValue(FakeFavoritesRepository()),
      ],
    );
    await tester.pumpAndSettle();
    final container = ProviderScope.containerOf(tester.element(find.byType(CatalogScreen)));
    await tester.sendKeyEvent(LogicalKeyboardKey.escape);
    await tester.pumpAndSettle();
    for (var i = 0; i < 6 && focusedControlLabel(tester) != 'Профиль'; i++) {
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pumpAndSettle();
    }
    expect(focusedControlLabel(tester), 'Профиль');
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    await tester.tap(find.widgetWithText(AppButton, 'Выйти из аккаунта'));
    await tester.pumpAndSettle();
    expect(find.text('Выйти из аккаунта?'), findsOneWidget);
    expect(focusedControlLabel(tester), 'Отмена подтверждения');
    expect(container.read(authAccessProvider), isA<AuthenticatedAccess>());
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    expect(find.text('Выйти из аккаунта?'), findsNothing);
    expect(container.read(authAccessProvider), isA<AuthenticatedAccess>());
    expect(tester.takeException(), isNull);
  });
  testWidgets('TV menu preserves current content focus and separates selected from focused', (tester) async {
    await pumpTvApp(
      tester,
      HomeScreen(accountName: 'viewer', onAnimeTap: (_) => fail('Unexpected anime')),
      wrapInScaffold: false,
      overrides: [
        authAccessProvider.overrideWithValue(const AuthenticatedAccess('viewer')),
        favoritesAccountProvider.overrideWithValue('viewer'),
        catalogRepositoryProvider.overrideWithValue(const FakeCatalogScreenRepository()),
        favoritesRepositoryProvider.overrideWithValue(FakeFavoritesRepository()),
      ],
    );
    await tester.pumpAndSettle();
    final rail = find.byType(CatalogNavigationRail);
    final frame = find.byKey(const ValueKey('catalog-navigation-rail'));
    expect(tester.getSize(frame).width, 72);
    final homeButton = find.byKey(const ValueKey('catalog-tab-false'));
    final homeIcon = find.descendant(of: homeButton, matching: find.byType(AppIcon));
    expect(tester.getSize(homeButton).height, closeTo((56 * 0.91).clamp(48.0, 96.0), 0.001));
    expect(tester.getSize(homeIcon), const Size(20, 20));
    final iconAxis = tester.getCenter(homeIcon).dx;
    final selectedContent = FocusManager.instance.primaryFocus;
    expect(selectedContent?.context?.findAncestorWidgetOfExactType<AnimeCard>(), isNotNull);
    await tester.sendKeyEvent(LogicalKeyboardKey.escape);
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 80));
    expect(tester.getSize(frame).width, inExclusiveRange(72, 216));
    await tester.pumpAndSettle();
    expect(tester.getSize(frame).width, 216);
    expect(tester.getCenter(homeIcon).dx, closeTo(iconAxis, 0.01));
    expect(find.text('viewer'), findsOneWidget);
    final home = tester
        .widget<CatalogNavigationRail>(rail)
        .items
        .singleWhere((item) => item.key == const ValueKey('catalog-tab-false'));
    expect(home.selected, isTrue);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pumpAndSettle();
    expect(FocusManager.instance.primaryFocus, isNot(same(home.focusNode)));
    expect(
      tester.widget<CatalogNavigationRail>(rail).items.singleWhere((item) => item.key == home.key).selected,
      isTrue,
    );
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    expect(tester.getSize(frame).width, 72);
    expect(FocusManager.instance.primaryFocus, same(selectedContent));
    await tester.sendKeyEvent(LogicalKeyboardKey.escape);
    await tester.pumpAndSettle();
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowRight);
    await tester.pumpAndSettle();
    expect(FocusManager.instance.primaryFocus, same(selectedContent));
    expect(tester.takeException(), isNull);
  });

  testWidgets('explicit guest menu offers sign-in and keeps public catalog available', (tester) async {
    var signInCalls = 0;
    await pumpTvApp(
      tester,
      HomeScreen(onAnimeTap: (_) => fail('Unexpected anime'), onSignIn: () => signInCalls++),
      wrapInScaffold: false,
      overrides: [
        authAccessProvider.overrideWithValue(const AnonymousAccess()),
        catalogRepositoryProvider.overrideWithValue(const FakeCatalogScreenRepository()),
        favoritesRepositoryProvider.overrideWithValue(FakeFavoritesRepository()),
      ],
    );
    await tester.pumpAndSettle();
    expect(find.byType(AnimeCard), findsWidgets);
    await tester.sendKeyEvent(LogicalKeyboardKey.escape);
    await tester.pumpAndSettle();
    final rail = tester.widget<CatalogNavigationRail>(find.byType(CatalogNavigationRail));
    expect(rail.expanded, isTrue);
    expect(rail.items.map((item) => item.label), contains('Войти'));
    rail.items.singleWhere((item) => item.label == 'Войти').onPressed();
    expect(signInCalls, 1);
    expect(tester.takeException(), isNull);
  });

  testWidgets('invalid route hides URI details and remote OK returns to catalog', (tester) async {
    final auth = FakeAuthRepository();
    addTearDown(auth.close);
    final appRouter = AppRouter(AppLogger.logger);
    addTearDown(appRouter.dispose);
    await pumpTvApp(
      tester,
      MaterialApp.router(routerConfig: appRouter.router, theme: AppTheme.darkTheme),
      wrapInScaffold: false,
      overrides: [
        authRepositoryProvider.overrideWithValue(auth),
        catalogRepositoryProvider.overrideWithValue(const FakeCatalogScreenRepository()),
        favoritesRepositoryProvider.overrideWithValue(FakeFavoritesRepository()),
      ],
    );
    await tester.pumpAndSettle();
    appRouter.router.go('/missing?token=private-value');
    await tester.pumpAndSettle();
    expect(find.text('Страница недоступна'), findsOneWidget);
    expect(find.textContaining('private-value'), findsNothing);
    final recover = find.widgetWithText(AppButton, 'На главную');
    expect(recover.hitTestable(), findsOneWidget);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    expect(appRouter.router.routeInformationProvider.value.uri.path, AppRoutes.home);
    expect(find.byType(CatalogScreen), findsOneWidget);
    expect(tester.takeException(), isNull);
    await tester.pumpWidget(const SizedBox.shrink());
  });

  for (final changeOrigin in [false, true]) {
    testWidgets('guest login restores only same-origin public route and confirmed sort; origin change=$changeOrigin', (
      tester,
    ) async {
      final auth = FakeAuthRepository();
      addTearDown(auth.close);
      final browse = FakeCatalogBrowseRepository(load: (_, page) => const FakeCatalogScreenRepository().getPage(page));
      await pumpTvApp(
        tester,
        const App(),
        wrapInScaffold: false,
        overrides: [
          authRepositoryProvider.overrideWithValue(auth),
          catalogRepositoryProvider.overrideWithValue(const FakeCatalogScreenRepository()),
          catalogBrowseRepositoryProvider.overrideWithValue(browse),
          animeRepositoryProvider.overrideWithValue(
            FakeAnimeScreenRepository(
              load: (id, slug) async => Result.success(
                AnimeScreenData(
                  details: AnimeDetails(id: id, slug: slug, title: 'Аниме $id', genres: const [], isOngoing: false),
                  episodes: const [],
                ),
              ),
            ),
          ),
          favoritesRepositoryProvider.overrideWithValue(FakeFavoritesRepository()),
          watchedEpisodesRepositoryProvider.overrideWithValue(FakeWatchedEpisodesRepository()),
          anistarActiveMirrorProvider.overrideWithBuild((ref, _) => ref.watch(_testOrigin)),
        ],
      );
      await tester.pumpAndSettle();
      final container = ProviderScope.containerOf(tester.element(find.byType(IntroScreen)));
      await tester.tap(find.byKey(const ValueKey('intro_guest')));
      await tester.pumpAndSettle();
      const encoded = '/filter/janrs/%EA%EE%EC%E5%E4%E8%FF/';
      unawaited(
        const FilterRoute(path: encoded, title: 'Комедия').push<void>(tester.element(find.byType(CatalogScreen))),
      );
      await tester.pumpAndSettle();
      await tester.tap(find.byKey(const ValueKey('catalog-sort')));
      await tester.pumpAndSettle();
      Future<void> choose(String label) async {
        final choice = find.widgetWithText(AppChoiceTile, label);
        await tester.ensureVisible(choice);
        await tester.tap(choice);
        await tester.pumpAndSettle();
      }

      await choose('По алфавиту');
      await choose('А → Я');
      await choose('Применить');
      const selected = (criterion: CatalogSortCriterion.title, ascending: true);
      expect(browse.requests, [(encoded, 1), (encoded, 1)]);
      expect(browse.sorts.last, selected);
      final secondPoster = find.byType(AnimeCard).at(1);
      expect(tester.widget<AnimeCard>(secondPoster).anime.id, 2);
      await tester.tap(secondPoster);
      await tester.pumpAndSettle();
      expect(find.byType(AnimeScreen), findsOneWidget);
      container.read(authControllerProvider.notifier).requestSignIn();
      await tester.pumpAndSettle();
      expect(find.byType(LoginScreen), findsOneWidget);
      if (changeOrigin) {
        container.read(_testOrigin.notifier).origin = Uri.parse('https://second.test/');
        expect(container.read(_testOrigin.notifier).origin, Uri.parse('https://second.test/'));
        await tester.pumpAndSettle();
      }
      await container.read(authControllerProvider.notifier).signIn('fixture', 'fixture');
      await tester.pumpAndSettle();
      expect(find.byType(LoginScreen), findsNothing);
      if (changeOrigin) {
        expect(find.byType(AnimeScreen), findsNothing);
        expect(browse.requests, hasLength(2));
      } else {
        expect(find.byType(AnimeScreen), findsOneWidget);
        expect(browse.requests, [(encoded, 1), (encoded, 1), (encoded, 1)]);
        expect(browse.sorts, [defaultCatalogSort, selected, selected]);
        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(find.byKey(const ValueKey('catalog-sort')), findsOneWidget);
        expect(find.text('По алфавиту · А → Я'), findsOneWidget);
        expect(FocusManager.instance.primaryFocus?.context?.findAncestorWidgetOfExactType<AnimeCard>()?.anime.id, 2);
        expect(browse.requests, hasLength(3));
        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        expect(find.byKey(const ValueKey('catalog-sort')), findsNothing);
        unawaited(
          const FilterRoute(path: encoded, title: 'Комедия').push<void>(tester.element(find.byType(CatalogScreen))),
        );
        await tester.pumpAndSettle();
        expect(browse.requests, hasLength(4));
        expect(browse.sorts.last, defaultCatalogSort);
        await tester.binding.handlePopRoute();
        await tester.pumpAndSettle();
        await container.read(authControllerProvider.notifier).signOut();
        await tester.pumpAndSettle();
        expect(find.byType(IntroScreen), findsOneWidget);
        await tester.tap(find.byKey(const ValueKey('intro_guest')));
        await tester.pumpAndSettle();
        expect(find.byKey(const ValueKey('catalog-sort')), findsNothing);
        expect(browse.requests, hasLength(4));
      }
      expect(tester.takeException(), isNull);
    });
  }

  testWidgets('restored filter keeps its confirmed sort during loading and retries that order', (tester) async {
    final auth = FakeAuthRepository();
    addTearDown(auth.close);
    final accountFirstPage = Completer<Result<AnimePage, Failure>>();
    var filteredReads = 0;
    final browse = FakeCatalogBrowseRepository(
      load: (_, page) =>
          ++filteredReads == 3 ? accountFirstPage.future : const FakeCatalogScreenRepository().getPage(page),
    );
    await pumpTvApp(
      tester,
      const App(),
      wrapInScaffold: false,
      disableAnimations: true,
      overrides: [
        authRepositoryProvider.overrideWithValue(auth),
        catalogRepositoryProvider.overrideWithValue(const FakeCatalogScreenRepository()),
        catalogBrowseRepositoryProvider.overrideWithValue(browse),
        favoritesRepositoryProvider.overrideWithValue(FakeFavoritesRepository()),
        anistarActiveMirrorProvider.overrideWithBuild((ref, _) => ref.watch(_testOrigin)),
      ],
    );
    await tester.pumpAndSettle();
    final container = ProviderScope.containerOf(tester.element(find.byType(IntroScreen)));
    await tester.tap(find.byKey(const ValueKey('intro_guest')));
    await tester.pumpAndSettle();
    const encoded = '/filter/janrs/%EA%EE%EC%E5%E4%E8%FF/';
    unawaited(
      const FilterRoute(path: encoded, title: 'Комедия').push<void>(tester.element(find.byType(CatalogScreen))),
    );
    await tester.pumpAndSettle();

    final sortButton = find.byKey(const ValueKey('catalog-sort'));
    Future<void> openSort() async {
      await tester.tap(sortButton);
      await tester.pumpAndSettle();
    }

    Future<void> choose(String label) async {
      final choice = find.widgetWithText(AppChoiceTile, label);
      await tester.ensureVisible(choice);
      await tester.tap(choice);
      await tester.pumpAndSettle();
    }

    await openSort();
    await choose('По алфавиту');
    await choose('А → Я');
    await choose('Применить');
    const selected = (criterion: CatalogSortCriterion.title, ascending: true);
    expect(browse.sorts, [defaultCatalogSort, selected]);

    final authController = container.read(authControllerProvider.notifier)..requestSignIn();
    await tester.pumpAndSettle();
    expect(find.byType(LoginScreen), findsOneWidget);
    await authController.signIn('fixture', 'fixture');
    await tester.pumpAndSettle();
    expect(find.byType(LoginScreen), findsNothing);
    expect(container.read(authAccessProvider), isA<AuthenticatedAccess>());
    expect(browse.requests, [(encoded, 1), (encoded, 1), (encoded, 1)]);
    expect(browse.sorts, [defaultCatalogSort, selected, selected]);
    expect(find.byType(AnimeCard), findsNothing);
    expect(tester.widget<AppButton>(sortButton).label, 'По алфавиту · А → Я');

    await openSort();
    expect(tester.widget<AppChoiceTile>(find.widgetWithText(AppChoiceTile, 'По алфавиту')).selected, isTrue);
    expect(tester.widget<AppChoiceTile>(find.widgetWithText(AppChoiceTile, 'А → Я')).selected, isTrue);
    await choose('Применить');
    expect(browse.requests, hasLength(3));

    accountFirstPage.complete(const Result.failure(UnknownFailure()));
    await tester.pumpAndSettle();
    expect(find.text('Каталог недоступен'), findsOneWidget);
    expect(find.byType(AnimeCard), findsNothing);
    expect(tester.widget<AppButton>(sortButton).label, 'По алфавиту · А → Я');
    await tester.tap(find.text('Попробовать снова'));
    await tester.pumpAndSettle();
    expect(browse.requests, [(encoded, 1), (encoded, 1), (encoded, 1), (encoded, 1)]);
    expect(browse.sorts, [defaultCatalogSort, selected, selected, selected]);
    expect(find.byType(AnimeCard), findsWidgets);
    expect(tester.takeException(), isNull);
  });

  testWidgets('same-origin login returns to the selected Home poster without replay or extra reads', (tester) async {
    final auth = FakeAuthRepository();
    addTearDown(auth.close);
    var reads = 0;
    final catalog = FakeCatalogScreenRepository(
      load: (page) {
        reads++;
        return const FakeCatalogScreenRepository().getPage(page);
      },
    );
    final details = FakeAnimeScreenRepository(
      load: (id, slug) async => Result.success(
        AnimeScreenData(
          details: AnimeDetails(id: id, slug: slug, title: 'Аниме $id', genres: const [], isOngoing: false),
          episodes: const [],
        ),
      ),
    );
    await pumpTvApp(
      tester,
      const App(),
      wrapInScaffold: false,
      overrides: [
        authRepositoryProvider.overrideWithValue(auth),
        catalogRepositoryProvider.overrideWithValue(catalog),
        animeRepositoryProvider.overrideWithValue(details),
        favoritesRepositoryProvider.overrideWithValue(FakeFavoritesRepository()),
        watchedEpisodesRepositoryProvider.overrideWithValue(FakeWatchedEpisodesRepository()),
      ],
    );
    await tester.pumpAndSettle();
    final container = ProviderScope.containerOf(tester.element(find.byType(IntroScreen)));
    await tester.tap(find.byKey(const ValueKey('intro_guest')));
    await tester.pumpAndSettle();
    final secondPoster = find.byType(AnimeCard).at(1);
    expect(tester.widget<AnimeCard>(secondPoster).anime.id, 2);
    await tester.tap(secondPoster);
    await tester.pumpAndSettle();
    expect(find.byType(AnimeScreen), findsOneWidget);
    container.read(authControllerProvider.notifier).requestSignIn();
    await tester.pumpAndSettle();
    await container.read(authControllerProvider.notifier).signIn('fixture', 'fixture');
    await tester.pumpAndSettle();
    expect(find.byType(AnimeScreen), findsOneWidget);
    expect(reads, 2);
    await tester.binding.handlePopRoute();
    await tester.pumpAndSettle();
    expect(FocusManager.instance.primaryFocus?.context?.findAncestorWidgetOfExactType<AnimeCard>()?.anime.id, 2);
    expect(reads, 2);
    expect(tester.takeException(), isNull);
  });
}
