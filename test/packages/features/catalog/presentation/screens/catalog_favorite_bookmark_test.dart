import 'dart:async';

import 'package:anistar_tv/packages/features/auth/auth_providers.dart';
import 'package:anistar_tv/packages/features/catalog/catalog_providers.dart';
import 'package:anistar_tv/packages/features/catalog/domain/models/anime_page.dart';
import 'package:anistar_tv/packages/features/catalog/domain/models/anime_summary.dart';
import 'package:anistar_tv/packages/features/catalog/presentation/screens/catalog_screen.dart';
import 'package:anistar_tv/packages/features/favorites/favorites_providers.dart';
import 'package:anistar_tv/packages/features/home/presentation/home_destination.dart';
import 'package:anistar_tv/packages/features/home/presentation/screens/home_screen.dart';
import 'package:core/data.dart';
import 'package:flutter/widgets.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../../../mocks/features/catalog/fake_catalog_screen_repository.dart';
import '../../../../../mocks/features/favorites/fake_favorites_repository.dart';
import '../../../../../support/test_app.dart';

final _account = NotifierProvider<_CatalogFavoriteBookmarkTest, String?>(_CatalogFavoriteBookmarkTest.new);

class _CatalogFavoriteBookmarkTest extends Notifier<String?> {
  @override
  String? build() => null;
  String? get account => state;
  set account(String? account) => state = account;
}

const _anime = AnimeSummary(id: 1, slug: 'anime', title: 'Anime');

AnimePage _page(int page, {bool containsAnime = false, bool hasNext = false}) =>
    AnimePage(items: containsAnime ? [_anime] : [], page: page, hasNext: hasNext);

