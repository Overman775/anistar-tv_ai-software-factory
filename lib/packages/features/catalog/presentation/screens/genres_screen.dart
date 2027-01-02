import 'dart:async';
import 'dart:math' as math;

import 'package:core/data.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';
import 'package:sizer/sizer.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../catalog_providers.dart';
import '../../domain/models/catalog_filter.dart';

class GenresScreen extends ConsumerStatefulWidget {
  const GenresScreen({required this.onSelected, this.autofocus = true, this.onOpenNavigation, super.key});

  final ValueChanged<CatalogFilter> onSelected;
  final bool autofocus;
  final VoidCallback? onOpenNavigation;

  @override
  ConsumerState<GenresScreen> createState() => GenresScreenState();
}

class GenresScreenState extends ConsumerState<GenresScreen> {
  final _retry = FocusNode(debugLabel: 'Повторить загрузку жанров');
  bool _stateActionFocused = false;
  final Map<String, FocusNode> _nodes = {};
  int _columns = 1;
  List<CatalogFilter> _items = [];
  bool _focusedInitial = false;
  String? _lastPath;

  void focusFirst() {
    final first = _items.where((item) => item.path == _lastPath).firstOrNull ?? _items.firstOrNull;
    if (first != null) {
      _nodes[first.path]?.requestFocus();
    } else if (_retry.context != null) {
      _retry.requestFocus();
    } else {
      setState(() {
        _focusedInitial = false;
        _stateActionFocused = false;
      });
    }
  }

  bool get _shouldFocusContent => widget.autofocus && FocusScope.of(context).hasFocus;

  void _focusReadyTarget(FocusNode? target) {
    if (mounted &&
        ModalRoute.of(context)?.isCurrent == true &&
        _shouldFocusContent &&
        target?.context != null &&
        target?.canRequestFocus == true) {
      target?.requestFocus();
    }
  }

  KeyEventResult _navigate(FocusNode node, KeyEvent event) {
    final current = FocusManager.instance.primaryFocus;
    final index = _items.indexWhere((item) => _nodes[item.path] == current);
    final key = event.logicalKey;
    FocusNode? target;
    if (index >= 0) {
      var next = index;
      if (key == LogicalKeyboardKey.arrowUp) {
        if (index < _columns) {
          target = current;
        } else {
          next -= _columns;
        }
      } else if (key == LogicalKeyboardKey.arrowDown) {
        next = (index + _columns).clamp(0, _items.length - 1);
      } else if (key == LogicalKeyboardKey.arrowLeft) {
        if (index % _columns == 0 && widget.onOpenNavigation != null) {
          if (event is KeyDownEvent || event is KeyRepeatEvent) {
            widget.onOpenNavigation?.call();
          }

          return KeyEventResult.handled;
        }
        next = index % _columns == 0 ? index : index - 1;
      } else if (key == LogicalKeyboardKey.arrowRight) {
        next = index % _columns == _columns - 1 ? index : (index + 1).clamp(0, _items.length - 1);
      } else {
        return KeyEventResult.ignored;
      }
      target ??= _nodes[_items[next].path];
    }
    if (target == null) {
      return KeyEventResult.ignored;
    }
    if (event is KeyDownEvent || event is KeyRepeatEvent) {
      target.requestFocus();
    }

    return KeyEventResult.handled;
  }

  Widget _stateView(String title, String message) {
    _items = [];
    _focusedInitial = false;
    if (_shouldFocusContent && AppLayoutScope.isTvOf(context) && !_stateActionFocused) {
      _stateActionFocused = true;
      WidgetsBinding.instance.addPostFrameCallback((_) => _focusReadyTarget(_retry));
    }

    return Padding(
      padding: EdgeInsets.only(bottom: !AppLayoutScope.isTvOf(context) ? MediaQuery.paddingOf(context).bottom : 0),
      child: TvStateView(
        icon: AppIconType.layoutGrid,
        title: title,
        message: message,
        actionLabel: 'Повторить',
        actionFocusNode: _retry,
        autofocusAction: _shouldFocusContent,
        onAction: _reload,
        adaptiveTv: true,
      ),
    );
  }

  void _reload() {
    _stateActionFocused = false;
    ref.invalidate(genresProvider);
  }

  Future<void> _refreshMobile() async {
    ref.invalidate(genresProvider);
    try {
      await ref.read(genresProvider.future);
    } on Object {
      // Provider's error state keeps the recovery action visible.
    }
  }

