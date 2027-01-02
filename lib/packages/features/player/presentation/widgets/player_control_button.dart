import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

/// Playback owns the command and focus node; UI Kit owns its visual state.
class PlayerControlButton extends StatelessWidget {
  const PlayerControlButton({
    required this.buttonKey,
    required this.label,
    required this.child,
    required this.onPressed,
    this.focusNode,
    this.primary = false,
    this.size = PlayerControlSize.standard,
    super.key,
  });

  final String buttonKey;
  final String label;
  final Widget child;
  final VoidCallback? onPressed;
  final FocusNode? focusNode;
  final bool primary;
  final PlayerControlSize size;

  @override
  Widget build(BuildContext context) => Tooltip(
    message: label,
    excludeFromSemantics: true,
    child: Builder(
      builder: (context) {
        final tv = AppLayoutScope.isTvOf(context);
        final viewport = MediaQuery.sizeOf(context);
        final scale = tv ? math.min(viewport.width / 1280, viewport.height / 720).clamp(0.91, 2.0) : 1.0;
        final extent = switch ((size, tv)) {
          (PlayerControlSize.back, true) => 48 * scale,
          (PlayerControlSize.seek, true) => 64 * scale,
          (PlayerControlSize.back, false) => 48.0,
          (PlayerControlSize.seek, false) => 48.0,
          _ => null,
        };
        final mobilePrimary = !tv && primary;
        final button = AppButton(
          key: ValueKey(buttonKey),
          label: label,
          semanticLabel: label,
          icon: child,
          iconOnly: true,
          variant: mobilePrimary ? AppButtonVariant.primary : AppButtonVariant.video,
          videoPrimary: primary,
          minHeight: mobilePrimary ? 64 : extent,
          enabled: onPressed != null,
          focusNode: focusNode,
          onPressed: () => onPressed?.call(),
        );
        return mobilePrimary ? ClipOval(child: button) : button;
      },
    ),
  );
}

enum PlayerControlSize { standard, back, seek }
