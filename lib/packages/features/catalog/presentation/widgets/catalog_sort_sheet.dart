import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../domain/models/catalog_sort.dart';
import 'catalog_sort_row.dart';

String sortCriterionLabel(CatalogSortCriterion criterion) => switch (criterion) {
  CatalogSortCriterion.date => 'По дате',
  CatalogSortCriterion.popularity => 'По популярности',
  CatalogSortCriterion.visits => 'По посещаемости',
  CatalogSortCriterion.comments => 'По комментариям',
  CatalogSortCriterion.title => 'По алфавиту',
};

String sortDirectionLabel(CatalogSort sort) => switch (sort.criterion) {
  CatalogSortCriterion.date => sort.ascending ? 'Сначала старые' : 'Сначала новые',
  CatalogSortCriterion.title => sort.ascending ? 'А → Я' : 'Я → А',
  _ => sort.ascending ? 'По возрастанию' : 'По убыванию',
};

String catalogSortLabel(CatalogSort sort) => '${sortCriterionLabel(sort.criterion)} · ${sortDirectionLabel(sort)}';

class CatalogSortSheet extends StatefulWidget {
  const CatalogSortSheet({required this.selected, super.key});

  final CatalogSort selected;

  @override
  State<CatalogSortSheet> createState() => _CatalogSortSheetState();
}

class _CatalogSortSheetState extends State<CatalogSortSheet> {
  late CatalogSort _draft = widget.selected;
  final _nodes = List.generate(9, (index) => FocusNode(debugLabel: 'sort-option-$index'));

  KeyEventResult _handleKey(FocusNode node, KeyEvent event) {
    final key = event.logicalKey;
    if (key == LogicalKeyboardKey.escape || key == LogicalKeyboardKey.goBack) {
      if (event is KeyDownEvent) {
        Navigator.of(context).pop();
      }

      return KeyEventResult.handled;
    }
    if (key == LogicalKeyboardKey.arrowRight || key == LogicalKeyboardKey.arrowLeft) return KeyEventResult.handled;
    if (key != LogicalKeyboardKey.arrowUp && key != LogicalKeyboardKey.arrowDown) {
      return KeyEventResult.ignored;
    }
    if (event is KeyDownEvent || event is KeyRepeatEvent) {
      final index = _nodes.indexWhere((item) => item.hasFocus);
      final delta = key == LogicalKeyboardKey.arrowDown ? 1 : -1;
      _nodes[(index + delta).clamp(0, _nodes.length - 1)].requestFocus();
    }

    return KeyEventResult.handled;
  }

  @override
  void dispose() {
    for (final node in _nodes) {
      node.dispose();
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => AppActionSheet(
    title: 'Сортировка',
    closeOnLeft: false,
    expandChild: true,
    child: Focus(
      canRequestFocus: false,
      onKeyEvent: _handleKey,
      child: LayoutBuilder(
        builder: (context, constraints) {
          final criteria = [
            for (final criterion in CatalogSortCriterion.values)
              CatalogSortRow(
                focusNode: _nodes[criterion.index],
                autofocus: criterion == widget.selected.criterion,
                label: sortCriterionLabel(criterion),
                selected: _draft.criterion == criterion,
                onPressed: () => setState(() => _draft = (criterion: criterion, ascending: _draft.ascending)),
              ),
          ];
          final directions = [
            const Padding(padding: EdgeInsets.only(top: 16, bottom: 8), child: Text('Порядок')),
            for (final ascending in [false, true])
              CatalogSortRow(
                focusNode: _nodes[ascending ? 6 : 5],
                label: sortDirectionLabel((criterion: _draft.criterion, ascending: ascending)),
                selected: _draft.ascending == ascending,
                onPressed: () => setState(() => _draft = (criterion: _draft.criterion, ascending: ascending)),
              ),
          ];
          final sideBySide =
              !AppLayoutScope.isTvOf(context) &&
              MediaQuery.orientationOf(context) == Orientation.landscape &&
              constraints.maxWidth >= 500;
          return SingleChildScrollView(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                if (sideBySide)
                  Row(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Expanded(
                        child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: criteria),
                      ),
                      const SizedBox(width: AppSpacing.lg),
                      Expanded(
                        child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: directions),
                      ),
                    ],
                  )
                else ...[
                  ...criteria,
                  ...directions,
                ],
                const SizedBox(height: 16),
                CatalogSortRow(
                  focusNode: _nodes[7],
                  label: 'Применить',
                  onPressed: () => Navigator.of(context).pop(_draft),
                ),
                CatalogSortRow(focusNode: _nodes[8], label: 'Отмена', onPressed: () => Navigator.of(context).pop()),
              ],
            ),
          );
        },
      ),
    ),
  );
}
