import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

/// Story text uses the detail page's scroll position on TV.
class AnimeDescription extends StatefulWidget {
  const AnimeDescription({required this.description, this.focusNode, this.forceTvFocus = false, super.key});

  final String description;
  final FocusNode? focusNode;
  final bool forceTvFocus;

  @override
  State<AnimeDescription> createState() => _AnimeDescriptionState();
}

class _AnimeDescriptionState extends State<AnimeDescription> {
  bool _open = false;
  bool _focused = false;

  @override
  Widget build(BuildContext context) {
    final tv = AppLayoutScope.isTvOf(context);
    final base = AppTypography.descriptionOf(context);
    final style = (tv ? base : base?.copyWith(fontSize: 16))?.copyWith(color: AppPalette.textSecondary);
    return LayoutBuilder(
      builder: (context, constraints) {
        final width = constraints.maxWidth.clamp(0.0, AppTypography.proseMaxWidth);
        final painter = TextPainter(
          text: TextSpan(text: widget.description, style: DefaultTextStyle.of(context).style.merge(style)),
          textDirection: Directionality.of(context),
          textScaler: MediaQuery.textScalerOf(context),
          locale: Localizations.maybeLocaleOf(context),
          maxLines: tv ? null : 4,
        )..layout(maxWidth: width);
        final overflowing = painter.didExceedMaxLines;
        final height = painter.height;
        painter.dispose();
        final content = Align(
          alignment: Alignment.topLeft,
          heightFactor: 1,
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: AppTypography.proseMaxWidth),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(widget.description, maxLines: tv || _open ? null : 4, overflow: TextOverflow.clip, style: style),
                if (!tv && (overflowing || _open))
                  TextButton(
                    onPressed: () => setState(() => _open = !_open),
                    child: Text(_open ? 'Свернуть' : 'Читать дальше'),
                  ),
              ],
            ),
          ),
        );
        if (!tv || widget.focusNode == null) return content;
        return Focus(
          focusNode: widget.focusNode,
          canRequestFocus: widget.forceTvFocus || height > MediaQuery.sizeOf(context).height * 0.22,
          onFocusChange: (focused) => setState(() => _focused = focused),
          child: Stack(
            clipBehavior: Clip.none,
            children: [
              content,
              if (_focused)
                Positioned(
                  left: -MediaQuery.sizeOf(context).width * 0.013,
                  top: MediaQuery.textScalerOf(context).scale(style?.fontSize ?? 18) * 0.25,
                  bottom: MediaQuery.textScalerOf(context).scale(style?.fontSize ?? 18) * 0.25,
                  width: (MediaQuery.sizeOf(context).width * 0.003).clamp(3.0, 8.0),
                  child: const IgnorePointer(
                    child: DecoratedBox(
                      key: ValueKey('story-focus-line'),
                      decoration: BoxDecoration(
                        color: AppPalette.primary,
                        borderRadius: BorderRadius.all(Radius.circular(99)),
                      ),
                    ),
                  ),
                ),
            ],
          ),
        );
      },
    );
  }
}
