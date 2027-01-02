import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

class PlayerChoicesDialog<T> extends StatefulWidget {
  const PlayerChoicesDialog({
    required this.title,
    required this.choices,
    required this.selected,
    required this.label,
    super.key,
  });

  final List<T> choices;
  final String Function(T) label;
  final T selected;
  final String title;

  @override
  State<PlayerChoicesDialog<T>> createState() => _PlayerChoicesDialogState<T>();
}

class _PlayerChoicesDialogState<T> extends State<PlayerChoicesDialog<T>> {
  Size? _lastViewport;
  ScrollController? _scrollController;

  bool get _adaptiveTv => AppLayoutScope.isTvOf(context);

  double _offsetFor(BuildContext context, BoxConstraints constraints) {
    final selectedIndex = widget.choices.indexOf(widget.selected);
    var before = 0.0;
    var total = 0.0;
    var selectedHeight = 0.0;
    for (var index = 0; index < widget.choices.length; index++) {
      final height = AppChoiceTile.rowExtentOf(
        context,
        label: widget.label(widget.choices[index]),
        width: constraints.maxWidth,
        adaptiveTv: _adaptiveTv,
      );
      if (index == selectedIndex) {
        before = total;
        selectedHeight = height;
      }
      total += height;
    }
    return (before - (constraints.maxHeight - selectedHeight) / 2).clamp(
      0.0,
      (total - constraints.maxHeight).clamp(0.0, double.infinity),
    );
  }

  void _revealAfterResize(BuildContext context, BoxConstraints constraints) {
    if (_lastViewport == constraints.biggest) return;
    _lastViewport = constraints.biggest;
    final controller = _scrollController;
    if (controller == null || !controller.hasClients) return;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted || controller != _scrollController || !controller.hasClients) return;
      final target = _offsetFor(context, constraints);
      controller.jumpTo(target.clamp(controller.position.minScrollExtent, controller.position.maxScrollExtent));
    });
  }

  @override
  void dispose() {
    _scrollController?.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => AppActionSheet(
    title: widget.title,
    expandChild: true,
    adaptiveTv: true,
    child: LayoutBuilder(
      builder: (context, constraints) {
        _scrollController ??= ScrollController(initialScrollOffset: _offsetFor(context, constraints));
        _revealAfterResize(context, constraints);

        return ListView(
          controller: _scrollController,
          padding: EdgeInsets.zero,
          children: widget.choices
              .map(
                (choice) => AppChoiceTile(
                  autofocus: choice == widget.selected,
                  selected: choice == widget.selected,
                  adaptiveTv: _adaptiveTv,
                  label: widget.label(choice),
                  onPressed: () => Navigator.of(context).pop(choice),
                ),
              )
              .toList(growable: false),
        );
      },
    ),
  );
}
