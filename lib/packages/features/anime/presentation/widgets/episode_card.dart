import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../domain/models/anime_episode.dart';
import 'episode_grid.dart';

class EpisodeCard extends StatelessWidget {
  const EpisodeCard({
    required this.episode,
    required this.onTap,
    this.autofocus = false,
    this.focusNode,
    this.isWatched = false,
    this.selected = false,
    this.episodeHeight,
    this.onFocusChanged,
    this.variant,
    this.longNumbers = false,
    this.panel = false,
    super.key,
  });

  final AnimeEpisode episode;
  final bool isWatched;
  final bool selected;
  final double? episodeHeight;
  final VoidCallback onTap;
  final bool autofocus;
  final FocusNode? focusNode;
  final ValueChanged<bool>? onFocusChanged;
  final int? variant;
  final bool longNumbers;
  final bool panel;

  @override
  Widget build(BuildContext context) {
    final watched = isWatched || episode.isWatched;
    final caption = EpisodeGrid.captionFor(episode);
    final label = '${caption.numberLabel}${variant == null ? '' : ', вариант $variant'}';
    final tv = AppLayoutScope.isTvOf(context);
    return _textOrMobileCard(caption, label, watched, tv);
  }

  Widget _textOrMobileCard(EpisodeCaption caption, String label, bool watched, bool tv) {
    final semantic = [label, ?caption.descriptiveTitle, if (selected) 'текущая', if (watched) 'просмотрена'].join(', ');
    return TvFocusTile(
      semanticLabel: semantic,
      onPressed: onTap,
      enabled: episode.canPlay,
      selected: selected,
      autofocus: autofocus,
      focusNode: focusNode,
      onFocusChanged: onFocusChanged,
      builder: (context, focused) => ExcludeSemantics(
        child: LayoutBuilder(
          builder: (context, constraints) {
            final size = MediaQuery.sizeOf(context);
            final scale = tv ? math.min(size.width / 1280, size.height / 720).clamp(0.91, 2.0) : 1.0;
            final compact = tv && panel && constraints.maxHeight < 150;
            final imageWidth = EpisodeGrid.mobileImageWidth(constraints.maxWidth);
            final tvImageWidth = (constraints.maxHeight * 16 / 9).clamp(0.0, constraints.maxWidth);
            final image = episode.previewUri == null
                ? null
                : SizedBox(
                    width: tv ? tvImageWidth : imageWidth,
                    height: (tv ? tvImageWidth : imageWidth) * 9 / 16,
                    child: ExcludeSemantics(
                      child: AppNetworkImage(
                        imageUrl: episode.previewUri.toString(),
                        errorWidget: const ColoredBox(
                          color: AppPalette.surfaceElevated,
                          child: Center(child: AnistarLogo()),
                        ),
                      ),
                    ),
                  );
            var titleStyle = AppTypography.episodeTitleOf(context);
            if (longNumbers && tv) {
              titleStyle = panel ? Theme.of(context).textTheme.titleLarge : AppTypography.sectionTitleOf(context);
            }
            final text = Padding(
              padding: const EdgeInsets.fromLTRB(8, 8, 32, 8),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(label, maxLines: compact ? 1 : 2, overflow: TextOverflow.ellipsis, style: titleStyle),
                  if (caption.descriptiveTitle case final title?)
                    Text(
                      title,
                      maxLines: compact ? 1 : 2,
                      overflow: TextOverflow.ellipsis,
                      style: AppTypography.episodeCaptionOf(context),
                    ),
                ],
              ),
            );
            final below = image != null && EpisodeGrid.mobileCaptionBelow(constraints.maxWidth);
            Widget content;
            if (image == null) {
              content = compact
                  ? SingleChildScrollView(physics: const NeverScrollableScrollPhysics(), child: text)
                  : text;
            } else if (below) {
              content = Column(crossAxisAlignment: CrossAxisAlignment.start, children: [image, text]);
            } else {
              content = Row(
                children: [
                  image,
                  Expanded(child: text),
                ],
              );
            }
            final measuredHeight = !tv && !constraints.hasTightHeight && constraints.maxWidth.isFinite
                ? EpisodeGrid.mobileTileHeight(context, constraints.maxWidth, episode, variant: variant)
                : null;
            final height = measuredHeight == null
                ? episodeHeight
                : math.max<double>(episodeHeight ?? 0, measuredHeight);
            return SizedBox(
              height: height,
              child: Stack(
                children: [
                  if (tv && image != null) Align(alignment: Alignment.topCenter, child: image),
                  if (tv && image != null)
                    Positioned(
                      left: 0,
                      right: 0,
                      bottom: 0,
                      child: DecoratedBox(
                        decoration: const BoxDecoration(
                          gradient: LinearGradient(
                            begin: Alignment.topCenter,
                            end: Alignment.bottomCenter,
                            colors: [Colors.transparent, Colors.black87],
                          ),
                        ),
                        child: text,
                      ),
                    ),
                  if (!tv || image == null)
                    Positioned.fill(
                      child: ColoredBox(color: AppPalette.surfaceElevated, child: content),
                    ),
                  if (selected)
                    Positioned.fill(
                      left: 1,
                      top: 1,
                      right: 1,
                      bottom: 1,
                      child: IgnorePointer(
                        child: DecoratedBox(
                          decoration: BoxDecoration(
                            borderRadius: BorderRadius.circular(14 * scale - 1),
                            border: const Border.fromBorderSide(BorderSide(color: AppPalette.primary, width: 2)),
                          ),
                        ),
                      ),
                    ),
                  if (watched)
                    const Positioned(
                      top: 8,
                      right: 8,
                      child: ExcludeSemantics(child: AppIcon(AppIconType.check, size: 20, color: AppPalette.success)),
                    ),
                  if (selected || focused)
                    Positioned(
                      bottom: 8,
                      right: 8,
                      child: ExcludeSemantics(
                        child: AppIcon(selected ? AppIconType.audioLines : AppIconType.play, size: 20),
                      ),
                    ),
                ],
              ),
            );
          },
        ),
      ),
    );
  }
}
