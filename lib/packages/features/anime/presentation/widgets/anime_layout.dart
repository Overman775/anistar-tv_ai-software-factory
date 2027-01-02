import 'package:material_ui/material_ui.dart';
import 'package:sizer/sizer.dart';

/// Geometry shared by the details page and its loading placeholders.
abstract final class AnimeLayout {
  static double heroHeight(double width, {double textScale = 1}) =>
      baseHeroHeight(width) * textScale.clamp(1, double.infinity);

  static double baseHeroHeight(double width) {
    if (width >= 1200) {
      return 410;
    }

    return width >= 900 ? 380 : 470;
  }

  static double get horizontalInset => 3.75.w.clamp(36.0, 48.0);

  static double get verticalInset => 3.34.h.clamp(18.0, 24.0);

  static double rowGapOf(BuildContext _) => 4.45.h.clamp(24.0, 32.0);
}