  void _onTileFocus(BuildContext context, String path, bool focused) {
    if (focused && _lastPath != path) {
      _lastPath = path;
      unawaited(
        Scrollable.ensureVisible(context, alignment: 0.5, duration: AppMotion.durationOf(context, AppMotion.fast)),
      );
    }
  }

  @override
  void dispose() {
    _retry.dispose();
    for (final node in _nodes.values) {
      node.dispose();
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => Focus(
    canRequestFocus: false,
    onKeyEvent: _navigate,
    child: TvBackdrop(
      child: Scaffold(
        backgroundColor: Colors.transparent,
        body: SafeArea(
          bottom: false,
          child: ref
              .watch(genresProvider)
              .when(
                skipLoadingOnRefresh: false,
                loading: () => const Center(child: CircularProgressIndicator()),
                error: (error, _) => _stateView(
                  'Жанры недоступны',
                  error is Failure ? error.message : 'Не удалось загрузить жанры. Повторите попытку.',
                ),
                data: (items) {
                  _items = items;
                  if (_shouldFocusContent && AppLayoutScope.isTvOf(context) && !_focusedInitial && items.isNotEmpty) {
                    _focusedInitial = true;
                    WidgetsBinding.instance.addPostFrameCallback(
                      (_) => _focusReadyTarget(
                        _nodes[items.where((item) => item.path == _lastPath).firstOrNull?.path ?? items.first.path],
                      ),
                    );
                  }
                  if (items.isEmpty) {
                    return _stateView('Жанры не найдены', 'Обновите список жанров.');
                  }
                  _stateActionFocused = false;
                  // Keep every tile mounted so D-pad traversal also reaches offscreen rows.

                  return LayoutBuilder(
                    builder: (context, constraints) {
                      final tv = AppLayoutScope.isTvOf(context);
                      final textScale = MediaQuery.textScalerOf(context).scale(19) / 19;
                      _columns = switch (constraints.maxWidth / textScale) {
                        < 300 => 1,
                        < 600 => 2,
                        < 1100 => 3,
                        _ => 4,
                      };
                      if (tv) _columns = _columns.clamp(1, 3);
                      final horizontal = tv ? 3.34.h.clamp(18.0, 24.0) : 24.0;
                      final spacing = tv ? 2.23.h.clamp(12.0, 16.0) : 16.0;
                      final width = (constraints.maxWidth - horizontal * 2 - (_columns - 1) * spacing) / _columns;
                      final style = tv ? AppTypography.genreTitleOf(context) : Theme.of(context).textTheme.titleMedium;
                      final lineHeight =
                          MediaQuery.textScalerOf(context).scale(style?.fontSize ?? 19) * (style?.height ?? 1.5);

                      final content = SingleChildScrollView(
                        physics: const AlwaysScrollableScrollPhysics(),
                        padding: EdgeInsets.fromLTRB(
                          horizontal,
                          horizontal,
                          horizontal,
                          horizontal + (tv ? 0 : MediaQuery.paddingOf(context).bottom),
                        ),
                        child: Column(
                          crossAxisAlignment: CrossAxisAlignment.stretch,
                          children: [
                            if (!tv) ...[
                              Semantics(
                                header: true,
                                child: Text('Жанры', style: AppTypography.detailTitleOf(context)),
                              ),
                              const SizedBox(height: AppSpacing.lg),
                            ],
                            Wrap(
                              spacing: spacing,
                              runSpacing: spacing,
                              children: [
                                for (final item in items)
                                  SizedBox(
                                    width: width,
                                    height: math.max(width / AppSizes.landscapeRatio, lineHeight * 2 + 64),
                                    child: Builder(
                                      builder: (tileContext) => MediaCard(
                                        variant: MediaCardVariant.landscape,
                                        label: item.label,
                                        titleStyle: tv ? style : null,
                                        imageUrl: item.imageUri?.toString(),
                                        focusNode: _nodes.putIfAbsent(
                                          item.path,
                                          () => FocusNode(debugLabel: item.label),
                                        ),
                                        onPressed: () => widget.onSelected(item),
                                        onFocusChanged: (focused) => _onTileFocus(tileContext, item.path, focused),
                                      ),
                                    ),
                                  ),
                              ],
                            ),
                          ],
                        ),
                      );

                      return tv ? content : RefreshIndicator(onRefresh: _refreshMobile, child: content);
                    },
                  );
                },
              ),
        ),
      ),
    ),
  );
}
