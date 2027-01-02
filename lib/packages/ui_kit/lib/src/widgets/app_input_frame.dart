import 'package:material_ui/material_ui.dart';

import '../theme/app_palette.dart';

/// Visual frame for feature-owned text fields.
///
/// Controllers, validation and keyboard behaviour remain with the caller.
class AppInputFrame extends StatelessWidget {
  const AppInputFrame({required this.child, super.key, this.focusNode, this.hasError = false});

  final Widget child;
  final FocusNode? focusNode;
  final bool hasError;

  @override
  Widget build(BuildContext context) {
    final radius = AppRadii.mediumOf(context);
    Widget frame(bool focused) => DecoratedBox(
      position: DecorationPosition.foreground,
      decoration: BoxDecoration(
        borderRadius: radius,
        border: Border.all(
          color: switch ((hasError, focused)) {
            (true, _) => AppPalette.danger,
            (false, true) => AppPalette.focusOutline,
            _ => AppPalette.outline,
          },
          width: (2 * AppSizes.scaleOf(context)).clamp(2.0, 4.0),
        ),
      ),
      child: ClipRRect(borderRadius: radius, child: child),
    );
    final node = focusNode;
    return node == null ? frame(false) : ListenableBuilder(listenable: node, builder: (_, _) => frame(node.hasFocus));
  }
}
