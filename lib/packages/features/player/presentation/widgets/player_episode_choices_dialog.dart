import 'dart:async';
import 'dart:math' as math;

import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../anime/domain/models/anime_episode.dart';
import '../../../anime/domain/models/episode_order.dart';
import '../../../anime/presentation/widgets/episode_card.dart';
import '../../../anime/presentation/widgets/episode_grid.dart';
import '../../domain/models/playback_episode.dart';

/// The route stays mounted when the device rotates; only its surface alignment changes.
Future<T?> showPlayerEpisodePanel<T>({required BuildContext context, required WidgetBuilder builder}) {
  if (AppLayoutScope.isTvOf(context)) {
    return showAppActionSheet<T>(context: context, builder: builder);
  }
  return Navigator.of(context, rootNavigator: true).push<T>(
    PageRouteBuilder<T>(
      opaque: false,
      barrierDismissible: true,
      barrierLabel: MaterialLocalizations.of(context).modalBarrierDismissLabel,
      barrierColor: Colors.black54,
      transitionDuration: AppMotion.durationOf(context, AppMotion.panelEnter),
      reverseTransitionDuration: AppMotion.durationOf(context, AppMotion.panelExit),
      pageBuilder: (context, animation, secondaryAnimation) => builder(context),
      transitionsBuilder: (context, animation, secondaryAnimation, child) {
        final size = MediaQuery.sizeOf(context);
        final curve = CurvedAnimation(
          parent: animation,
          curve: AppMotion.enterCurve,
          reverseCurve: AppMotion.exitCurve.flipped,
        );
        return SlideTransition(
          position: Tween<Offset>(
            begin: size.width > size.height ? const Offset(1, 0) : const Offset(0, 1),
            end: Offset.zero,
          ).animate(curve),
          child: child,
        );
      },
    ),
  );
}

class PlayerEpisodeChoicesDialog extends StatefulWidget {
  const PlayerEpisodeChoicesDialog({
    required this.episodes,
    required this.selectedKey,
    this.watchedKeys = const {},
    this.reversed = true,
    this.showWatched = true,
    super.key,
  });

  final List<PlaybackEpisode> episodes;
  final String? selectedKey;
  final Set<String> watchedKeys;
  final bool reversed;
  final bool showWatched;

  @override
  State<PlayerEpisodeChoicesDialog> createState() => _PlayerEpisodeChoicesDialogState();
}

class _PlayerEpisodeChoicesDialogState extends State<PlayerEpisodeChoicesDialog> {
  final _closeFocus = FocusNode(debugLabel: 'Закрыть выбор серии');
  final _nodes = <String, FocusNode>{};
  ScrollController? _scroll;
  String? _focusedKey;
  Size? _viewport;
  int _navigationGeneration = 0;
  EpisodeGrid? _geometry;
  double _inset = 0;

  late final List<AnimeEpisode> _episodes = (widget.reversed ? widget.episodes.reversed : widget.episodes)
      .map(
        (episode) => AnimeEpisode(
          number: episode.number,
          title: episode.title,
          key: episode.key,
          numberText: episode.numberText,
          sourceIndex: episode.sourceIndex,
          isAvailable: episode.isAvailable,
          previewUri: episode.previewUri,
        ),
      )
      .toList();
  late final Map<String, int> _variants = episodeVariants<AnimeEpisode>(
    _episodes,
    keyOf: (e) => e.key,
    labelOf: (e) => e.title,
    sourceIndexOf: (e) => e.sourceIndex,
  );
  late final String? _initialKey =
      _episodes.where((episode) => episode.canPlay && episode.key == widget.selectedKey).firstOrNull?.key ??
      _episodes.where((episode) => episode.canPlay).firstOrNull?.key;

  String _tileKey(AnimeEpisode episode) => episode.key ?? 'unavailable:${episode.sourceIndex}';

  double _focusInset(BuildContext context, double width) {
    if (!AppLayoutScope.isTvOf(context)) return 0;
    final size = MediaQuery.sizeOf(context);
    final scale = math.min(size.width / 1280, size.height / 720).clamp(0.91, 2.0);
    return width * 0.014 + (4 * scale).clamp(3.0, 6.0) + (3 * scale).clamp(3.0, 6.0);
  }

  int? _nearest(int index, LogicalKeyboardKey direction, int columns) {
    final row = index ~/ columns;
    final column = index % columns;
    if (direction == LogicalKeyboardKey.arrowLeft || direction == LogicalKeyboardKey.arrowRight) {
      final step = direction == LogicalKeyboardKey.arrowRight ? 1 : -1;
      for (var i = index + step; i >= 0 && i < _episodes.length && i ~/ columns == row; i += step) {
        if (_episodes[i].canPlay) return i;
      }
      return null;
    }
    final step = direction == LogicalKeyboardKey.arrowDown ? 1 : -1;
    for (var targetRow = row + step; targetRow >= 0 && targetRow * columns < _episodes.length; targetRow += step) {
      final start = targetRow * columns;
      final end = math.min(start + columns, _episodes.length);
      final choices = [
        for (var i = start; i < end; i++)
          if (_episodes[i].canPlay) i,
      ];
      if (choices.isNotEmpty) {
        choices.sort((a, b) => ((a - start) - column).abs().compareTo(((b - start) - column).abs()));
        return choices.first;
      }
    }
    return null;
  }

