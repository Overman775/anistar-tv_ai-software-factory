import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';

import '../../assets.dart';
import '../widgets/app_layout_scope.dart';

/// TV and touch typography plus content-specific roles used by media surfaces.
abstract final class AppTypography {
  static const fontFamily = FontFamily.manrope;
  static const proseMaxWidth = 720.0;

  /// Uses the logical window, leaving the system TextScaler to Text.
  static double _tvSize(BuildContext context, double value) {
    final size = MediaQuery.sizeOf(context);
    final scale = math.min(size.width / 1280, size.height / 720).clamp(0.91, 2.0);
    return value * scale;
  }

  /// Applies the TV window scale to the theme without changing TextScaler.
  static ThemeData themeForWindow(BuildContext context, ThemeData theme) {
    if (!AppLayoutScope.isTvOf(context)) return theme;
    return theme.copyWith(textTheme: theme.textTheme.apply(fontSizeFactor: _tvSize(context, 1)));
  }

  static TextTheme tv(TextTheme base) => base
      .apply(fontFamily: fontFamily)
      .copyWith(
        displaySmall: base.displaySmall?.copyWith(
          fontFamily: fontFamily,
          fontSize: 52,
          height: 58 / 52,
          fontWeight: FontWeight.w800,
          letterSpacing: -1,
        ),
        headlineLarge: base.headlineLarge?.copyWith(
          fontFamily: fontFamily,
          fontSize: 36,
          height: 44 / 36,
          fontWeight: FontWeight.w800,
          letterSpacing: -0.6,
        ),
        headlineMedium: base.headlineMedium?.copyWith(
          fontFamily: fontFamily,
          fontSize: 28,
          height: 34 / 28,
          fontWeight: FontWeight.w800,
          letterSpacing: -0.4,
        ),
        headlineSmall: base.headlineSmall?.copyWith(
          fontFamily: fontFamily,
          fontSize: 24,
          height: 30 / 24,
          fontWeight: FontWeight.w800,
        ),
        titleLarge: base.titleLarge?.copyWith(
          fontFamily: fontFamily,
          fontSize: 20,
          height: 26 / 20,
          fontWeight: FontWeight.w800,
        ),
        titleMedium: base.titleMedium?.copyWith(fontFamily: fontFamily, fontSize: 19, fontWeight: FontWeight.w500),
        titleSmall: base.titleSmall?.copyWith(fontFamily: fontFamily, fontSize: 16, fontWeight: FontWeight.w500),
        bodyLarge: base.bodyLarge?.copyWith(
          fontFamily: fontFamily,
          fontSize: 18,
          height: 28 / 18,
          fontWeight: FontWeight.w400,
        ),
        bodyMedium: base.bodyMedium?.copyWith(
          fontFamily: fontFamily,
          fontSize: 16,
          height: 24 / 16,
          fontWeight: FontWeight.w400,
        ),
        bodySmall: base.bodySmall?.copyWith(
          fontFamily: fontFamily,
          fontSize: 14,
          height: 20 / 14,
          fontWeight: FontWeight.w400,
        ),
        labelMedium: base.labelMedium?.copyWith(
          fontFamily: fontFamily,
          fontSize: 16,
          height: 22 / 16,
          fontWeight: FontWeight.w700,
        ),
        labelSmall: base.labelSmall?.copyWith(
          fontFamily: fontFamily,
          fontSize: 14,
          height: 20 / 14,
          fontWeight: FontWeight.w700,
        ),
        labelLarge: base.labelLarge?.copyWith(
          fontFamily: fontFamily,
          fontSize: 18,
          height: 24 / 18,
          fontWeight: FontWeight.w700,
          letterSpacing: 0.2,
        ),
      );

  static TextTheme mobile(TextTheme base) => base.copyWith(
    headlineLarge: base.headlineLarge?.copyWith(fontSize: 28, height: 1.2),
    headlineMedium: base.headlineMedium?.copyWith(fontSize: 24, height: 1.25),
    headlineSmall: base.headlineSmall?.copyWith(fontSize: 22, height: 1.25),
    titleLarge: base.titleLarge?.copyWith(fontSize: 20, height: 1.3),
    titleMedium: base.titleMedium?.copyWith(fontSize: 16, height: 1.35),
    bodyLarge: base.bodyLarge?.copyWith(fontSize: 16),
    bodyMedium: base.bodyMedium?.copyWith(fontSize: 16, height: 24 / 16),
    bodySmall: base.bodySmall?.copyWith(fontSize: 14, height: 20 / 14),
    labelLarge: base.labelLarge?.copyWith(fontSize: 16, height: 22 / 16),
  );

  static TextStyle? cardTitleOf(BuildContext context) => Theme.of(context).textTheme.titleSmall?.copyWith(
    fontSize: AppLayoutScope.isTvOf(context) ? _tvSize(context, 16) : 16,
    height: 22 / 16,
    fontWeight: FontWeight.w700,
  );

  static TextStyle? cardCaptionOf(BuildContext context) {
    final text = Theme.of(context).textTheme;

    return text.labelMedium?.copyWith(
      fontSize: AppLayoutScope.isTvOf(context) ? _tvSize(context, 16) : 14,
      height: AppLayoutScope.isTvOf(context) ? 24 / 16 : 20 / 14,
    );
  }

  static TextStyle? selectedTitleOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return text.headlineSmall?.copyWith(fontSize: 28, height: 34 / 28);

