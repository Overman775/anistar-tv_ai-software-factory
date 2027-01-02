import 'package:material_ui/material_ui.dart';
import 'package:sizer/sizer.dart';

import '../theme/app_palette.dart';
import '../theme/app_typography.dart';
import 'app_focus_border.dart';
import 'app_icon.dart';
import 'app_layout_scope.dart';
import 'tv_focusable.dart';

/// A busy action retains its focus target while rejecting every repeat activation.
class AppButton extends StatelessWidget {
  const AppButton({
    required this.label,
    required this.onPressed,
    this.icon,
    this.variant = AppButtonVariant.primary,
    this.enabled = true,
    this.busy = false,
    this.autofocus = false,
    this.focusNode,
    this.onFocusChanged,
    this.minHeight,
    this.restingColor,
    this.adaptiveTv = false,
    this.iconOnly = false,
    this.videoPrimary = false,
    this.focusMotion = AppButtonFocusMotion.action,
    this.semanticLabel,
    super.key,
  });

  final String label;
  final VoidCallback onPressed;
  final Widget? icon;
  final AppButtonVariant variant;
  final bool enabled;
  final bool busy;
  final bool autofocus;
  final FocusNode? focusNode;
  final ValueChanged<bool>? onFocusChanged;

  /// Overrides the visual minimum for a specific layout role. Text may grow.
  final double? minHeight;

  final Color? restingColor;

  final bool adaptiveTv;
  final bool iconOnly;
  final bool videoPrimary;
  final AppButtonFocusMotion focusMotion;
  final String? semanticLabel;

