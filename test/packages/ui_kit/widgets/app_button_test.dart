import 'package:flutter/gestures.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../support/test_app.dart';

void main() {
  testWidgets('TV action uses the scaled label role and animated focus state', (tester) async {
    final focus = FocusNode();
    addTearDown(focus.dispose);
    await pumpTvApp(
      tester,
      Center(
        child: AppButton(label: 'Действие', focusNode: focus, onPressed: () => fail('Unexpected activation')),
      ),
    );
    final text = tester.widget<Text>(find.text('Действие'));
    expect(text.style?.fontSize, closeTo(18 * 0.91, 0.001));
    expect(text.style?.height, closeTo(24 / 18, 0.001));
    expect(text.style?.fontWeight, FontWeight.w700);
    focus.requestFocus();
    await tester.pump();
    expect(tester.widget<Text>(find.text('Действие')).style?.color, AppPalette.background);
    await tester.pump(const Duration(milliseconds: 220));
    expect(
      tester
          .widget<AnimatedScale>(find.ancestor(of: find.text('Действие'), matching: find.byType(AnimatedScale)).first)
          .scale,
      1.035,
    );
  });

  testWidgets('mobile metadata uses the compact label role', (tester) async {
    await pumpMobileApp(
      tester,
      Center(
        child: AppButton(
          label: 'Фильтр',
          variant: AppButtonVariant.metadata,
          onPressed: () => fail('Unexpected activation'),
        ),
      ),
    );
    final style = tester.widget<Text>(find.text('Фильтр')).style;
    expect(style?.fontSize, 14);
    expect(style?.height, closeTo(20 / 14, 0.001));
    expect(style?.fontWeight, FontWeight.w700);
  });
  testWidgets('choice ink remains legible for hover and focused press', (tester) async {
    final focus = FocusNode();
    var activations = 0;
    addTearDown(focus.dispose);
    await pumpTvApp(
      tester,
      Center(
        child: AppChoiceTile(label: 'Выбрано', selected: true, focusNode: focus, onPressed: () => activations++),
      ),
    );
    final mouse = await tester.createGesture(kind: PointerDeviceKind.mouse);
    await mouse.addPointer(location: tester.getCenter(find.text('Выбрано')));
    await tester.pump();
    expect(tester.widget<Text>(find.text('Выбрано')).style?.color, AppPalette.background);
    focus.requestFocus();
    await tester.pump();
    final touch = await tester.startGesture(tester.getCenter(find.text('Выбрано')));
    await tester.pump();
    expect(tester.widget<Text>(find.text('Выбрано')).style?.color, AppPalette.textPrimary);
    await touch.up();
    expect(activations, 1);
    await mouse.removePointer();
    focus.unfocus();
    await tester.pump();
    expect(tester.widget<AppChoiceTile>(find.byType(AppChoiceTile)).selected, isTrue);
  });
  testWidgets('busy action blocks key and touch repeats while retaining focus', (tester) async {
    final focus = FocusNode();
    addTearDown(focus.dispose);
    final settle = tester.pumpAndSettle;
    final key = tester.sendKeyEvent;
    var calls = 0;
    var busy = false;
    late StateSetter update;
    await pumpTvApp(
      tester,
      Center(
        child: StatefulBuilder(
          builder: (_, setState) {
            update = setState;

            return AppButton(
              label: 'Смотреть',
              focusNode: focus,
              autofocus: true,
              busy: busy,
              onPressed: () => calls++,
            );
          },
        ),
      ),
    );
    await settle();
    await key(LogicalKeyboardKey.select);
    update(() => busy = true);
    await tester.pump();
    await key(LogicalKeyboardKey.select);
    await tester.tap(find.text('Смотреть'));
    expect(calls, 1);
    expect(focus.hasFocus, isTrue);
    expect(find.byType(CircularProgressIndicator), findsOneWidget);
    update(() => busy = false);
    await settle();
    await key(LogicalKeyboardKey.select);
    expect(calls, 2);
  });

  testWidgets('disabled action cannot gain focus or activate', (tester) async {
    final focus = FocusNode();
    addTearDown(focus.dispose);
    var calls = 0;
    await pumpTvApp(
      tester,
      Center(
        child: AppButton(label: 'Недоступно', enabled: false, focusNode: focus, onPressed: () => calls++),
      ),
    );
    await tester.tap(find.text('Недоступно'));
    focus.requestFocus();
    await tester.pump();
    expect(focus.hasFocus, isFalse);
    expect(calls, 0);
  });

  testWidgets('large mobile text grows the button without clipping', (tester) async {
    await pumpMobileApp(
      tester,
      Center(
        child: SizedBox(
          width: 300,
          child: AppButton(label: 'Попробовать снова', onPressed: () => fail('Unexpected activation')),
        ),
      ),
      textScale: 2,
    );
    await tester.pumpAndSettle();
    expect(tester.getSize(find.byType(AppButton)).height, greaterThanOrEqualTo(48));
    expect(tester.takeException(), isNull);
  });

  for (final reduced in [false, true]) {
    testWidgets('button foreground and background switch together on first focus frames reduced=$reduced', (
      tester,
    ) async {
      final first = FocusNode();
      final second = FocusNode();
      addTearDown(first.dispose);
      addTearDown(second.dispose);
      await pumpTvApp(
        tester,
        Center(
          child: Row(
            mainAxisSize: MainAxisSize.min,
            children: [
              AppButton(label: 'Первое', focusNode: first, onPressed: () => fail('Unexpected activation')),
              AppButton(label: 'Второе', focusNode: second, onPressed: () => fail('Unexpected activation')),
            ],
          ),
        ),
        disableAnimations: reduced,
      );
      first.requestFocus();
      await tester.idle();
      await tester.pump();
      expect(tester.widget<Text>(find.text('Первое')).style?.color, AppPalette.background);
      expect(
        tester
            .widgetList<Container>(find.descendant(of: find.byType(AppButton).first, matching: find.byType(Container)))
            .any(
              (container) => switch (container.decoration) {
                BoxDecoration(:final color) => color == AppPalette.textPrimary,
                _ => false,
              },
            ),
        isTrue,
      );
      second.requestFocus();
      await tester.idle();
      await tester.pump();
      expect(tester.widget<Text>(find.text('Первое')).style?.color, AppPalette.onPrimary);
      expect(tester.widget<Text>(find.text('Второе')).style?.color, AppPalette.background);
      expect(
        tester
            .widgetList<Container>(find.descendant(of: find.byType(AppButton).first, matching: find.byType(Container)))
            .any(
              (container) => switch (container.decoration) {
                BoxDecoration(:final color) => color == AppPalette.primary,
                _ => false,
              },
            ),
        isTrue,
      );
    });
  }
}
