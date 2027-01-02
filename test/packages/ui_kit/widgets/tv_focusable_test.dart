// Separate key events and assertions verify each phase of the same hold.

import 'package:flutter/gestures.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../support/test_app.dart';

void main() {
  for (final blockWithBusy in [false, true]) {
    testWidgets('cancelled pointer can start a new hold after ${blockWithBusy ? 'busy' : 'disabled'}', (tester) async {
      var blocked = false;
      var holds = 0;
      late StateSetter update;
      TvFocusState? state;
      await pumpTvApp(
        tester,
        Center(
          child: StatefulBuilder(
            builder: (context, setState) {
              update = setState;
              return TvFocusable(
                enabled: blockWithBusy || !blocked,
                busy: blockWithBusy && blocked,
                onPressed: () => fail('Unexpected short activation'),
                onLongPressed: () => holds++,
                stateBuilder: (_, value) {
                  state = value;
                  return const SizedBox(width: 200, height: 100, child: Text('Карточка'));
                },
              );
            },
          ),
        ),
      );
      final point = tester.getCenter(find.text('Карточка'));
      final interrupted = await tester.startGesture(point);
      await tester.pump();
      expect(state?.pressed, isTrue);
      update(() => blocked = true);
      await tester.pump();
      await interrupted.cancel();
      update(() => blocked = false);
      await tester.pump();
      final next = await tester.startGesture(point);
      await tester.pump();
      expect(state?.pressed, isTrue);
      await tester.pump(const Duration(milliseconds: 600));
      expect(holds, 1);
      await next.up();
      expect(holds, 1);
    });
  }
  testWidgets('secondary mouse click cannot start a hold, including with another pointer', (tester) async {
    var holds = 0;
    var activations = 0;
    await pumpTvApp(
      tester,
      Center(
        child: TvFocusable(
          onPressed: () => activations++,
          onLongPressed: () => holds++,
          stateBuilder: (_, _) => const SizedBox(width: 200, height: 100, child: Text('Постер')),
        ),
      ),
    );
    final point = tester.getCenter(find.text('Постер'));
    final secondary = await tester.startGesture(point, kind: PointerDeviceKind.mouse, buttons: kSecondaryMouseButton);
    await secondary.up();
    await tester.pump(const Duration(milliseconds: 700));
    expect(holds, 0);
    expect(activations, 0);
    final primary = await tester.startGesture(point, pointer: 8);
    final other = await tester.startGesture(
      point,
      pointer: 9,
      kind: PointerDeviceKind.mouse,
      buttons: kSecondaryMouseButton,
    );
    await other.up();
    await primary.up();
    await tester.pump(const Duration(milliseconds: 700));
    expect(holds, 0);
  });
  testWidgets('activates once from the TV select key and exposes focus semantics', (tester) async {
    var calls = 0;
    await pumpTvApp(
      tester,
      TvFocusable(
        autofocus: true,
        semanticLabel: 'Открыть аниме',
        onPressed: () => calls++,
        stateBuilder: (_, state) => Text(state.focused ? 'В фокусе' : 'Без фокуса'),
      ),
      size: wideTvSize,
    );
    await tester.pump();

    await tester.sendKeyEvent(LogicalKeyboardKey.select);

    expect(calls, 1);
    expect(find.text('В фокусе'), findsOneWidget);
  });

  testWidgets('held OK opens the long action before release, only once', (tester) async {
    var opened = 0;
    var menus = 0;
    await pumpTvApp(
      tester,
      TvFocusable(
        autofocus: true,
        onPressed: () => opened++,
        onLongPressed: () => menus++,
        stateBuilder: (_, state) => const Text('Карточка'),
      ),
    );
    await tester.pump();
    await tester.sendKeyDownEvent(LogicalKeyboardKey.select);
    await tester.pump(const Duration(milliseconds: 549));
    expect(menus, 0);
    await tester.sendKeyRepeatEvent(LogicalKeyboardKey.select);
    expect(menus, 0);
    await tester.pump(const Duration(milliseconds: 1));
    expect(menus, 1);
    await tester.sendKeyRepeatEvent(LogicalKeyboardKey.select);
    expect(menus, 1);
    await tester.sendKeyUpEvent(LogicalKeyboardKey.select);
    expect(menus, 1);
    expect(opened, 0);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    expect(opened, 1);
  });

  testWidgets('touch hold opens before release and disposal cancels pending OK', (tester) async {
    var opened = 0;
    var menus = 0;
    await pumpTvApp(
      tester,
      TvFocusable(
        autofocus: true,
        onPressed: () => opened++,
        onLongPressed: () => menus++,
        stateBuilder: (_, state) => const Text('Карточка'),
      ),
    );
    await tester.pump();
    final gesture = await tester.startGesture(tester.getCenter(find.text('Карточка')));
    await tester.pump(const Duration(milliseconds: 599));
    expect(menus, 0);
    await tester.pump(const Duration(milliseconds: 1));
    expect(menus, 1);
    expect(opened, 0);
    await gesture.up();
    await tester.sendKeyDownEvent(LogicalKeyboardKey.select);
    await tester.pumpWidget(const SizedBox.shrink());
    await tester.pump(const Duration(milliseconds: 700));
    await tester.sendKeyUpEvent(LogicalKeyboardKey.select);
    // Disposal must not trigger another menu.
    expect(menus, 1);
  });

  testWidgets('losing focus cancels a pending held OK without opening either action', (tester) async {
    var calls = 0;
    await pumpTvApp(
      tester,
      TvFocusable(
        autofocus: true,
        onPressed: () => calls++,
        onLongPressed: () => calls++,
        stateBuilder: (_, state) => const Text('Карточка'),
      ),
    );
    await tester.pump();
    await tester.sendKeyDownEvent(LogicalKeyboardKey.select);
    FocusManager.instance.primaryFocus?.unfocus();
    await tester.pump(const Duration(milliseconds: 700));
    await tester.sendKeyUpEvent(LogicalKeyboardKey.select);
    expect(calls, 0);
  });

  testWidgets('pointer cancellation clears pressed state without activation', (tester) async {
    var calls = 0;
    TvFocusState? state;
    await pumpTvApp(
      tester,
      Center(
        child: TvFocusable(
          onPressed: () => calls++,
          stateBuilder: (_, value) {
            state = value;

            return const SizedBox(width: 200, height: 100, child: Text('Нажать'));
          },
        ),
      ),
    );
    final gesture = await tester.startGesture(tester.getCenter(find.text('Нажать')));
    await tester.pump();
    expect(state?.pressed, isTrue);
    await gesture.cancel();
    await tester.pump();
    expect(state?.pressed, isFalse);
    expect(calls, 0);
  });

  testWidgets('first repeat consumes the held key tail after focus moves to a menu', (tester) async {
    final card = FocusNode();
    final menu = FocusNode();
    addTearDown(card.dispose);
    addTearDown(menu.dispose);
    var opens = 0;
    var activations = 0;
    await pumpTvApp(
      tester,
      Column(
        children: [
          TvFocusable(
            focusNode: card,
            autofocus: true,
            onPressed: () => fail('Unexpected short action'),
            onLongPressed: () {
              opens++;
              menu.requestFocus();
            },
            stateBuilder: (_, state) => const Text('Карточка'),
          ),
          TvFocusable(focusNode: menu, onPressed: () => activations++, stateBuilder: (_, state) => const Text('Меню')),
        ],
      ),
    );
    await tester.pump();
    await tester.sendKeyDownEvent(LogicalKeyboardKey.select);
    await tester.pump(const Duration(milliseconds: 550));
    await tester.pump();
    await tester.sendKeyRepeatEvent(LogicalKeyboardKey.select);
    await tester.sendKeyUpEvent(LogicalKeyboardKey.select);
    expect(opens, 1);
    expect(menu.hasFocus, isTrue);
    expect(activations, 0);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    expect(activations, 1);
  });
}
