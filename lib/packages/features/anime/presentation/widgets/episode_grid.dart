import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';
import 'package:sizer/sizer.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../domain/models/anime_episode.dart';
import '../../domain/models/episode_number.dart';

/// A single geometry for lazy layout, skeletons and index-to-row scrolling.
final class EpisodeGrid {
  final int columns;
  final double tileWidth;
  final double tileHeight;
  final double columnGap;
  final double rowGap;
  final bool longNumbers;
  final bool hasPreviews;

  const EpisodeGrid._({
    required this.columns,
    required this.tileWidth,
    required this.tileHeight,
    required this.columnGap,
    required this.rowGap,
    required this.longNumbers,
    required this.hasPreviews,
  });

  double rowOffset(int index) => (index ~/ columns) * (tileHeight + rowGap);

  static double mobileImageWidth(double rowWidth) => ((rowWidth - 16) * 0.42).clamp(112.0, 190.0);
  static bool mobileCaptionBelow(double rowWidth) => rowWidth - mobileImageWidth(rowWidth) - 24 < 110;

  static EpisodeCaption captionFor(AnimeEpisode episode) {
    final number = episode.exactNumber;
    final titleNumber = EpisodeNumber.parse(episode.title);
    return EpisodeCaption(
      number: episode.number,
      title: episode.title,
      numberText: episode.numberText,
      named: number == null,
      titleIsNumber: number != null && titleNumber == number,
    );
  }

  /// Height of one touch row at its actual width, including scaled text and preview.
  static double mobileTileHeight(BuildContext context, double width, AnimeEpisode episode, {int? variant}) {
    final caption = captionFor(episode);
    final label = '${caption.numberLabel}${variant == null ? '' : ', вариант $variant'}';
    final imageWidth = mobileImageWidth(width);
    final hasImage = episode.previewUri != null;
    final below = hasImage && mobileCaptionBelow(width);
    final copyWidth = math.max<double>(1, hasImage && !below ? width - imageWidth - 40 : width - 40);
    double measure(String text, TextStyle? style) {
      final painter = TextPainter(
        text: TextSpan(text: text, style: DefaultTextStyle.of(context).style.merge(style)),
        textDirection: Directionality.of(context),
        textScaler: MediaQuery.textScalerOf(context),
        locale: Localizations.maybeLocaleOf(context),
        maxLines: 2,
      )..layout(maxWidth: copyWidth);
      final result = painter.height;
      painter.dispose();
      return result;
    }

    final description = caption.descriptiveTitle;
    final copy =
        measure(label, AppTypography.episodeTitleOf(context)) +
        (description == null ? 0 : 4 + measure(description, AppTypography.episodeCaptionOf(context))) +
        16;
    final imageHeight = hasImage ? imageWidth * 9 / 16 : 0.0;
    return math.max<double>(48, below ? imageHeight + copy : math.max(imageHeight, copy));
  }

  factory EpisodeGrid.measure(
    BuildContext context,
    double width,
    List<AnimeEpisode> episodes, {
    required bool tv,
    bool loading = false,
    bool panel = false,
    double? maxTileHeight,
    Map<String, int> variants = const {},
  }) {
    var gap = 16.0;
    var rowGap = 16.0;
    if (tv) {
      gap = panel ? 1.34.w.clamp(14.0, 32.0) : 1.88.w.clamp(18.0, 24.0);
      rowGap = panel ? gap : 4.45.h.clamp(24.0, 32.0);
    }
    final previews = loading || episodes.any((episode) => episode.previewUri != null);
    final longNumbers = episodes.any((episode) => (episode.numberText?.length ?? 0) >= 4);
    final shortNumbers = episodes.every((episode) {
      final number = episode.exactNumber;
      return number != null && number.fraction.isEmpty && number.whole.length <= 2;
    });
    var columns = 1;
    if (tv && panel) {
      columns = !previews && episodes.length > 12 && shortNumbers ? 4 : 3;
    } else if (tv && previews) {
      columns = episodes.length <= 10 ? 4 : 5;
    } else if (tv) {
      columns = episodes.length <= 10 ? 5 : 6;
    } else if (width >= 680 && (width - gap) / 2 >= 300) {
      columns = 2;
    }
    if (tv) {
      final scale = MediaQuery.textScalerOf(context).scale(16) / 16;
      final minimum = 96.0 * math.max(1, math.min(scale, 2));
      while (columns > 1 && (width - gap * (columns - 1)) / columns < minimum) {
        columns--;
      }
    }
    final tileWidth = math.max<double>(1, (width - gap * (columns - 1)) / columns);
    var titleStyle = AppTypography.episodeTitleOf(context);
    if (tv && longNumbers) {
      titleStyle = panel ? Theme.of(context).textTheme.titleLarge : AppTypography.sectionTitleOf(context);
    }
    var height = 48.0;
    if (tv) height = previews ? tileWidth * 9 / 16 : 76.0;
    for (final episode in episodes) {
      final caption = captionFor(episode);
      final variant = variants[episode.key];
      final label = '${caption.numberLabel}${variant == null ? '' : ', вариант $variant'}';
      if (tv) {
        final measured = MediaCardMetrics(
          width: tileWidth,
          label: label,
          caption: caption.descriptiveTitle,
          showCaption: true,
          minimumHeight: previews ? tileWidth * 9 / 16 : 76,
          titleStyle: titleStyle,
          captionStyle: AppTypography.episodeCaptionOf(context),
          textScaler: MediaQuery.textScalerOf(context),
          direction: Directionality.of(context),
          locale: Localizations.maybeLocaleOf(context),
          trailingReserve: 32,
        ).episodeHeight;
        height = math.max(height, measured);
      } else {
        height = math.max(height, mobileTileHeight(context, tileWidth, episode, variant: variant));
      }
    }
    if (tv && panel && maxTileHeight != null) {
      height = math.min(height, math.max<double>(1, maxTileHeight));
    }
    return EpisodeGrid._(
      columns: columns,
      tileWidth: tileWidth,
      tileHeight: height,
      columnGap: gap,
      rowGap: rowGap,
      longNumbers: longNumbers,
      hasPreviews: previews,
    );
  }
}
