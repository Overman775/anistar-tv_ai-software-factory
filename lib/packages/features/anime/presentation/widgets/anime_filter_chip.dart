import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../catalog/domain/models/catalog_filter.dart';

class AnimeFilterChip extends StatelessWidget {
  const AnimeFilterChip({
    required this.filter,
    required this.label,
    required this.focusNodes,
    required this.index,
    required this.maxWidth,
    required this.onSelected,
    required this.onFocused,
    super.key,
  });

  final CatalogFilter filter;
  final String label;
  final Map<String, FocusNode> focusNodes;
  final int index;
  final double maxWidth;
  final ValueChanged<CatalogFilter> onSelected;
  final void Function(BuildContext context, int index, bool focused) onFocused;

  @override
  Widget build(BuildContext context) => Builder(
    builder: (chipContext) => ConstrainedBox(
      constraints: BoxConstraints(maxWidth: math.min(360, maxWidth)),
      child: AppButton(
        label: label,
        semanticLabel: 'Показать аниме: $label',
        icon: const AppIcon(AppIconType.listFilter),
        variant: AppButtonVariant.metadata,
        adaptiveTv: true,
        focusNode: focusNodes.putIfAbsent(filter.path, () => FocusNode(debugLabel: filter.label)),
        onPressed: () => onSelected(filter),
        onFocusChanged: (focused) => onFocused(chipContext, index, focused),
      ),
    ),
  );
}
