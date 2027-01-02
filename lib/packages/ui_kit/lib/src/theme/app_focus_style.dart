import 'package:material_ui/material_ui.dart';

import '../widgets/app_focus_border.dart';
import 'app_palette.dart';

/// Shared focus and hover treatment for menus, choices and controls.
abstract final class AppFocusStyle {
  static bool active(Set<WidgetState> states) =>
      !states.contains(WidgetState.disabled) &&
      (states.contains(WidgetState.focused) || states.contains(WidgetState.hovered));

  static BoxDecoration decoration({
    required bool focused,
    bool selected = false,
    bool pressed = false,
    Color restingColor = Colors.transparent,
    BorderRadius radius = AppRadii.medium,
  }) => BoxDecoration(
    color: pressed
        ? AppPalette.surfaceElevated
        : switch ((focused, selected)) {
            (true, _) => AppPalette.textPrimary,
            (_, true) => AppPalette.focusSurface,
            _ => restingColor,
          },
    borderRadius: radius,
    border: Border.all(color: focused ? AppPalette.focusOutline : Colors.transparent, width: AppSizes.focusStroke),
    boxShadow: focused ? const [BoxShadow(color: AppPalette.focusGlow, blurRadius: AppSizes.focusBlur)] : const [],
  );

  static ButtonStyle button({
    bool selected = false,
    BorderRadius radius = AppRadii.medium,
    double controlExtent = AppSizes.tvControl,
  }) =>
      TextButton.styleFrom(
        minimumSize: Size(controlExtent, controlExtent),
        foregroundColor: selected ? AppPalette.primary : AppPalette.textPrimary,
        disabledForegroundColor: AppPalette.textSecondary.withValues(alpha: 0.45),
        backgroundColor: Colors.transparent,
        shape: RoundedRectangleBorder(borderRadius: radius),
      ).copyWith(
        foregroundColor: WidgetStateProperty.resolveWith(
          (states) => switch ((active(states), selected)) {
            (true, _) => AppPalette.background,
            (false, true) => AppPalette.primary,
            _ => AppPalette.textPrimary,
          },
        ),
        side: const WidgetStatePropertyAll(BorderSide.none),
        overlayColor: const WidgetStatePropertyAll(AppPalette.accentSubtle),
        backgroundBuilder: (context, states, child) => AppFocusBorder(
          focused: states.contains(WidgetState.focused),
          radius: radius,
          child: DecoratedBox(
            decoration: decoration(
              focused: active(states),
              selected: selected,
              pressed: states.contains(WidgetState.pressed),
              radius: radius,
            ).copyWith(border: const Border(), boxShadow: const []),
            child: child,
          ),
        ),
      );
}
