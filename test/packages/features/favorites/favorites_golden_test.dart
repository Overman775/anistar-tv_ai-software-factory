// Each pump and snapshot observes a distinct navigation state.

import 'package:anistar_tv/packages/features/auth/auth_providers.dart';
import 'package:anistar_tv/packages/features/catalog/catalog_providers.dart';
import 'package:anistar_tv/packages/features/favorites/favorites_providers.dart';
import 'package:anistar_tv/packages/features/favorites/presentation/favorite_actions_sheet.dart';
import 'package:anistar_tv/packages/features/home/presentation/home_destination.dart';
import 'package:anistar_tv/packages/features/home/presentation/screens/home_screen.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../mocks/features/catalog/fake_catalog_screen_repository.dart';
import '../../../mocks/features/favorites/fake_favorites_repository.dart';
import '../../../support/test_app.dart';

void main() {
  testWidgets('TV expanded menu focuses Logs then Profile at 960x540 and 130%', (tester) async {
    var logOpens = 0;
    var signOuts = 0;
    const accountName = 'Тестовый пользователь';
    await pumpTvApp(
      tester,
      HomeScreen(
        onAnimeTap: (_) => fail('Unexpected navigation'),
        onSignOut: () => signOuts++,
        onOpenLogs: () => logOpens++,
        accountName: accountName,
      ),
      textScale: 1.3,
      disableAnimations: true,
      wrapInScaffold: false,
      overrides: [
        authAccessProvider.overrideWithValue(const AuthenticatedAccess('test')),
        favoritesAccountProvider.overrideWithValue('test'),
        catalogRepositoryProvider.overrideWithValue(const FakeCatalogScreenRepository()),
      ],
    );
    await tester.pumpAndSettle();
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowLeft);
    await tester.pumpAndSettle();
    final list = find.descendant(
      of: find.byKey(const ValueKey('catalog-navigation-rail')),
      matching: find.byType(ListView),
    );
    void expectFocusedAndVisible(String key) {
      final item = find.byKey(ValueKey(key));
      expect(item, findsOneWidget);
      expect(tester.widget<TextButton>(item).focusNode?.hasPrimaryFocus, isTrue);
      final bounds = tester.getRect(item);
      expect(tester.getRect(list).intersect(bounds), bounds, reason: 'The focused $key must fit in the menu viewport');
    }

    for (var i = 0; i < 4; i++) {
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pumpAndSettle();
    }
    expectFocusedAndVisible('catalog-logs');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pumpAndSettle();
    expectFocusedAndVisible('catalog-account');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pumpAndSettle();
    expectFocusedAndVisible('catalog-account');

    final sheet = find.byType(TvSideSheet);
    expect(sheet, findsNothing);
    expect((logOpens, signOuts), (0, 0));
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    expect(sheet, findsOneWidget);
    expect(find.descendant(of: sheet, matching: find.text('Профиль')), findsOneWidget);
    expect(find.descendant(of: sheet, matching: find.text(accountName)), findsOneWidget);
    expect(find.descendant(of: sheet, matching: find.widgetWithText(AppButton, 'Выйти из аккаунта')), findsOneWidget);
    expect((logOpens, signOuts), (0, 0));
    expect(tester.takeException(), isNull);
  });

  testWidgets('expanded navigation and right action sheet at tv', (tester) async {
    await pumpScreenGolden(
      tester,
      HomeScreen(
        onAnimeTap: (_) => fail('Unexpected activation'),
        onSignOut: () => fail('Unexpected logout'),
        onOpenLogs: () => fail('Unexpected logs'),
        onOpenGenres: () => fail('Unexpected genres'),
        accountName: 'anime_fan',
      ),
      wrapInScaffold: false,
      overrides: [
        authAccessProvider.overrideWithValue(const AuthenticatedAccess('test')),
        favoritesAccountProvider.overrideWithValue('test'),
        catalogRepositoryProvider.overrideWithValue(const FakeCatalogScreenRepository()),
        favoritesRepositoryProvider.overrideWithValue(FakeFavoritesRepository()),
      ],
    );
    await tester.pumpAndSettle();
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowLeft);
    await tester.pumpAndSettle();
    await expectScreenGolden('navigation_expanded');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowRight);
    await tester.pumpAndSettle();
    await tester.sendKeyDownEvent(LogicalKeyboardKey.select);
    await tester.sendKeyRepeatEvent(LogicalKeyboardKey.select);
    await tester.pump(const Duration(milliseconds: 549));
    expect(find.byType(FavoriteActionsSheet), findsNothing);
    await tester.pump(const Duration(milliseconds: 1));
    await tester.sendKeyUpEvent(LogicalKeyboardKey.select);
    await tester.pumpAndSettle();
    expect(find.byType(FavoriteActionsSheet), findsOneWidget);
    expect(tester.takeException(), isNull);
    await expectScreenGolden('actions_sheet');
  }, tags: ['golden']);

  testWidgets('favorites tab and website row at tv', (tester) async {
    final repository = FakeFavoritesRepository()..ids.add(1);
    await testScreenGolden(
      tester,
      'favorites',
      screen: HomeScreen(destination: HomeDestination.favorites, onAnimeTap: (_) => fail('Unexpected navigation')),
      wrapInScaffold: false,
      overrides: [
        authAccessProvider.overrideWithValue(const AuthenticatedAccess('test')),
        favoritesAccountProvider.overrideWithValue('test'),
        favoritesRepositoryProvider.overrideWithValue(repository),
      ],
    );
  }, tags: ['golden']);
}