void main() {
  for (final mobile in [false, true]) {
    testWidgets('inactive retained home does not scan on routed section change mobile=$mobile', (tester) async {
      final destination = ValueNotifier(HomeDestination.home);
      addTearDown(destination.dispose);
      final favorites = FakeFavoritesRepository()..ids.add(1);
      final catalog = FakeCatalogScreenRepository(load: (_) async => Result.success(_page(1, containsAnime: true)));
      final screen = ValueListenableBuilder<HomeDestination>(
        valueListenable: destination,
        builder: (context, current, child) => HomeScreen(
          destination: current,
          onDestinationSelected: (value) => destination.value = value,
          onAnimeTap: (_) => fail('Unexpected activation'),
        ),
      );
      final overrides = [
        authAccessProvider.overrideWithValue(const AuthenticatedAccess('first')),
        favoritesAccountProvider.overrideWithValue('first'),
        catalogRepositoryProvider.overrideWithValue(catalog),
        favoritesRepositoryProvider.overrideWithValue(favorites),
      ];
      if (mobile) {
        await pumpMobileApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      } else {
        await pumpTvApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      }
      await tester.pumpAndSettle();
      expect(favorites.pages, isEmpty);
      expect(find.byType(MediaCardBookmark), findsNothing);
      destination.value = HomeDestination.favorites;
      await tester.pumpAndSettle();
      expect(favorites.pages, [1]);
      expect(find.byType(MediaCardBookmark), findsNothing);
      destination.value = HomeDestination.home;
      await tester.pumpAndSettle();
      expect(find.byType(MediaCardBookmark), findsOneWidget);
      expect(favorites.pages, [1]);
      expect(favorites.statusReads, isEmpty);
    });

    testWidgets('unknown catalog status never scans and confirmed state stays account scoped mobile=$mobile', (
      tester,
    ) async {
      final favorites = FakeFavoritesRepository();
      final catalog = FakeCatalogScreenRepository(load: (_) async => Result.success(_page(1, containsAnime: true)));
      final overrides = [
        authAccessProvider.overrideWith((ref) {
          final account = ref.watch(_account);
          return account == null ? const AnonymousAccess() : AuthenticatedAccess(account);
        }),
        favoritesAccountProvider.overrideWith((ref) => ref.watch(_account)),
        catalogRepositoryProvider.overrideWithValue(catalog),
        favoritesRepositoryProvider.overrideWithValue(favorites),
      ];
      final screen = CatalogScreen(onAnimeTap: (_) => fail('Unexpected activation'));
      if (mobile) {
        await pumpMobileApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      } else {
        await pumpTvApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      }
      await tester.pumpAndSettle();
      final container = ProviderScope.containerOf(tester.element(find.byType(CatalogScreen)));
      container.read(_account.notifier).account = 'first';
      await tester.pumpAndSettle();
      expect(favorites.pages, isEmpty);
      expect(find.byType(MediaCardBookmark), findsNothing);
      container.read(favoritesControllerProvider.notifier).observe(1, true);
      await tester.pumpAndSettle();
      expect(find.byType(MediaCardBookmark), findsOneWidget);
      container.read(favoritesControllerProvider.notifier).observe(1, false);
      await tester.pumpAndSettle();
      expect(find.byType(MediaCardBookmark), findsNothing);
      container.read(favoritesControllerProvider.notifier).observe(1, true);
      container.read(_account.notifier).account = 'second';
      await tester.pumpAndSettle();
      expect(find.byType(MediaCardBookmark), findsNothing);
      expect(favorites.pages, isEmpty);
    });

    testWidgets('reported membership is overridden by a newer confirmed removal mobile=$mobile', (tester) async {
      const reported = AnimeSummary(id: 1, slug: 'anime', title: 'Anime', isFavorite: true);
      final favorites = FakeFavoritesRepository();
      final catalog = FakeCatalogScreenRepository(
        load: (_) async => Result.success(AnimePage(items: const [reported], page: 1, hasNext: false)),
      );
      final overrides = [
        authAccessProvider.overrideWithValue(const AuthenticatedAccess('first')),
        favoritesAccountProvider.overrideWithValue('first'),
        catalogRepositoryProvider.overrideWithValue(catalog),
        favoritesRepositoryProvider.overrideWithValue(favorites),
      ];
      final screen = CatalogScreen(onAnimeTap: (_) => fail('Unexpected activation'));
      if (mobile) {
        await pumpMobileApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      } else {
        await pumpTvApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      }
      await tester.pumpAndSettle();
      expect(find.byType(MediaCardBookmark), findsOneWidget);
      final container = ProviderScope.containerOf(tester.element(find.byType(CatalogScreen)));
      container.read(favoritesControllerProvider.notifier).observe(1, false);
      await tester.pumpAndSettle();
      expect(find.byType(MediaCardBookmark), findsNothing);
      expect(favorites.pages, isEmpty);
    });

    testWidgets('late confirmed mutation cannot decorate another account mobile=$mobile', (tester) async {
      final response = Completer<Result<bool, Failure>>();
      final favorites = FakeFavoritesRepository()..change = (_) => response.future;
      final catalog = FakeCatalogScreenRepository(load: (_) async => Result.success(_page(1, containsAnime: true)));
      final overrides = [
        authAccessProvider.overrideWith((ref) {
          final account = ref.watch(_account);
          return account == null ? const AnonymousAccess() : AuthenticatedAccess(account);
        }),
        favoritesAccountProvider.overrideWith((ref) => ref.watch(_account)),
        catalogRepositoryProvider.overrideWithValue(catalog),
        favoritesRepositoryProvider.overrideWithValue(favorites),
      ];
      final screen = CatalogScreen(onAnimeTap: (_) => fail('Unexpected activation'));
      if (mobile) {
        await pumpMobileApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      } else {
        await pumpTvApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      }
      await tester.pumpAndSettle();
      final container = ProviderScope.containerOf(tester.element(find.byType(CatalogScreen)));
      container.read(_account.notifier).account = 'first';
      await tester.pumpAndSettle();
      final pending = container
          .read(favoritesControllerProvider.notifier)
          .setFavorite(animeId: 1, slug: 'anime', favorite: true);
      container.read(_account.notifier).account = 'second';
      await tester.pumpAndSettle();
      response.complete(const Result.success(true));
      await pending;
      await tester.pumpAndSettle();
      expect(find.byType(MediaCardBookmark), findsNothing);
      expect(favorites.pages, isEmpty);
    });

    testWidgets('hidden catalog defers changed-account reload until it is active mobile=$mobile', (tester) async {
      final active = ValueNotifier(true);
      addTearDown(active.dispose);
      final favorites = FakeFavoritesRepository();
      var catalogReads = 0;
      final catalog = FakeCatalogScreenRepository(
        load: (_) async {
          catalogReads++;
          return Result.success(_page(1, containsAnime: true));
        },
      );
      final screen = ValueListenableBuilder<bool>(
        valueListenable: active,
        builder: (_, visible, _) => CatalogScreen(active: visible, onAnimeTap: (_) => fail('Unexpected activation')),
      );
      final overrides = [
        authAccessProvider.overrideWith((ref) {
          final account = ref.watch(_account);
          return account == null ? const AnonymousAccess() : AuthenticatedAccess(account);
        }),
        favoritesAccountProvider.overrideWith((ref) => ref.watch(_account)),
        catalogRepositoryProvider.overrideWithValue(catalog),
        favoritesRepositoryProvider.overrideWithValue(favorites),
      ];
      if (mobile) {
        await pumpMobileApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      } else {
        await pumpTvApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      }
      await tester.pumpAndSettle();
      expect(catalogReads, 1);
      final container = ProviderScope.containerOf(tester.element(find.byType(CatalogScreen)));
      active.value = false;
      await tester.pumpAndSettle();
      container.read(_account.notifier).account = 'first';
      await tester.pump();
      expect(find.text('Anime'), findsNothing);
      expect(catalogReads, 1);
      active.value = true;
      await tester.pumpAndSettle();
      expect(find.text('Anime'), findsWidgets);
      expect(catalogReads, 2);
      expect(favorites.pages, isEmpty);
    });

    testWidgets('favorites page suppresses bookmark mobile=$mobile', (tester) async {
      final favorites = FakeFavoritesRepository()..ids.add(1);
      final screen = CatalogScreen(favoritesOnly: true, onAnimeTap: (_) => fail('Unexpected activation'));
      final overrides = [
        authAccessProvider.overrideWithValue(const AuthenticatedAccess('first')),
        favoritesAccountProvider.overrideWithValue('first'),
        favoritesRepositoryProvider.overrideWithValue(favorites),
      ];
      if (mobile) {
        await pumpMobileApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      } else {
        await pumpTvApp(tester, screen, overrides: overrides, wrapInScaffold: false);
      }
      await tester.pumpAndSettle();
      expect(find.text('Аниме 1'), findsWidgets);
      expect(find.byType(MediaCardBookmark), findsNothing);
      expect(favorites.pages, [1]);
    });
  }
}
