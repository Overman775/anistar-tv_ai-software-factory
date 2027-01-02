import 'dart:ui' show SemanticsAction;

import 'package:anistar_tv/packages/features/player/presentation/widgets/player_progress.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_seek_bar.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:video_player/video_player.dart';

void main() {
  test('formats player time across minute and hour boundaries', () {
    expect(formatPlayerTime(const Duration(seconds: 5)), '0:05');
    expect(formatPlayerTime(const Duration(minutes: 2, seconds: 3)), '2:03');
    expect(formatPlayerTime(const Duration(hours: 1, minutes: 2, seconds: 3)), '1:02:03');
    expect(formatPlayerTime(const Duration(seconds: 73), duration: const Duration(hours: 1)), '0:01:13');
    expect(
      formatSeekOffset(const Duration(seconds: 5), const Duration(seconds: 10), const Duration(seconds: 90)),
      '−5\u00a0с',
    );
    expect(
      formatSeekOffset(const Duration(seconds: 75), const Duration(seconds: 10), const Duration(seconds: 90)),
      '+1:05',
    );
    expect(formatSeekOffset(Duration.zero, Duration.zero, const Duration(seconds: 90)), 'Начало');
    expect(
      formatSeekOffset(const Duration(seconds: 90), const Duration(seconds: 90), const Duration(seconds: 90)),
      'Конец',
    );
  });

  test('buffer stops at the range containing actual playback', () {
    final ranges = [
      DurationRange(const Duration(seconds: 2), const Duration(seconds: 5)),
      DurationRange(const Duration(seconds: 8), const Duration(seconds: 12)),
    ];
    expect(
      playerBufferedAt(ranges, const Duration(seconds: 3), const Duration(seconds: 10)),
      const Duration(seconds: 5),
    );
    expect(playerBufferedAt(ranges, const Duration(seconds: 6), const Duration(seconds: 10)), Duration.zero);
    expect(
      playerBufferedAt(ranges, const Duration(seconds: 9), const Duration(seconds: 10)),
      const Duration(seconds: 10),
    );
  });

  testWidgets('track and input use the same edges and final pointer position', (tester) async {
    final values = ValueNotifier(
      const PlayerSeekVisual(
        duration: Duration(seconds: 90),
        target: Duration.zero,
        shown: Duration.zero,
        buffered: Duration.zero,
      ),
    );
    addTearDown(values.dispose);
    final points = <double>[];
    final drags = <double>[];
    var releases = 0;
    await tester.pumpWidget(
      MaterialApp(
        home: Scaffold(
          body: Center(
            child: SizedBox(
              width: 300,
              child: PlayerSeekBar(
                value: values,
                onPoint: points.add,
                onDrag: drags.add,
                onRelease: () => releases++,
                onCancel: () => fail('Unexpected cancellation'),
              ),
            ),
          ),
        ),
      ),
    );
    final rect = tester.getRect(find.byType(PlayerSeekBar));
    expect(tester.getCenter(find.byKey(const ValueKey('player-seek-thumb'))).dx, rect.left);
    final gesture = await tester.startGesture(Offset(rect.left, rect.center.dy));
    await gesture.moveTo(Offset(rect.right, rect.center.dy));
    await gesture.up();
    expect(points.single, 0);
    expect(drags.last, 90);
    expect(releases, 1);
    values.value = const PlayerSeekVisual(
      duration: Duration(seconds: 90),
      target: Duration(seconds: 90),
      shown: Duration(seconds: 90),
      buffered: Duration.zero,
    );
    await tester.pump();
    expect(tester.getCenter(find.byKey(const ValueKey('player-seek-thumb'))).dx, rect.right);
  });

  testWidgets('focused track and thumb grow while their shared endpoint stays aligned', (tester) async {
    final values = ValueNotifier(
      const PlayerSeekVisual(
        duration: Duration(seconds: 90),
        target: Duration(seconds: 45),
        shown: Duration(seconds: 45),
        buffered: Duration.zero,
      ),
    );
    addTearDown(values.dispose);
    Widget bar(bool focused) => MaterialApp(
      home: Scaffold(
        body: Center(
          child: SizedBox(
            width: 300,
            child: PlayerSeekBar(
              value: values,
              focused: focused,
              onPoint: (_) => fail('Unexpected point'),
              onDrag: (_) => fail('Unexpected drag'),
              onRelease: () => fail('Unexpected release'),
              onCancel: () => fail('Unexpected cancel'),
            ),
          ),
        ),
      ),
    );
    await tester.pumpWidget(bar(false));
    final baseLine = tester.getSize(find.byKey(const ValueKey('player-seek-track'))).height;
    final baseThumb = tester.getSize(find.byKey(const ValueKey('player-seek-thumb'))).width;
    final center = tester.getCenter(find.byKey(const ValueKey('player-seek-thumb')));
    await tester.pumpWidget(bar(true));
    expect(tester.getSize(find.byKey(const ValueKey('player-seek-track'))).height, closeTo(baseLine * 1.55, .001));
    expect(tester.getSize(find.byKey(const ValueKey('player-seek-thumb'))).width, closeTo(baseThumb * 1.35, .001));
    expect(tester.getCenter(find.byKey(const ValueKey('player-seek-thumb'))), center);
  });

  testWidgets('semantic increase and decrease publish clamped accessible values', (tester) async {
    final semantics = tester.ensureSemantics();
    final values = ValueNotifier(
      const PlayerSeekVisual(
        duration: Duration(seconds: 90),
        target: Duration(seconds: 85),
        shown: Duration(seconds: 85),
        buffered: Duration.zero,
      ),
    );
    addTearDown(values.dispose);
    var increases = 0;
    var decreases = 0;
    try {
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: PlayerSeekBar(
              value: values,
              onPoint: (_) => fail('Unexpected pointer input'),
              onDrag: (_) => fail('Unexpected drag input'),
              onRelease: () => fail('Unexpected release'),
              onCancel: () => fail('Unexpected cancellation'),
              onIncrease: () => increases++,
              onDecrease: () => decreases++,
            ),
          ),
        ),
      );
      final data = tester.getSemantics(find.bySemanticsLabel('Позиция воспроизведения')).getSemanticsData();
      expect(data.value, '1:25 из 1:30');
      expect(data.increasedValue, '1:30 из 1:30');
      expect(data.decreasedValue, '1:15 из 1:30');
      final node = tester.getSemantics(find.bySemanticsLabel('Позиция воспроизведения'));
      node.owner?.performAction(node.id, SemanticsAction.increase);
      node.owner?.performAction(node.id, SemanticsAction.decrease);
      expect(increases, 1);
      expect(decreases, 1);
    } finally {
      semantics.dispose();
    }
  });

  testWidgets('unavailable timeline has no seek actions or pointer input', (tester) async {
    final semantics = tester.ensureSemantics();
    final values = ValueNotifier(
      const PlayerSeekVisual(
        duration: Duration.zero,
        target: Duration.zero,
        shown: Duration.zero,
        buffered: Duration.zero,
        enabled: false,
      ),
    );
    addTearDown(values.dispose);
    try {
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: PlayerSeekBar(
              value: values,
              onPoint: (_) => fail('Unavailable timeline accepted a point'),
              onDrag: (_) => fail('Unavailable timeline accepted a drag'),
              onRelease: () => fail('Unavailable timeline released a gesture'),
              onCancel: () => fail('Unavailable timeline cancelled a gesture'),
              onIncrease: () => fail('Unavailable timeline increased'),
              onDecrease: () => fail('Unavailable timeline decreased'),
            ),
          ),
        ),
      );
      final data = tester.getSemantics(find.bySemanticsLabel('Позиция воспроизведения')).getSemanticsData();
      expect(data.value, '0:00 из 0:00');
      expect(data.hasAction(SemanticsAction.increase), isFalse);
      expect(data.hasAction(SemanticsAction.decrease), isFalse);
      await tester.tap(find.byType(PlayerSeekBar));
      await tester.pump();
    } finally {
      semantics.dispose();
    }
  });
}
