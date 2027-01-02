import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../support/test_app.dart';

void main() {
  for (final (size, dpr, expected) in [
    (const Size(640, 360), 1.0, 16.38),
    (const Size(960, 540), 1.0, 16.38),
    (const Size(960, 540), 2.0, 16.38),
    (const Size(1280, 720), 1.0, 18.0),
    (const Size(1920, 1080), 1.0, 27.0),
  ]) {
    testWidgets('TV body role uses logical viewport $size at DPR $dpr', (tester) async {
      await pumpTvApp(
        tester,
        Builder(
          builder: (context) {
            final style = AppTypography.descriptionOf(context) ?? (throw StateError('Missing body style'));
            final fontSize = style.fontSize ?? (throw StateError('Missing body size'));
            expect(style.fontSize, closeTo(expected, 0.001));
            expect(style.height, closeTo(28 / 18, 0.001));
            expect(MediaQuery.textScalerOf(context).scale(fontSize), closeTo(expected * 1.3, 0.001));
            return const SizedBox.shrink();
          },
        ),
        size: size,
        devicePixelRatio: dpr,
        textScale: 1.3,
      );
    });
  }

  for (final size in [const Size(390, 844), const Size(844, 390)]) {
    testWidgets('mobile body remains 16 before system scaling at $size', (tester) async {
      await pumpMobileApp(
        tester,
        Builder(
          builder: (context) {
            final style = AppTypography.descriptionOf(context) ?? (throw StateError('Missing body style'));
            final fontSize = style.fontSize ?? (throw StateError('Missing body size'));
            expect(style.fontSize, 16);
            expect(style.height, 24 / 16);
            expect(MediaQuery.textScalerOf(context).scale(fontSize), 32);
            return const SizedBox.shrink();
          },
        ),
        size: size,
        textScale: 2,
      );
    });
  }
}
