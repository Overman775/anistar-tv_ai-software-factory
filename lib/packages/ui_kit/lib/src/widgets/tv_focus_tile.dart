import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';

import '../theme/app_focus_style.dart';
import '../theme/app_palette.dart';
import 'app_focus_border.dart';
import 'app_layout_scope.dart';
import 'tv_focusable.dart';

/// Shared focus geometry and activation for image cards and choice rows.
class TvFocusTile extends StatelessWidget {
  const TvFocusTile({
    required this.builder,
    required this.onPressed,
    this.variant = TvFocusTileVariant.card,
    this.focusNode,
    this.autofocus = false,
    this.selected = false,
    this.scaleOnFocus = true,
    this.focusScale = 1.028,
    this.enabled = true,
    this.busy = false,
    this.onFocusChanged,
    this.onLongPressed,
    this.semanticLabel,
    this.interactionBuilder,
    super.key,
  });

  final TvFocusBuilder builder;
  final VoidCallback onPressed;
  final TvFocusTileVariant variant;
  final FocusNode? focusNode;
  final bool autofocus;
  final bool selected;
  final bool scaleOnFocus;
  final double focusScale;
  final bool enabled;
  final bool busy;
  final ValueChanged<bool>? onFocusChanged;
  final VoidCallback? onLongPressed;
  final String? semanticLabel;
  final TvFocusStateBuilder? interactionBuilder;

  @override
  Widget build(BuildContext context) => TvFocusable(
    selected: selected,
    focusNode: focusNode,
    autofocus: autofocus,
    enabled: enabled,
    busy: busy,
    onPressed: onPressed,
    onLongPressed: onLongPressed,
    onFocusChanged: onFocusChanged,
    semanticLabel: semanticLabel,
    stateBuilder: (context, state) {
      final focused = state.focused;
      final card = variant == TvFocusTileVariant.card;
      final canScale = card && scaleOnFocus && AppLayoutScope.isTvOf(context) && !AppMotion.reducedOf(context);
      final size = MediaQuery.sizeOf(context);
      final scale = AppLayoutScope.isTvOf(context)
          ? math.min(size.width / 1280, size.height / 720).clamp(0.91, 2.0)
          : 1.0;
      final radius = card ? BorderRadius.circular(14 * scale) : AppRadii.medium;
      final gap = AppLayoutScope.isTvOf(context) ? (4 * scale).clamp(3.0, 6.0) : 2.0;
      final stroke = AppLayoutScope.isTvOf(context) ? (3 * scale).clamp(3.0, 6.0) : 2.0;
      final decoration = AppFocusStyle.decoration(
        focused: focused || state.hovered,
        pressed: state.pressed,
        selected: selected,
        radius: radius,
        restingColor: card ? AppPalette.surface : Colors.transparent,
      );

      return AnimatedScale(
        scale: canScale && focused && !state.pressed ? focusScale : 1,
        duration: AppMotion.durationOf(context, focused ? AppMotion.standard : const Duration(milliseconds: 170)),
        curve: focused ? AppMotion.enterCurve : AppMotion.exitCurve,
        child: Stack(
          clipBehavior: Clip.none,
          children: [
            if (card)
              Positioned.fill(
                left: -gap - stroke,
                top: -gap - stroke,
                right: -gap - stroke,
                bottom: -gap - stroke,
                child: IgnorePointer(
                  child: AppFocusBorder(
                    focused: focused,
                    radius: BorderRadius.circular(14 * scale + gap + stroke),
                    width: stroke,
                    child: const SizedBox.expand(),
                  ),
                ),
              ),
            AppFocusBorder(
              focused: !card && focused,
              radius: radius,
              restingColor: switch ((card, selected)) {
                (true, _) => Colors.transparent,
                (false, true) => AppPalette.textSecondary,
                _ => AppPalette.outline,
              },
              child: AnimatedContainer(
                duration: Duration.zero,
                curve: focused ? AppMotion.enterCurve : AppMotion.exitCurve,
                decoration: decoration.copyWith(border: const Border(), boxShadow: const []),
                // Paint the stroke over the image. Its outer contour matches the
                // clip; BoxBorder deflates its inner contour by the stroke width.
                // Neither focus nor the outline changes the content's bounds.
                foregroundDecoration: BoxDecoration(
                  color: card && state.pressed ? AppPalette.textPrimary.withValues(alpha: 0.12) : Colors.transparent,
                  borderRadius: radius,
                  border: card ? const Border.fromBorderSide(BorderSide(color: AppPalette.outline)) : null,
                ),
                child: Opacity(
                  opacity: enabled ? 1 : 0.45,
                  child: ClipRRect(
                    borderRadius: radius,
                    child: Builder(
                      builder: (context) => interactionBuilder?.call(context, state) ?? builder(context, focused),
                    ),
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

enum TvFocusTileVariant { card, row }