    return text.headlineMedium?.copyWith(
      fontFamily: fontFamily,
      fontSize: _tvSize(context, 52),
      fontWeight: FontWeight.w800,
      height: 58 / 52,
    );
  }

  static TextStyle? railHeadingOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return text.headlineSmall;

    return text.titleLarge?.copyWith(
      fontFamily: fontFamily,
      fontSize: _tvSize(context, 36),
      fontWeight: FontWeight.w800,
      height: 44 / 36,
    );
  }

  static TextStyle? railCardTitleOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return cardTitleOf(context);

    return text.titleSmall?.copyWith(
      fontFamily: fontFamily,
      fontSize: _tvSize(context, 16),
      fontWeight: FontWeight.w700,
      height: 22 / 16,
    );
  }

  static TextStyle? genreTitleOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return cardTitleOf(context);

    return text.titleSmall?.copyWith(
      fontFamily: fontFamily,
      fontSize: _tvSize(context, 16),
      fontWeight: FontWeight.w700,
      height: 22 / 16,
    );
  }

  static TextStyle? metadataTextOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return text.bodyMedium;

    return text.bodyMedium?.copyWith(fontFamily: fontFamily, fontSize: _tvSize(context, 18), height: 28 / 18);
  }

  static TextStyle? actionTextOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return text.labelLarge?.copyWith(fontSize: 16);

    return text.labelLarge?.copyWith(
      fontFamily: fontFamily,
      fontSize: _tvSize(context, 18),
      height: 24 / 18,
      fontWeight: FontWeight.w700,
    );
  }

  static TextStyle? metadataControlTextOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context))
      return text.labelMedium?.copyWith(fontSize: 14, height: 20 / 14, fontWeight: FontWeight.w700);

    return text.bodyMedium?.copyWith(
      fontFamily: fontFamily,
      fontSize: _tvSize(context, 16),
      height: 22 / 16,
      fontWeight: FontWeight.w700,
    );
  }

  static TextStyle? searchFieldOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return text.bodyLarge?.copyWith(fontSize: 16);

    return text.bodyLarge?.copyWith(fontFamily: fontFamily, fontSize: _tvSize(context, 18), height: 28 / 18);
  }

  static TextStyle? detailTitleOf(BuildContext context, {bool wide = false}) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) {
      return text.headlineSmall?.copyWith(fontSize: 28, height: 34 / 28);
    }

    return (wide ? text.headlineLarge : text.headlineMedium)?.copyWith(
      fontFamily: fontFamily,
      fontSize: _tvSize(context, 52),
      fontWeight: FontWeight.w800,
      height: 58 / 52,
    );
  }

  static TextStyle? descriptionOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return text.bodyMedium?.copyWith(fontSize: 16, height: 24 / 16);

    return text.bodyLarge?.copyWith(fontFamily: fontFamily, fontSize: _tvSize(context, 18), height: 28 / 18);
  }

  static TextStyle? sectionTitleOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return text.titleLarge?.copyWith(fontSize: 20, height: 26 / 20);

    return text.headlineSmall?.copyWith(
      fontFamily: fontFamily,
      fontSize: _tvSize(context, 24),
      fontWeight: FontWeight.w800,
      height: 30 / 24,
    );
  }

  static TextStyle? episodeTitleOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return text.bodyLarge?.copyWith(fontSize: 16, height: 24 / 16);

    return text.titleMedium?.copyWith(fontFamily: fontFamily, fontSize: _tvSize(context, 18), height: 28 / 18);
  }

  static TextStyle? episodeCaptionOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return text.bodyMedium?.copyWith(fontSize: 14, height: 20 / 14);

    return text.labelMedium?.copyWith(fontFamily: fontFamily, fontSize: _tvSize(context, 16), height: 24 / 16);
  }

  static TextStyle? playerTitleOf(BuildContext context) {
    final text = Theme.of(context).textTheme;

    return text.headlineMedium?.copyWith(
      fontFamily: fontFamily,
      fontSize: AppLayoutScope.isTvOf(context) ? _tvSize(context, 24) : 20,
      fontWeight: FontWeight.w600,
      height: 1.2,
    );
  }

  static TextStyle? playerEpisodeOf(BuildContext context) {
    final text = Theme.of(context).textTheme;

    return text.bodyLarge?.copyWith(
      fontFamily: fontFamily,
      fontSize: AppLayoutScope.isTvOf(context) ? _tvSize(context, 18) : 16,
    );
  }

  static TextStyle? playerTimeOf(BuildContext context) {
    final text = Theme.of(context).textTheme;

    return text.bodyLarge?.copyWith(
      fontFamily: fontFamily,
      fontSize: AppLayoutScope.isTvOf(context) ? _tvSize(context, 16) : 14,
    );
  }

  static TextStyle? stateTitleOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return text.headlineSmall;

    return text.headlineSmall?.copyWith(fontFamily: fontFamily, fontSize: _tvSize(context, 24), height: 30 / 24);
  }

  static TextStyle? stateBodyOf(BuildContext context) {
    final text = Theme.of(context).textTheme;
    if (!AppLayoutScope.isTvOf(context)) return text.bodyLarge;

    return text.bodyLarge?.copyWith(fontFamily: fontFamily, fontSize: _tvSize(context, 18), height: 28 / 18);
  }
}
