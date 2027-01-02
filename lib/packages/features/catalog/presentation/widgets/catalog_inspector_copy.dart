import 'dart:async';
import 'dart:math' as math;

import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';
import 'package:sizer/sizer.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../domain/models/anime_summary.dart';
import '../../domain/models/catalog_filter.dart';
import 'catalog_inspector_rating.dart';

class CatalogInspectorCopy extends StatelessWidget {
  const CatalogInspectorCopy({
    required this.anime,
    this.catalogPresentation = false,
    this.actions,
    this.lastGenreFocus,
    this.onGenreTap,
    this.genreFocus,
    this.onGenreTop,
    this.onGenreRight,
    this.onGenreBottom,
    super.key,
  });

  final AnimeSummary anime;
  final bool catalogPresentation;
  final Widget? actions;
  final FocusNode? lastGenreFocus;
  final void Function(AnimeSummary, CatalogFilter)? onGenreTap;
  final Map<String, FocusNode>? genreFocus;
  final ValueChanged<FocusNode>? onGenreTop;
  final ValueChanged<FocusNode>? onGenreRight;
  final VoidCallback? onGenreBottom;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context).textTheme;
    final secondary = (AppTypography.metadataTextOf(context) ?? theme.bodyMedium)?.copyWith(
      color: AppPalette.textSecondary,
    );
    final update = anime.updateMessage;
    final nodes = <FocusNode>[];
    final genreIcon = 2.23.vmin.clamp(14.0, 16.0);
    final genres = _genres(secondary, nodes, genreIcon);
    final titleStyle = AppTypography.selectedTitleOf(context) ?? theme.headlineMedium;

    return LayoutBuilder(
      builder: (context, constraints) {
        final focusInset = math.max(4 * AppSizes.scaleOf(context), constraints.maxWidth * 0.035 / 2);
        final contentHeight = math.max<double>(0, constraints.maxHeight - focusInset);
        final titlePainter = TextPainter(
          text: TextSpan(text: anime.title, style: titleStyle),
          textDirection: Directionality.of(context),
          textScaler: MediaQuery.textScalerOf(context),
          locale: Localizations.maybeLocaleOf(context),
          maxLines: 2,
        )..layout(maxWidth: math.max(0, constraints.maxWidth - focusInset * 2));
        final metadataPainter = TextPainter(
          text: TextSpan(text: 'Ag', style: secondary),
          textDirection: Directionality.of(context),
          textScaler: MediaQuery.textScalerOf(context),
          locale: Localizations.maybeLocaleOf(context),
          maxLines: 1,
        )..layout();
        final lineHeight = metadataPainter.height;
        final mandatoryHeight =
            (anime.rating == null ? 0 : lineHeight) +
            (genres.isEmpty ? 0 : math.max(lineHeight, 40 * AppSizes.scaleOf(context))) +
            (update == null && anime.publicationDate == null ? 0 : lineHeight) +
            AppSpacing.sm * 3;
        final compactMetadata =
            catalogPresentation && titlePainter.height + mandatoryHeight + lineHeight > contentHeight;
        final compactTitle = catalogPresentation
            ? titlePainter.height + mandatoryHeight > contentHeight
            : titlePainter.height > contentHeight;
        metadataPainter.dispose();
        titlePainter.dispose();
        return SingleChildScrollView(
          primary: false,
          padding: EdgeInsets.fromLTRB(focusInset, 0, focusInset, focusInset),
          child: ConstrainedBox(
            constraints: BoxConstraints(minHeight: contentHeight),
            child: IntrinsicHeight(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    spacing: AppSpacing.sm,
                    children: [
                      Text(
                        anime.title,
                        maxLines: 2,
                        overflow: TextOverflow.ellipsis,
                        style: compactTitle ? AppTypography.railHeadingOf(context) : titleStyle,
                      ),
                      Wrap(
                        spacing: AppSpacing.md,
                        runSpacing: AppSpacing.xs,
                        crossAxisAlignment: WrapCrossAlignment.center,
                        children: [
                          if (anime.rating != null) CatalogInspectorRating(rating: anime.rating),
                          if (anime.year case final value? when catalogPresentation && !compactMetadata)
                            Text(value, style: secondary),
                          if (anime.seriesInfo case final value? when !compactMetadata) Text(value, style: secondary),
                          if (anime.voiceover case final value?
                              when !compactMetadata &&
                                  (!catalogPresentation || value.trim().toLowerCase() != 'русская озвучка'))
                            Text(value, style: secondary),
                          if (anime.publicationDate case final value? when !catalogPresentation)
                            Text(value, style: secondary),
                        ],
                      ),
                      if (genres.isNotEmpty)
                        Focus(
                          canRequestFocus: false,
                          onKeyEvent: (_, event) => _genreKey(event, nodes),
                          child: Wrap(
                            spacing: AppSpacing.sm,
                            runSpacing: AppSpacing.xs,
                            crossAxisAlignment: WrapCrossAlignment.center,
                            children: genres,
                          ),
                        ),
                    ],
                  ),
                  Expanded(
                    // Intrinsic height excludes the description so only mandatory rows can require scrolling.
                    child: SizedOverflowBox(
                      size: Size.zero,
                      child: _CatalogDescription(
                        description: compactMetadata ? null : anime.description,
                        style: secondary,
                      ),
                    ),
                  ),
                  if (catalogPresentation && (update != null || anime.publicationDate != null))
                    Row(
                      crossAxisAlignment: CrossAxisAlignment.baseline,
                      textBaseline: TextBaseline.alphabetic,
                      children: [
                        if (update != null) Flexible(child: Text(update, style: theme.bodyMedium)),
                        if (update != null && anime.publicationDate != null)
                          Padding(
                            padding: const EdgeInsets.symmetric(horizontal: AppSpacing.sm),
                            child: Text('•', style: secondary),
                          ),
                        if (anime.publicationDate case final date?) Text(date, style: secondary, softWrap: false),
                      ],
                    )
                  else if (update == null)
                    ExcludeSemantics(child: Text(' ', style: theme.bodyMedium))
                  else
                    Text(update, style: theme.bodyMedium),
                  if (actions case final actions?) ...[const SizedBox(height: AppSpacing.sm), actions],
                ],
              ),
            ),
          ),
        );
      },
    );
  }

  List<Widget> _genres(TextStyle? style, List<FocusNode> nodes, double iconSize) {
    final labels = anime.genres;
    final onTap = onGenreTap;
    if (onTap == null || anime.genreFilters.isEmpty) {
      return [for (final label in labels) Text(label, style: style)];
    }
    final filters = {for (final filter in anime.genreFilters) filter.label.toLowerCase(): filter};
    final matches = labels.map((label) => filters[label.toLowerCase()]).toList(growable: false);
    final lastActive = matches.lastIndexWhere((filter) => filter != null);

    return [
      for (final (index, filter) in matches.indexed)
        if (filter == null)
          Text(labels[index], style: style)
        else
          _genreButton(filter, onTap, _genreNode(filter, index, nodes, last: index == lastActive), iconSize),
    ];
  }

  FocusNode? _genreNode(CatalogFilter filter, int index, List<FocusNode> nodes, {required bool last}) {
    final focus = (last ? lastGenreFocus : null) ?? genreFocus?.putIfAbsent('${filter.path}:$index', FocusNode.new);
    if (focus != null) nodes.add(focus);

    return focus;
  }

  KeyEventResult _genreKey(KeyEvent event, List<FocusNode> nodes) {
    final index = nodes.indexWhere((node) => node.hasPrimaryFocus);
    if (index < 0) return KeyEventResult.ignored;
    final key = event.logicalKey;
    if (key != LogicalKeyboardKey.arrowLeft &&
        key != LogicalKeyboardKey.arrowRight &&
        key != LogicalKeyboardKey.arrowUp &&
        key != LogicalKeyboardKey.arrowDown) {
      return KeyEventResult.ignored;
    }
    if (event is KeyDownEvent || event is KeyRepeatEvent) {
      final current = nodes[index];
      if (key == LogicalKeyboardKey.arrowLeft) {
        nodes.elementAtOrNull(index - 1)?.requestFocus();
      } else if (key == LogicalKeyboardKey.arrowRight) {
        final next = nodes.elementAtOrNull(index + 1);
        if (next == null) {
          onGenreRight?.call(current);
        } else {
          next.requestFocus();
        }
      } else {
        final down = key == LogicalKeyboardKey.arrowDown;
        final neighbor = _verticalGenre(current, nodes, down: down);
        if (neighbor != null) {
          neighbor.requestFocus();
        } else if (down) {
          onGenreBottom?.call();
        } else {
          onGenreTop?.call(current);
        }
      }
    }

    return KeyEventResult.handled;
  }

  FocusNode? _verticalGenre(FocusNode current, List<FocusNode> nodes, {required bool down}) {
    final origin = current.rect.center;
    var vertical = double.infinity;
    var horizontal = double.infinity;
    FocusNode? nearest;
    for (final node in nodes) {
      if (node.context == null || !node.canRequestFocus) continue;
      final center = node.rect.center;
      final y = down ? center.dy - origin.dy : origin.dy - center.dy;
      if (y < 0.5) continue;
      final x = (center.dx - origin.dx).abs();
      if (y < vertical - 0.5 || (y <= vertical + 0.5 && x < horizontal)) {
        nearest = node;
        vertical = y;
        horizontal = x;
      }
    }

    return nearest;
  }

  Widget _genreButton(
    CatalogFilter filter,
    void Function(AnimeSummary, CatalogFilter) onTap,
    FocusNode? focusNode,
    double iconSize,
  ) {
    focusNode?.debugLabel = filter.label;

    return Builder(
      builder: (context) => AppButton(
        key: ValueKey(filter.path),
        focusNode: focusNode,
        label: filter.label,
        variant: AppButtonVariant.metadata,
        adaptiveTv: true,
        icon: AppIcon(AppIconType.listFilter, size: iconSize),
        onFocusChanged: (focused) {
          if (focused) {
            unawaited(
              Scrollable.ensureVisible(
                context,
                alignment: 0.5,
                duration: AppMotion.durationOf(context, AppMotion.fast),
              ),
            );
          }
        },
        onPressed: () => onTap(anime, filter),
      ),
    );
  }
}