  void _focusIndex(int index) {
    if (index < 0 || index >= _episodes.length || !_episodes[index].canPlay) return;
    final key = _tileKey(_episodes[index]);
    final generation = ++_navigationGeneration;
    final controller = _scroll;
    final geometry = _geometry;
    if (controller == null || !controller.hasClients || geometry == null) return;
    void center() {
      if (!mounted || generation != _navigationGeneration || !controller.hasClients) return;
      final offset =
          (_inset + geometry.rowOffset(index) - (controller.position.viewportDimension - geometry.tileHeight) / 2)
              .clamp(controller.position.minScrollExtent, controller.position.maxScrollExtent);
      controller.jumpTo(offset);
    }

    final existing = _nodes[key];
    if (existing != null && existing.context != null) {
      existing.requestFocus();
      WidgetsBinding.instance.addPostFrameCallback((_) => center());
    } else {
      center();
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted || generation != _navigationGeneration) return;
        _nodes[key]?.requestFocus();
        WidgetsBinding.instance.addPostFrameCallback((_) => center());
      });
    }
  }

  KeyEventResult _handleKey(FocusNode node, KeyEvent event) {
    final key = event.logicalKey;
    if (key != LogicalKeyboardKey.arrowLeft &&
        key != LogicalKeyboardKey.arrowRight &&
        key != LogicalKeyboardKey.arrowUp &&
        key != LogicalKeyboardKey.arrowDown)
      return KeyEventResult.ignored;
    final move = event is KeyDownEvent || event is KeyRepeatEvent;
    if (_closeFocus.hasFocus) {
      if (move && key == LogicalKeyboardKey.arrowLeft) Navigator.of(context).pop();
      if (move && key == LogicalKeyboardKey.arrowDown) {
        final index = _episodes.lastIndexWhere((episode) => episode.canPlay);
        if (index >= 0) _focusIndex(index);
      }
      return KeyEventResult.handled;
    }
    final current = FocusManager.instance.primaryFocus;
    final index = _episodes.indexWhere((episode) => identical(_nodes[_tileKey(episode)], current));
    final columns = _geometry?.columns;
    if (index < 0 || columns == null) return KeyEventResult.ignored;
    if (key == LogicalKeyboardKey.arrowLeft && index % columns == 0) {
      if (move) Navigator.of(context).pop();
      return KeyEventResult.handled;
    }
    final next = _nearest(index, key, columns);
    if (move && next != null) _focusIndex(next);
    if (move && next == null && key == LogicalKeyboardKey.arrowUp) {
      ++_navigationGeneration;
      _closeFocus.requestFocus();
    }
    return KeyEventResult.handled;
  }

  void _restoreAfterResize(Size viewport) {
    final previous = _viewport;
    _viewport = viewport;
    if (previous == null || previous == viewport || _closeFocus.hasFocus) return;
    final key = _focusedKey ?? widget.selectedKey;
    final generation = _navigationGeneration;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted || generation != _navigationGeneration || _closeFocus.hasFocus) return;
      final index = _episodes.indexWhere((episode) => episode.key == key && episode.canPlay);
      if (index >= 0) _focusIndex(index);
    });
  }

  @override
  void dispose() {
    _scroll?.dispose();
    _closeFocus.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final tv = AppLayoutScope.isTvOf(context);
    final sessionMarks = <String>{
      for (final episode in widget.episodes)
        if (episode.isWatched) ?episode.key,
    };
    final window = MediaQuery.sizeOf(context);
    final width = (window.width * 0.46).clamp(448.0, 1100.0);
    final content = Focus(
      canRequestFocus: false,
      onKeyEvent: tv ? _handleKey : null,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          if (tv)
            Align(
              alignment: Alignment.centerRight,
              child: AppButton(
                label: 'Закрыть',
                focusNode: _closeFocus,
                adaptiveTv: true,
                onPressed: () => Navigator.of(context).pop(),
              ),
            ),
          if (tv) const SizedBox(height: 8),
          Expanded(
            child: LayoutBuilder(
              builder: (context, constraints) {
                _inset = _focusInset(context, constraints.maxWidth);
                final geometry = EpisodeGrid.measure(
                  context,
                  math.max(1, constraints.maxWidth - _inset * 2),
                  _episodes,
                  tv: tv,
                  panel: true,
                  maxTileHeight: tv ? constraints.maxHeight - _inset * 2 : null,
                  variants: _variants,
                );
                _geometry = geometry;
                final index = _episodes.indexWhere((episode) => episode.key == _initialKey && episode.canPlay);
                final rows = (_episodes.length + geometry.columns - 1) ~/ geometry.columns;
                final contentHeight = _inset * 2 + rows * geometry.tileHeight + math.max(0, rows - 1) * geometry.rowGap;
                final maxOffset = math.max<double>(0, contentHeight - constraints.maxHeight);
                final controller = _scroll ??= ScrollController(
                  initialScrollOffset: index < 0
                      ? 0
                      : (_inset + geometry.rowOffset(index) - (constraints.maxHeight - geometry.tileHeight) / 2).clamp(
                          0.0,
                          maxOffset,
                        ),
                );
                _restoreAfterResize(constraints.biggest);
                return GridView.builder(
                  key: const PageStorageKey('player-episode-choices'),
                  controller: controller,
                  padding: EdgeInsets.all(_inset),
                  gridDelegate: SliverGridDelegateWithFixedCrossAxisCount(
                    crossAxisCount: geometry.columns,
                    mainAxisSpacing: geometry.rowGap,
                    crossAxisSpacing: geometry.columnGap,
                    mainAxisExtent: geometry.tileHeight,
                  ),
                  itemCount: _episodes.length,
                  findChildIndexCallback: (key) {
                    if (key is! ValueKey<String>) return null;
                    final index = _episodes.indexWhere((episode) => _tileKey(episode) == key.value);
                    return index < 0 ? null : index;
                  },
                  itemBuilder: (context, index) {
                    final episode = _episodes[index];
                    final key = _tileKey(episode);
                    return _PanelTile(
                      key: ValueKey(key),
                      label: episode.title,
                      onNode: (node, present) {
                        if (present) {
                          _nodes[key] = node;
                        } else if (identical(_nodes[key], node)) {
                          _nodes.remove(key);
                        }
                      },
                      builder: (node) => EpisodeCard(
                        episode: episode,
                        focusNode: node,
                        episodeHeight: geometry.tileHeight,
                        longNumbers: geometry.longNumbers,
                        panel: true,
                        variant: _variants[episode.key],
                        selected: episode.key != null && episode.key == widget.selectedKey,
                        isWatched:
                            widget.showWatched &&
                            (sessionMarks.contains(episode.key) || widget.watchedKeys.contains(episode.key)),
                        autofocus: episode.key != null && episode.key == _initialKey,
                        onFocusChanged: (focused) {
                          if (focused) _focusedKey = episode.key;
                        },
                        onTap: () => Navigator.of(context).pop(episode.key),
                      ),
                    );
                  },
                );
              },
            ),
          ),
        ],
      ),
    );
    final footer = Padding(padding: const EdgeInsets.only(top: 12), child: Text('Выпусков: ${_episodes.length}'));
    if (tv) {
      return AppActionSheet(
        title: 'Выбор серии',
        expandChild: true,
        adaptiveTv: true,
        closeOnLeft: false,
        width: width,
        footer: footer,
        child: content,
      );
    }
    final landscape = window.width > window.height;
    final media = MediaQuery.of(context);
    return Align(
      alignment: landscape ? Alignment.centerRight : Alignment.bottomCenter,
      child: Material(
        color: AppPalette.backgroundElevated,
        borderRadius: landscape
            ? const BorderRadius.horizontal(left: Radius.circular(12))
            : const BorderRadius.vertical(top: Radius.circular(12)),
        clipBehavior: Clip.antiAlias,
        child: SizedBox(
          width: landscape ? math.min(432, window.width) : window.width,
          height: landscape ? window.height : (window.height - media.padding.top) * 0.75,
          child: SafeArea(
            top: landscape,
            child: Padding(
              padding: const EdgeInsets.fromLTRB(24, 8, 24, 16),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Row(
                    children: [
                      Expanded(child: Text('Выбор серии', style: Theme.of(context).textTheme.titleLarge)),
                      IconButton(
                        tooltip: 'Закрыть',
                        onPressed: () => Navigator.of(context).pop(),
                        icon: const AppIcon(AppIconType.x),
                      ),
                    ],
                  ),
                  const SizedBox(height: 12),
                  Expanded(child: content),
                  footer,
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}

class _PanelTile extends StatefulWidget {
  const _PanelTile({required this.label, required this.onNode, required this.builder, super.key});
  final String label;
  final void Function(FocusNode, bool) onNode;
  final Widget Function(FocusNode) builder;
  @override
  State<_PanelTile> createState() => _PanelTileState();
}

class _PanelTileState extends State<_PanelTile> {
  late final _node = FocusNode(debugLabel: widget.label);
  @override
  void initState() {
    super.initState();
    widget.onNode(_node, true);
  }

  @override
  void dispose() {
    widget.onNode(_node, false);
    _node.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => widget.builder(_node);
}
