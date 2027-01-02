import 'package:anistar_tv/packages/features/catalog/presentation/widgets/catalog_rail_motion.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';

void main() {
  for (final (index, expected) in [(1, 50.0), (2, 300.0)]) {
    testWidgets('rail moves $expected px in 16 ms towards slot $index', (tester) async {
      final scroll = ScrollController();
      await tester.pumpWidget(
        MaterialApp(
          home: SingleChildScrollView(
            controller: scroll,
            scrollDirection: Axis.horizontal,
            child: const SizedBox(width: 2000, height: 100),
          ),
        ),
      );
      final motion = CatalogRailMotion(scroll, tester)..retarget(index, 200, animate: true);
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 16));
      expect(scroll.offset, closeTo(expected, 0.01));
      motion.dispose();
      await tester.pumpWidget(const SizedBox.shrink());
      scroll.dispose();
    });
  }
}