class _CatalogDescription extends StatelessWidget {
  const _CatalogDescription({required this.description, required this.style});

  final String? description;
  final TextStyle? style;

  @override
  Widget build(BuildContext context) {
    final description = this.description;
    if (description == null) return const SizedBox.shrink();
    final resolvedStyle = DefaultTextStyle.of(context).style.merge(style);

    return Padding(
      padding: const EdgeInsets.symmetric(vertical: AppSpacing.sm),
      child: LayoutBuilder(
        builder: (context, constraints) {
          final painter = TextPainter(
            text: TextSpan(text: description, style: resolvedStyle),
            textDirection: Directionality.of(context),
            textScaler: MediaQuery.textScalerOf(context),
            hyphens: Hyphens.hidden,
          );
          final lines = (constraints.maxHeight / painter.preferredLineHeight).floor();
          if (lines < 1) {
            painter.dispose();

            return Semantics(label: description);
          }
          painter.maxLines = lines;
          final text = _fitDescription(painter, description, constraints, resolvedStyle);
          painter.dispose();

          return Align(
            alignment: Alignment.topLeft,
            child: Text(
              text,
              style: resolvedStyle,
              maxLines: lines,
              semanticsLabel: description,
              hyphens: Hyphens.hidden,
            ),
          );
        },
      ),
    );
  }

  String _fitDescription(TextPainter painter, String description, BoxConstraints constraints, TextStyle style) {
    painter.layout(maxWidth: constraints.maxWidth);
    if (!painter.didExceedMaxLines && painter.height <= constraints.maxHeight) {
      return description;
    }

    final boundaries = [0, ...RegExp(r'\s+').allMatches(description).map((match) => match.start)];
    var low = 0;
    var high = boundaries.length;
    while (low + 1 < high) {
      final middle = (low + high) ~/ 2;
      final candidate = '${description.substring(0, boundaries[middle]).trimRight()}…';
      painter
        ..text = TextSpan(text: candidate, style: style)
        ..layout(maxWidth: constraints.maxWidth);
      if (painter.didExceedMaxLines || painter.height > constraints.maxHeight) {
        high = middle;
      } else {
        low = middle;
      }
    }

    return '${description.substring(0, boundaries[low]).trimRight()}…';
  }
}
