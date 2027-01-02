import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';

import '../theme/app_sizes.dart';

/// Measures the copy area inside an episode card.
///
/// Callers provide already formatted labels and the same styles used to paint
/// them, so layout and scroll calculations share one geometry definition.
class MediaCardMetrics {
  const MediaCardMetrics({
    required this.captionStyle,
    required this.direction,
    required this.label,
    required this.showCaption,
    required this.textScaler,
    required this.titleStyle,
    required this.width,
    this.caption,
    this.minimumHeight,
    this.maximumHeight,
    this.locale,
    this.trailingReserve = 0,
  });

  final String? caption;
  final TextStyle? captionStyle;
  final TextDirection direction;
  final String label;
  final double? minimumHeight;
  final double? maximumHeight;
  final Locale? locale;
  final bool showCaption;
  final TextScaler textScaler;
  final TextStyle? titleStyle;
  final double width;
  final double trailingReserve;

  double get imageHeight => width / AppSizes.episodeRatio;

  double get _textBlockHeight {
    final copyWidth = math.max<double>(1, width - AppSpacing.md * 2 - trailingReserve);
    final titleHeight = _textHeight(label, titleStyle, copyWidth);
    final captionHeight = switch ((showCaption, caption)) {
      (true, final String caption) => _textHeight(caption, captionStyle, copyWidth) + AppSpacing.xs,
      _ => 0.0,
    };

    return AppSpacing.md + titleHeight + captionHeight;
  }

  /// Shrink only decorative gradient space when a panel cannot fit the copy.
  double get copyTopPadding => switch (maximumHeight) {
    final double height => (height - _textBlockHeight).clamp(0.0, AppSpacing.xxl),
    null => AppSpacing.xxl,
  };

  double get copyHeight => copyTopPadding + _textBlockHeight;

  double get episodeHeight => math.max(minimumHeight ?? imageHeight, copyHeight);

  double _textHeight(String text, TextStyle? style, double maxWidth) {
    final painter = TextPainter(
      text: TextSpan(text: text, style: style),
      textDirection: direction,
      textScaler: textScaler,
      locale: locale,
      maxLines: 2,
    )..layout(maxWidth: maxWidth);
    final height = painter.height;
    painter.dispose();

    return height;
  }
}