  @override
  Widget build(BuildContext context) => TvFocusable(
    onPressed: onPressed,
    enabled: enabled,
    busy: busy,
    autofocus: autofocus,
    focusNode: focusNode,
    onFocusChanged: onFocusChanged,
    semanticLabel: semanticLabel ?? label,
    stateBuilder: (context, state) {
      final focused = state.focused;
      final tv = AppLayoutScope.isTvOf(context);
      final metadata = variant == AppButtonVariant.metadata;
      final video = variant == AppButtonVariant.video;
      final radius = switch ((video && iconOnly, metadata)) {
        (true, _) => AppRadii.pill,
        (false, true) => AppRadii.smallOf(context),
        _ => AppRadii.mediumOf(context),
      };
      final primary = variant == AppButtonVariant.primary;
      final highlighted = state.focused || state.hovered;
      final foreground = highlighted && !video
          ? AppPalette.background
          : switch (variant) {
              AppButtonVariant.primary => AppPalette.onPrimary,
              AppButtonVariant.neutral || AppButtonVariant.metadata => AppPalette.textPrimary,
              AppButtonVariant.danger => AppPalette.danger,
              AppButtonVariant.video => AppPalette.textPrimary,
            };
      final background = switch ((video, highlighted, primary, state.pressed)) {
        (true, _, _, _) => const Color(0xFF0D0F18).withValues(alpha: focused ? 0.78 : 0.62),
        (false, true, _, _) => AppPalette.textPrimary,
        (false, false, true, true) => AppPalette.primary.withValues(alpha: 0.82),
        (false, false, true, false) => AppPalette.primary,
        (false, false, false, true) => AppPalette.surfaceElevated,
        _ => restingColor ?? AppPalette.surface,
      };
      final double extent;
      final double glyph;
      final double gap;
      final double minWidth;
      final EdgeInsets padding;
      final adaptive = tv && adaptiveTv;
      final scale = AppSizes.scaleOf(context);
      final defaultExtent = tv ? AppSizes.tvControl : AppSizes.touchControl;
      final tvExtent = tv ? (56 * scale).clamp(48.0, 96.0) : defaultExtent;
      if (metadata) {
        extent = tv ? (44 * scale).clamp(40.0, 80.0) : 44;
        glyph = adaptive ? 2.23.vmin.clamp(14.0, 16.0) : 16.0;
        gap = adaptive ? 0.56.h.clamp(4.0, 6.0) : AppSpacing.xs;
        minWidth = 0;
        padding = adaptive
            ? EdgeInsets.symmetric(horizontal: 0.63.w.clamp(6.0, 8.0), vertical: 0.56.h.clamp(4.0, 6.0))
            : const EdgeInsets.symmetric(horizontal: AppSpacing.sm, vertical: AppSpacing.xs);
      } else {
        extent =
            minHeight ??
            switch ((video && videoPrimary, tv)) {
              (true, true) => 88 * scale,
              (true, false) => 64,
              _ => tvExtent,
            };
        glyph = switch ((video, tv)) {
          (true, true) => 40 * scale,
          (true, false) => 32,
          (false, true) => 24 * scale,
          (false, false) => 20,
        };
        gap = adaptive ? AppSpacing.adaptiveTvControlGap : AppSpacing.sm;
        minWidth = iconOnly ? extent : tvExtent;
        padding = switch ((video && iconOnly, adaptive)) {
          (true, _) => EdgeInsets.zero,
          (false, true) => EdgeInsets.symmetric(horizontal: 1.25.w.clamp(12.0, 16.0), vertical: 1.12.h.clamp(6.0, 8.0)),
          _ => const EdgeInsets.symmetric(horizontal: AppSpacing.md, vertical: AppSpacing.sm),
        };
      }
      final roleStyle = metadata ? AppTypography.metadataControlTextOf(context) : AppTypography.actionTextOf(context);
      final labelStyle = roleStyle?.copyWith(color: foreground, fontWeight: FontWeight.w700);

      final button = AppFocusBorder(
        focused: focused && !video,
        radius: radius,
        width: tv ? (2 * scale).clamp(2.0, 4.0) : 2,
        restingColor: AppPalette.outline,
        immediateStroke: tv && focusMotion == AppButtonFocusMotion.search,
        child: Container(
          constraints: BoxConstraints(minWidth: minWidth, minHeight: extent),
          decoration: BoxDecoration(color: background, borderRadius: radius),
          padding: padding,
          child: Opacity(
            opacity: enabled ? 1 : 0.45,
            child: IconTheme(
              data: IconThemeData(color: foreground, size: glyph),
              child: Row(
                mainAxisSize: MainAxisSize.min,
                mainAxisAlignment: MainAxisAlignment.center,
                children: [
                  if (busy) ...[
                    SizedBox.square(
                      dimension: glyph,
                      child: AppMotion.reducedOf(context)
                          ? const AppIcon(AppIconType.loaderCircle)
                          : CircularProgressIndicator(color: foreground, strokeWidth: 2),
                    ),
                    SizedBox(width: gap),
                  ] else if (icon case final icon?) ...[
                    ExcludeSemantics(child: icon),
                    if (!iconOnly) SizedBox(width: gap),
                  ],
                  if (!iconOnly)
                    Flexible(
                      child: ExcludeSemantics(
                        child: Text(label, textAlign: TextAlign.center, style: labelStyle),
                      ),
                    ),
                ],
              ),
            ),
          ),
        ),
      );

      if (video) {
        final gap = tv ? (4 * scale).clamp(3.0, 6.0) : 2.0;
        final stroke = tv ? (3 * scale).clamp(3.0, 6.0) : 2.0;
        final animatedVideo = AnimatedScale(
          scale: switch ((AppMotion.reducedOf(context), state.pressed, focused)) {
            (true, _, _) => 1,
            (false, true, _) => 0.978,
            (false, false, true) => 1.028,
            _ => 1,
          },
          duration: AppMotion.durationOf(context, switch ((state.pressed, focused)) {
            (true, _) => const Duration(milliseconds: 95),
            (false, true) => AppMotion.standard,
            _ => const Duration(milliseconds: 170),
          }),
          curve: focused ? AppMotion.enterCurve : AppMotion.exitCurve,
          child: Stack(
            clipBehavior: Clip.none,
            children: [
              Positioned.fill(
                left: -gap - stroke,
                right: -gap - stroke,
                top: -gap - stroke,
                bottom: -gap - stroke,
                child: IgnorePointer(
                  child: AnimatedOpacity(
                    opacity: focused ? 1 : 0,
                    duration: AppMotion.durationOf(context, AppMotion.focusBorderEnter),
                    child: DecoratedBox(
                      decoration: BoxDecoration(
                        borderRadius: BorderRadius.circular((iconOnly ? 999 : 14 * scale) + gap + stroke),
                        border: Border.all(color: AppPalette.focusOutline, width: stroke),
                      ),
                    ),
                  ),
                ),
              ),
              button,
            ],
          ),
        );
        if (tv) return animatedVideo;
        return ConstrainedBox(
          constraints: const BoxConstraints(minWidth: AppSizes.touchControl, minHeight: AppSizes.touchControl),
          child: Center(widthFactor: 1, heightFactor: 1, child: animatedVideo),
        );
      }
      final animated = AnimatedScale(
        scale: switch ((AppMotion.reducedOf(context), state.pressed, focused, metadata)) {
          (true, _, _, _) => 1,
          (false, true, _, _) => 0.96,
          (false, false, true, _) => focusMotion == AppButtonFocusMotion.search || metadata ? 1.025 : 1.035,
          _ => 1,
        },
        duration: AppMotion.durationOf(
          context,
          state.pressed || focused ? const Duration(milliseconds: 220) : const Duration(milliseconds: 150),
        ),
        curve: focused ? AppMotion.enterCurve : AppMotion.exitCurve,
        child: button,
      );
      if (!metadata) return animated;

      return ConstrainedBox(
        constraints: const BoxConstraints(minWidth: AppSizes.touchControl, minHeight: AppSizes.touchControl),
        child: Center(widthFactor: 1, heightFactor: 1, child: animated),
      );
    },
  );
}

enum AppButtonVariant { primary, neutral, danger, metadata, video }

enum AppButtonFocusMotion { action, search }
