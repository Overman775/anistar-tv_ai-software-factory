import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';
import 'package:sizer/sizer.dart';

import '../widgets/app_layout_scope.dart';

/// Shared spacing, radius and dimensional tokens.
abstract final class AppSizes {
  static const double focusStroke = 2;
  static const double focusBlur = 12;
  static const double metadataControl = 36;
  static const double cardFocusScale = 1.045;
  static const double tvControl = 56;
  static const double touchControl = 48;
  static const double sideSheet = 440;
  static const double bottomSheetMaxWidth = 640;
  static const double posterRatio = 2 / 3;
  static const double landscapeRatio = 219 / 92;
  static const double episodeRatio = 16 / 9;

  static double get _tvScale => math.min(100.w / 1280, 100.h / 720).clamp(0.91, 2.0);

  static double scaleOf(BuildContext context) {
    if (!AppLayoutScope.isTvOf(context)) return 1;
    final size = MediaQuery.sizeOf(context);
    return math.min(size.width / 1280, size.height / 720).clamp(0.91, 2.0);
  }

  /// Standard TV action height from the logical window.
  static double get adaptiveTvControl => (56 * _tvScale).clamp(48.0, 96.0);

  /// Compact TV metadata filter height, keeping a 48 dp interaction area.
  static double get adaptiveTvMetadataControl => (44 * _tvScale).clamp(40.0, 80.0);
}

abstract final class AppSpacing {
  static const double xs = 4;
  static const double sm = 8;
  static const double md = 16;
  static const double lg = 24;
  static const double xl = 32;
  static const double xxl = 48;
  static const double xxxl = 64;

  /// Gap between adjacent standard TV controls, such as the search row.
  static double get adaptiveTvControlGap => 1.12.h.clamp(6.0, 8.0);
}

abstract final class AppRadii {
  static const small = BorderRadius.all(Radius.circular(10));
  static const medium = BorderRadius.all(Radius.circular(14));
  static const large = BorderRadius.all(Radius.circular(20));
  static const edge = BorderRadius.zero;
  static const pill = BorderRadius.all(Radius.circular(999));

  static BorderRadius smallOf(BuildContext context) => BorderRadius.circular(10 * AppSizes.scaleOf(context));
  static BorderRadius mediumOf(BuildContext context) => BorderRadius.circular(14 * AppSizes.scaleOf(context));
  static BorderRadius largeOf(BuildContext context) => BorderRadius.circular(20 * AppSizes.scaleOf(context));
}
