import 'dart:async';

import 'package:flutter/services.dart';
import 'package:flutter_bloc/flutter_bloc.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';
import 'package:sizer/sizer.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../auth/auth_providers.dart';
import '../../catalog/domain/models/anime_summary.dart';
import '../../catalog/domain/models/catalog_filter.dart';
import '../../catalog/presentation/poster_press_intent.dart';
import '../../catalog/presentation/widgets/anime_card.dart';
import '../../catalog/presentation/widgets/catalog_inspector.dart';
import '../../catalog/presentation/widgets/catalog_inspector_copy.dart';
import '../../catalog/presentation/widgets/catalog_layout.dart';
import '../../catalog/presentation/widgets/catalog_poster_rail.dart';
import '../../catalog/presentation/widgets/catalog_rail_motion.dart';
import '../../catalog/presentation/widgets/catalog_tail.dart';
import '../../favorites/favorites_providers.dart';
import '../../favorites/presentation/favorite_actions_sheet.dart';
import '../domain/search_repository.dart';
import '../domain/search_rules.dart';
import '../search_providers.dart';
import 'search_bloc.dart';
import 'search_feedback.dart';
import 'search_loading.dart';

class SearchScreen extends ConsumerStatefulWidget {
  const SearchScreen({
    required this.onAnimeTap,
    this.onOpenNavigation,
    this.onFilterSelected,
    this.active = true,
    super.key,
  });

  final ValueChanged<AnimeSummary> onAnimeTap;
  final VoidCallback? onOpenNavigation;
  final ValueChanged<CatalogFilter>? onFilterSelected;
  final bool active;

  @override
  ConsumerState<SearchScreen> createState() => SearchScreenState();
}

class SearchScreenState extends ConsumerState<SearchScreen> with SingleTickerProviderStateMixin {
  late SearchBloc _bloc;
  late (SearchRepository, SearchHistoryRepository) _source;
  final _query = TextEditingController();
  final _field = FocusNode(debugLabel: 'Поиск: название');
  final _clear = FocusNode(debugLabel: 'Очистить запрос');
  final _submit = FocusNode(debugLabel: 'Найти');
  final _retry = FocusNode(debugLabel: 'Повторить загрузку');
  final _clearHistory = FocusNode(debugLabel: 'Очистить всю историю');
  final _lastGenre = FocusNode();
  bool _inspectImmediately = false;
  bool _routeCurrent = true;
  bool _returnToPoster = false;
  int? _retryCardId;
  double? _retryScrollOffset;
  bool _restoringRetryCard = false;
  final _scroll = ScrollController();
  late final _railMotion = CatalogRailMotion(_scroll, this);
  final Map<int, FocusNode> _cards = {};
  final Map<String, FocusNode> _history = {};
  final Map<String, FocusNode> _historyRemove = {};
  bool _editing = false;
  PhysicalKeyboardKey? _editingBackKey;
  bool _keyboardRequestPending = false;
  bool _keyboardVisible = false;
  int? _selectedId;
  int? _pendingForward;
  Size? _lastViewport;
  bool _reanchorPending = false;
  bool _focusResultsOnCompletion = false;
  List<AnimeSummary> _suggestions = const [];

  bool get _resultsActive => mounted && widget.active && _routeCurrent;

  @override
  void initState() {
    super.initState();
    _source = _readSource();
    _bloc = SearchBloc(_source.$1, _source.$2);
    _query.addListener(_inputChanged);
    _field.addListener(_fieldChanged);
    _scroll.addListener(_loadMore);
    if (widget.active) {
      WidgetsBinding.instance.addPostFrameCallback((_) => _enterSearch());
    }
  }

  void _inputChanged() {
    setState(() {
      _retryCardId = null;
      _focusResultsOnCompletion = false;
    });
    if (_bloc.state.error == SearchError.validation) _bloc.add(SearchValidationEdited(_query.text));
  }

  void _fieldChanged() {
    if (!_field.hasFocus) {
      _editingBackKey = null;
      _focusResultsOnCompletion = false;
    }
    setState(() => _editing = _field.hasFocus && _editing);
  }

  (SearchRepository, SearchHistoryRepository) _readSource() =>
      (ref.read(searchRepositoryProvider), ref.read(searchHistoryRepositoryProvider));

  void _sourceChanged() {
    final source = _readSource();
    if (source == _source) return;
    unawaited(_bloc.close());
    setState(() {
      _source = source;
      _bloc = SearchBloc(source.$1, source.$2);
      _query.clear();
      _selectedId = null;
      _inspectImmediately = false;
      _returnToPoster = false;
      _focusResultsOnCompletion = false;
      _pendingForward = null;
      _retryScrollOffset = null;
      _suggestions = const [];
    });
  }

  void focusFirst() {
    final selected = _cards[_selectedId];
    if (!_editing && widget.active && ModalRoute.isCurrentOf(context) != false && selected?.context != null) {
      selected?.requestFocus();
    } else {
      _focusField();
    }
  }

  void _enterSearch() {
    if (!mounted || !widget.active || ModalRoute.of(context)?.isCurrent != true) return;
    _startEditing();
  }

  void _focusField() {
    if (mounted && widget.active && AppLayoutScope.isTvOf(context) && ModalRoute.of(context)?.isCurrent == true) {
      _field.requestFocus();
    }
  }

  /// The owning root shell calls this before handling Android system Back.
  bool finishEditing() {
    if (!_editing) {
      return false;
    }
    setState(() => _editing = false);
    unawaited(SystemChannels.textInput.invokeMethod<void>('TextInput.hide'));
    if (mounted && widget.active && ModalRoute.of(context)?.isCurrent == true) {
      if (_field.hasFocus) {
        _field.requestFocus();
      } else {
        final focusScope = FocusScope.of(context);
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (mounted &&
              !_editing &&
              widget.active &&
              ModalRoute.of(context)?.isCurrent == true &&
              identical(FocusManager.instance.primaryFocus, focusScope) &&
              !_field.hasFocus) {
            _field.requestFocus();
          }
        });
      }
    }

    return true;
  }

  void _startEditing() {
    if (_editing) return;
    setState(() => _editing = true);
    if (!_field.hasPrimaryFocus) {
      _field.requestFocus();

      return;
    }

    // Opening an already focused read-only field does not generate a focus
    // change. Request its keyboard once the editable field has rebuilt.
    _keyboardRequestPending = true;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _keyboardRequestPending = false;
      if (!mounted ||
          !_editing ||
          !widget.active ||
          !_field.hasPrimaryFocus ||
          ModalRoute.of(context)?.isCurrent != true) {
        return;
      }
      _field.context?.findAncestorStateOfType<EditableTextState>()?.requestKeyboard();
    });
  }

  void _search([String? query]) {
    if (!widget.active || ModalRoute.isCurrentOf(context) == false) return;
    if (query != null) {
      _query.text = query;
    }
    finishEditing();
    _field.requestFocus();
    final submitted = _query.text.trim();
    final current = _bloc.state;
    final samePage =
        submitted == current.query && (current.status == SearchStatus.ready || current.status == SearchStatus.loading);
    _focusResultsOnCompletion = SearchRules.hasValidQueryLength(submitted);
    if (!samePage) {
      _selectedId = null;
      _inspectImmediately = false;
    }
    _pendingForward = null;
    _railMotion
      ..stop()
      ..cancelFocus();
    if (!samePage && _scroll.hasClients) {
      _scroll.jumpTo(0);
    }
    _bloc.add(SearchSubmitted(submitted));
    if (samePage && current.status == SearchStatus.ready && current.items.isNotEmpty && _focusResultsOnCompletion) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (_focusResultsOnCompletion && _resultsActive && _field.hasPrimaryFocus && _bloc.state.query == submitted) {
          _focusBody();
        }
      });
    }
  }

  void _loadMore() {
    if (_resultsActive &&
        _scroll.hasClients &&
        _scroll.position.axis == Axis.vertical &&
        _scroll.position.extentAfter <= 400) {
      _bloc.add(const SearchMoreRequested());
    }
  }

  void _focusBody() {
    _focusResultsOnCompletion = false;
    final state = _bloc.state;
    final items = state.items;
    if (items.isNotEmpty) {
      if (AppLayoutScope.isTvOf(context)) {
        final index = items.indexWhere((item) => item.id == _selectedId);
        _focusRailCard(items, index < 0 ? 0 : index, CatalogPosterRail.stepOf(context));
      } else {
        _cards[items.first.id]?.requestFocus();
      }
    } else if (state.history.isNotEmpty && (state.status == SearchStatus.idle || _validationMessage(state) != null)) {
      _history[state.history.first]?.requestFocus();
    } else {
      _submit.requestFocus();
    }
  }

  KeyEventResult _formKey(FocusNode node, KeyEvent event) {
    if (!AppLayoutScope.isTvOf(context)) {
      return KeyEventResult.ignored;
    }
    final key = event.logicalKey;
    // Ending editing on key-down still owns this press through key-up.
    if (_editingBackKey == event.physicalKey) {
      if (event is! KeyRepeatEvent) _editingBackKey = null;
      if (event is! KeyDownEvent) return KeyEventResult.handled;
    }
    final isBack = key == LogicalKeyboardKey.escape || key == LogicalKeyboardKey.goBack;
    if (_editing && (!_keyboardRequestPending || isBack)) {
      if (key == LogicalKeyboardKey.arrowDown) {
        if (event is KeyDownEvent) {
          finishEditing();
          _focusBody();
        }

        return KeyEventResult.handled;
      }
      if (!isBack) {
        return KeyEventResult.ignored;
      }
      if (event is KeyDownEvent) {
        _editingBackKey = event.physicalKey;
        finishEditing();
      }

      return KeyEventResult.handled;
    }
    if (_field.hasFocus &&
        (key == LogicalKeyboardKey.enter ||
            key == LogicalKeyboardKey.select ||
            key == LogicalKeyboardKey.numpadEnter)) {
      if (event is KeyDownEvent) {
        _startEditing();
      }

      return KeyEventResult.handled;
    }
    if (![
      LogicalKeyboardKey.arrowUp,
      LogicalKeyboardKey.arrowDown,
      LogicalKeyboardKey.arrowLeft,
      LogicalKeyboardKey.arrowRight,
    ].contains(key)) {
      return KeyEventResult.ignored;
    }
    if (event is KeyDownEvent || event is KeyRepeatEvent) {
      final nodes = [_field, if (_query.text.isNotEmpty) _clear, _submit];
      final index = nodes.indexWhere((focus) => focus.hasFocus);
      if (key == LogicalKeyboardKey.arrowDown) {
        final state = _bloc.state;
        if (_submit.hasFocus &&
            state.history.isNotEmpty &&
            (state.status == SearchStatus.idle || _validationMessage(state) != null)) {
          _clearHistory.requestFocus();
        } else {
          _focusBody();
        }
      } else if (key == LogicalKeyboardKey.arrowUp) {
        _field.requestFocus();
      } else if (key == LogicalKeyboardKey.arrowLeft && index == 0) {
        widget.onOpenNavigation?.call();
      } else if (index >= 0) {
        nodes[(index + (key == LogicalKeyboardKey.arrowRight ? 1 : -1)).clamp(0, nodes.length - 1)].requestFocus();
      }
    }

    return KeyEventResult.handled;
  }

  FocusNode _cardFocus(AnimeSummary anime) =>
      _cards.putIfAbsent(anime.id, () => FocusNode(debugLabel: 'Поиск: ${anime.title}'));

  void _focusRailCard(List<AnimeSummary> items, int index, double step) {
    final anime = items[index];
    _selectRailCard(anime, index, step);
    _railMotion.focusPoster(_cardFocus(anime));
  }

  void _selectRailCard(AnimeSummary anime, int index, double step) {
    if (_selectedId == anime.id) return;
    setState(() {
      _selectedId = anime.id;
      _inspectImmediately = false;
    });
    _scrollRailTo(index, step);
  }

  void _scrollRailTo(int index, double step) {
    _railMotion.retarget(
      index,
      step,
      animate: AppMotion.durationOf(context, CatalogLayout.railMotion) != Duration.zero,
    );
  }

  KeyEventResult _railKey(KeyEvent event, double step) {
    final key = event.logicalKey;
    final state = _bloc.state;
    final items = state.items;
    final focused = FocusManager.instance.primaryFocus;
    if (focused == _retry) return _retryKey(event);
    final focusedIndex = items.indexWhere((item) => _cards[item.id] == focused);
    final selectedIndex = items.indexWhere((item) => item.id == _selectedId);
    final index = focusedIndex < 0 || selectedIndex < 0 ? focusedIndex : selectedIndex;
    if (index < 0 ||
        (key != LogicalKeyboardKey.arrowUp &&
            key != LogicalKeyboardKey.arrowDown &&
            key != LogicalKeyboardKey.arrowLeft &&
            key != LogicalKeyboardKey.arrowRight)) {
      return KeyEventResult.ignored;
    }
    if (event is KeyDownEvent || event is KeyRepeatEvent) {
      if (key == LogicalKeyboardKey.arrowUp) {
        _railMotion.cancelFocus();
        _pendingForward = null;
        _focusUpper();
      } else if (key == LogicalKeyboardKey.arrowLeft) {
        if (index == 0) {
          _railMotion.cancelFocus();
          widget.onOpenNavigation?.call();
        } else {
          _focusRailCard(items, index - 1, step);
        }
      } else if (key == LogicalKeyboardKey.arrowRight) {
        if (index + 1 < items.length) {
          _focusRailCard(items, index + 1, step);
        } else if (state.message != null) {
          _retryCardId = items[index].id;
          _retryScrollOffset = _scroll.hasClients ? _scroll.offset : null;
          _retry.requestFocus();
          _scrollRailTo(items.length, step);
        } else if (state.hasMore) {
          _pendingForward = items[index].id;
        }
      }
    }

    return KeyEventResult.handled;
  }

  void _focusUpper() {
    final selected = _selectedId;
    final source = FocusManager.instance.primaryFocus;
    setState(() => _inspectImmediately = true);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!_resultsActive ||
          !_inspectImmediately ||
          _selectedId != selected ||
          FocusManager.instance.primaryFocus != source)
        return;
      final origin = source?.rect.center;
      final genres = FocusScope.of(context).traversalDescendants.where((node) {
        final target = node.context;
        return node.canRequestFocus &&
            target != null &&
            target.findAncestorWidgetOfExactType<CatalogInspectorCopy>() != null &&
            target.findAncestorWidgetOfExactType<AppButton>() != null;
      }).toList();
      if (genres.isEmpty || origin == null) {
        _field.requestFocus();
        return;
      }
      genres.sort((a, b) {
        final vertical = b.rect.center.dy.compareTo(a.rect.center.dy);
        return vertical != 0
            ? vertical
            : (a.rect.center.dx - origin.dx).abs().compareTo((b.rect.center.dx - origin.dx).abs());
      });
      genres.first.requestFocus();
    });
  }

  KeyEventResult _retryKey(KeyEvent event) {
    final key = event.logicalKey;
    if (key == LogicalKeyboardKey.arrowUp || key == LogicalKeyboardKey.arrowLeft) {
      if (event is KeyDownEvent || event is KeyRepeatEvent) {
        if (key == LogicalKeyboardKey.arrowUp) {
          _restoreRetryCard();
        } else {
          widget.onOpenNavigation?.call();
        }
      }

      return KeyEventResult.handled;
    }

    return key == LogicalKeyboardKey.arrowDown || key == LogicalKeyboardKey.arrowRight
        ? KeyEventResult.handled
        : KeyEventResult.ignored;
  }

  void _restoreRetryCard() {
    final node = _cards[_retryCardId ?? _bloc.state.items.lastOrNull?.id];
    if (node == null) {
      return;
    }
    _restoringRetryCard = true;
    node.requestFocus();
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _restoringRetryCard = false;
      final offset = _retryScrollOffset;
      if (mounted && node.hasFocus && offset != null && _scroll.hasClients) {
        _railMotion.stop();
        _scroll.jumpTo(offset.clamp(_scroll.position.minScrollExtent, _scroll.position.maxScrollExtent));
      }
    });
  }

  void _searchStateChanged(BuildContext context, SearchState state) {
    if (state.status == SearchStatus.ready && state.items.isNotEmpty) {
      _suggestions = List.unmodifiable(state.items);
    }
    if (!_resultsActive) return;
    if (_focusResultsOnCompletion && state.status == SearchStatus.ready && state.items.isNotEmpty) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (_focusResultsOnCompletion &&
            _resultsActive &&
            _field.hasPrimaryFocus &&
            _bloc.state.query == state.query &&
            _bloc.state.status == SearchStatus.ready) {
          _focusBody();
        }
      });
    } else if (state.status == SearchStatus.error || state.status == SearchStatus.ready && state.items.isEmpty) {
      _focusResultsOnCompletion = false;
    }
    if (_retry.hasFocus && state.status == SearchStatus.ready && !state.loadingMore && state.message == null) {
      _restoreRetryCard();
    }
    final pending = _pendingForward;
    if (pending == null) return;
    final index = state.items.indexWhere((item) => item.id == pending);
    if (index < 0 || state.message != null || index == state.items.length - 1 && !state.hasMore) {
      _pendingForward = null;

      return;
    }
    final next = state.items.elementAtOrNull(index + 1);
    if (next == null) return;
    final bloc = _bloc;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!_resultsActive || bloc != _bloc || _pendingForward != pending || _cards[pending]?.hasPrimaryFocus != true) {
        return;
      }
      _pendingForward = null;
      final items = bloc.state.items;
      if (items.elementAtOrNull(index + 1)?.id != next.id) return;
      _focusRailCard(items, index + 1, CatalogPosterRail.stepOf(context));
    });
  }

  void _openAnime(AnimeSummary anime) {
    _pendingForward = null;
    _selectedId = anime.id;
    _returnToPoster = true;
    widget.onAnimeTap(anime);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (_resultsActive) _returnToPoster = false;
    });
  }

  KeyEventResult _historyKey(KeyEvent event, int index, {bool remove = false}) {
    if (event.logicalKey == LogicalKeyboardKey.arrowUp) {
      if (event is KeyDownEvent || event is KeyRepeatEvent) {
        _clearHistory.requestFocus();
      }

      return KeyEventResult.handled;
    }
    if (event.logicalKey == LogicalKeyboardKey.arrowLeft && index == 0 && !remove) {
      if (event is KeyDownEvent || event is KeyRepeatEvent) {
        widget.onOpenNavigation?.call();
      }

      return KeyEventResult.handled;
    }
    if (event.logicalKey == LogicalKeyboardKey.arrowLeft || event.logicalKey == LogicalKeyboardKey.arrowRight) {
      if (event is KeyDownEvent || event is KeyRepeatEvent) {
        final items = _bloc.state.history;
        if (event.logicalKey == LogicalKeyboardKey.arrowLeft) {
          final target = remove ? _history[items[index]] : _historyRemove[items[index - 1]];
          target?.requestFocus();
        } else if (!remove) {
          _historyRemove[items[index]]?.requestFocus();
        } else if (index + 1 < items.length) {
          _history[items[index + 1]]?.requestFocus();
        }
      }
      return KeyEventResult.handled;
    }
    if (event.logicalKey == LogicalKeyboardKey.arrowDown && _suggestions.isNotEmpty) {
      if (event is KeyDownEvent || event is KeyRepeatEvent) _cards[_suggestions.first.id]?.requestFocus();
      return KeyEventResult.handled;
    }

    return KeyEventResult.ignored;
  }

  void _removeHistory(SearchState state, int index) {
    final removed = state.history[index];
    final remaining = [...state.history]..removeAt(index);
    _bloc.add(SearchHistoryChanged(remove: removed));
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!_resultsActive) return;
      if (remaining.isEmpty) {
        _field.requestFocus();
      } else {
        _history[remaining[index.clamp(0, remaining.length - 1)]]?.requestFocus();
      }
    });
  }

  Future<void> _confirmClearHistory() async {
    final confirmed = await showAppActionSheet<bool>(
      context: context,
      builder: (sheetContext) => AppActionSheet(
        title: 'Очистить историю поиска?',
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            AppButton(
              autofocus: true,
              variant: AppButtonVariant.neutral,
              label: 'Отмена',
              onPressed: () => Navigator.of(sheetContext).pop(false),
            ),
            const SizedBox(height: AppSpacing.sm),
            AppButton(
              variant: AppButtonVariant.danger,
              label: 'Очистить всё',
              onPressed: () => Navigator.of(sheetContext).pop(true),
            ),
          ],
        ),
      ),
    );
    if (!mounted || confirmed != true) return;
    _bloc.add(const SearchHistoryChanged());
    if (AppLayoutScope.isTvOf(context)) {
      _field.requestFocus();
    } else {
      FocusScope.of(context).unfocus();
      unawaited(SystemChannels.textInput.invokeMethod<void>('TextInput.hide'));
    }
  }

  String? _validationMessage(SearchState state) => state.error == SearchError.validation ? state.message : null;

  Widget _feedback(SearchState state) => SearchFeedback(
    icon: state.status == SearchStatus.error ? AppIconType.circleAlert : AppIconType.search,
    title: switch (state.status) {
      SearchStatus.error => 'Поиск недоступен',
      SearchStatus.idle => 'Что будем смотреть?',
      _ => 'Ничего не найдено',
    },
    message: switch (state.status) {
      SearchStatus.error => state.message ?? 'Не удалось загрузить результаты. Попробуйте ещё раз.',
      SearchStatus.idle => null,
      _ => 'Попробуйте другое название или проверьте написание.',
    },
  );

  Widget _resultCount(BuildContext context, SearchState state) => Semantics(
    liveRegion: true,
    child: Text(
      'Результаты для «${state.query}» · Найдено: ${state.items.length}',
      maxLines: AppLayoutScope.isTvOf(context) ? 1 : null,
      overflow: AppLayoutScope.isTvOf(context) ? TextOverflow.ellipsis : null,
      style: AppLayoutScope.isTvOf(context)
          ? AppTypography.railHeadingOf(context)
          : Theme.of(context).textTheme.bodyMedium?.copyWith(color: AppPalette.textSecondary),
    ),
  );

  Widget _tvResults(SearchState state) {
    final selected = state.items.where((item) => item.id == _selectedId).firstOrNull ?? state.items.first;
    final canUseAccount = ref.watch(authAccessProvider).canUseAccount;
    final favorites = ref.watch(favoritesControllerProvider);
    final failure = state.message;
    final bloc = _bloc;
    final retryVisible = failure != null || state.loadingMore && _retry.hasFocus;
    final hasSlots = state.hasMore && !retryVisible;

    return CatalogInspector(
      anime: selected,
      immediate: _inspectImmediately,
      lastGenreFocus: _lastGenre,
      onGenreTap: widget.onFilterSelected == null
          ? null
          : (anime, filter) {
              if (_resultsActive &&
                  (state.items.where((item) => item.id == _selectedId).firstOrNull ?? state.items.first).id ==
                      anime.id) {
                widget.onFilterSelected?.call(filter);
              }
            },
      onGenreTop: (_) => _field.requestFocus(),
      onGenreBottom: _focusBody,
      rail: CatalogPosterRail(
        controller: _scroll,
        heading: _resultCount(context, state),
        items: state.items,
        selectedId: selected.id,
        active: _resultsActive,
        loadingMore: state.loadingMore,
        unloadedCount: hasSlots ? CatalogLayout.defaultPageSize : 0,
        continuationIdentity: hasSlots ? state : null,
        onVisibleContinuation: () {
          if (_resultsActive && bloc == _bloc && identical(state, bloc.state)) {
            bloc.add(const SearchMoreRequested());
          }
        },
        tail: retryVisible
            ? CatalogTail(
                key: const ValueKey('search-pagination-retry'),
                error: state.loadingMore ? 'Загружаем…' : failure,
                retrying: state.loadingMore,
                onRetry: () => bloc.add(const SearchMoreRequested(retry: true)),
                focusNode: _retry,
              )
            : null,
        onKeyEvent: _railKey,
        itemBuilder: (context, anime, index, step) {
          final focus = _cardFocus(anime);
          _railMotion.onPosterBuilt(focus, canFocus: () => _resultsActive && _selectedId == anime.id);

          return AnimeCard(
            key: ValueKey('search-card-${anime.id}'),
            anime: anime,
            rail: true,
            selected: anime.id == selected.id,
            isFavorite: favorites.confirmedStatus(anime.id, reported: anime.isFavorite),
            showFavorite: canUseAccount,
            focusNode: focus,
            onFocusChanged: (focused) {
              if (!focused) {
                if (_pendingForward == anime.id) _pendingForward = null;
              } else if (_resultsActive && !_restoringRetryCard) {
                _selectRailCard(anime, index, step);
              }
            },
            onTap: () {
              _selectRailCard(anime, index, step);
              _openAnime(anime);
            },
            onLongPressed: () =>
                unawaited(showFavoriteActions(context, animeId: anime.id, slug: anime.slug, title: anime.title)),
          );
        },
      ),
    );
  }

  Widget _mobileResults(SearchState state) => LayoutBuilder(
    builder: (context, constraints) {
      final inset = AppLayoutScope.horizontalPaddingOf(context);
      final available = constraints.maxWidth - inset * 2;
      final scale = MediaQuery.textScalerOf(context).scale(14) / 14;
      final columns = CatalogLayout.mobileColumnCount(
        available,
        scale,
        landscape: MediaQuery.orientationOf(context) == Orientation.landscape,
        expandedCatalog: true,
      );
      const gap = CatalogLayout.mobilePosterGap;
      final width = (available - (columns - 1) * gap) / columns;
      final account = ref.watch(authAccessProvider).canUseAccount;
      final favorites = ref.watch(favoritesControllerProvider);

      return Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Padding(
            padding: EdgeInsets.fromLTRB(inset, AppSpacing.sm, inset, AppSpacing.md),
            child: _resultCount(context, state),
          ),
          Expanded(
            child: SingleChildScrollView(
              key: const PageStorageKey('search-results'),
              controller: _scroll,
              padding: EdgeInsets.fromLTRB(inset, 0, inset, MediaQuery.paddingOf(context).bottom + 24),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Wrap(
                    spacing: gap,
                    runSpacing: AppSpacing.lg,
                    children: [
                      for (final anime in state.items)
                        SizedBox(
                          width: width,
                          height: width / AppSizes.posterRatio,
                          child: Focus(
                            focusNode: _cardFocus(anime),
                            onKeyEvent: (_, event) {
                              if (event.logicalKey != LogicalKeyboardKey.enter &&
                                  event.logicalKey != LogicalKeyboardKey.select &&
                                  event.logicalKey != LogicalKeyboardKey.numpadEnter)
                                return KeyEventResult.ignored;
                              if (event is KeyDownEvent) _openAnime(anime);
                              return KeyEventResult.handled;
                            },
                            child: Builder(
                              builder: (cardContext) => PosterPressIntent(
                                onLongPressed: () => unawaited(
                                  showFavoriteActions(
                                    cardContext,
                                    animeId: anime.id,
                                    slug: anime.slug,
                                    title: anime.title,
                                  ),
                                ),
                                builder: (context, guardedLongPress) => MediaCard(
                                  key: ValueKey('search-card-${anime.id}'),
                                  label: anime.title,
                                  showCaption: false,
                                  showBookmark:
                                      account &&
                                      favorites.confirmedStatus(anime.id, reported: anime.isFavorite) == true,
                                  imageUrl: anime.posterUri?.toString(),
                                  heroTag: 'anime-poster-${anime.id}',
                                  onPressed: () => _openAnime(anime),
                                  onLongPressed: guardedLongPress,
                                ),
                              ),
                            ),
                          ),
                        ),
                    ],
                  ),
                  if (state.loadingMore)
                    const Padding(
                      padding: EdgeInsets.all(AppSpacing.lg),
                      child: Center(child: CircularProgressIndicator()),
                    ),
                  if (state.message case final message?) ...[
                    const SizedBox(height: AppSpacing.md),
                    Text(message, textAlign: TextAlign.center),
                    TextButton(
                      key: const ValueKey('search-pagination-retry'),
                      onPressed: () => _bloc.add(const SearchMoreRequested(retry: true)),
                      child: const Text('Повторить загрузку'),
                    ),
                  ],
                ],
              ),
            ),
          ),
        ],
      );
    },
  );

  Widget _recentHeader(BuildContext context) {
    final tv = AppLayoutScope.isTvOf(context);
    final control = tv ? AppSizes.adaptiveTvControl : AppSizes.touchControl;
    final title = Text('Последние запросы', style: Theme.of(context).textTheme.titleLarge);
    final clear = TextButton(
      style: TextButton.styleFrom(minimumSize: Size(0, control)),
      focusNode: _clearHistory,
      onPressed: () => unawaited(_confirmClearHistory()),
      child: const Text('Очистить всё'),
    );
    if (!tv && MediaQuery.textScalerOf(context).scale(16) > 16) {
      return OverflowBar(
        alignment: MainAxisAlignment.spaceBetween,
        overflowSpacing: AppSpacing.xs,
        children: [title, clear],
      );
    }

    return Row(
      children: [
        Expanded(child: title),
        clear,
      ],
    );
  }

  Widget _recent(SearchState state) {
    final tv = AppLayoutScope.isTvOf(context);
    final account = ref.watch(authAccessProvider).canUseAccount;
    final favorites = ref.watch(favoritesControllerProvider);
    final control = tv ? AppSizes.adaptiveTvControl : AppSizes.touchControl;
    final glyph = tv ? 2.78.vmin.clamp(18.0, 20.0) : 24.0;
    final mobileItemWidth = (MediaQuery.sizeOf(context).width - AppSpacing.lg * 2).clamp(0.0, 260.0);
    final labelStyle = AppTypography.actionTextOf(context)?.copyWith(fontWeight: FontWeight.w700);
    Size labelSize(String label) {
      final painter = TextPainter(
        text: TextSpan(text: label, style: labelStyle),
        textDirection: Directionality.of(context),
        textScaler: MediaQuery.textScalerOf(context),
        locale: Localizations.maybeLocaleOf(context),
        maxLines: 1,
      )..layout();
      final size = painter.size;
      painter.dispose();
      return size;
    }

    final rowHeight = state.history.fold<double>(control, (height, query) {
      final measured = labelSize(query).height + 2 * AppSpacing.md;
      return measured > height ? measured : height;
    });
    Widget historyItem(int index) {
      final query = state.history[index];
      return SizedBox(
        width: tv ? labelSize(query).width + control + AppSpacing.xs + 2 * AppSpacing.lg : mobileItemWidth,
        child: Row(
          children: [
            Expanded(
              child: Focus(
                canRequestFocus: false,
                onKeyEvent: (_, event) => _historyKey(event, index),
                child: AppButton(
                  key: ValueKey('search-recent-$index'),
                  focusNode: _history.putIfAbsent(query, FocusNode.new),
                  variant: AppButtonVariant.neutral,
                  adaptiveTv: tv,
                  label: query,
                  onPressed: () => _search(query),
                ),
              ),
            ),
            const SizedBox(width: AppSpacing.xs),
            Focus(
              canRequestFocus: false,
              onKeyEvent: (_, event) => _historyKey(event, index, remove: true),
              child: IconButton(
                key: ValueKey('search-remove-$index'),
                focusNode: _historyRemove.putIfAbsent(query, FocusNode.new),
                tooltip: 'Удалить запрос $query',
                constraints: BoxConstraints.tightFor(width: control, height: control),
                onPressed: () => _removeHistory(state, index),
                icon: AppIcon(AppIconType.x, size: glyph),
              ),
            ),
          ],
        ),
      );
    }

    final items = [for (var index = 0; index < state.history.length; index++) historyItem(index)];
    return SingleChildScrollView(
      controller: _scroll,
      padding: const EdgeInsets.all(AppSpacing.lg),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Focus(
            canRequestFocus: false,
            onKeyEvent: (_, event) {
              if (event is KeyDownEvent || event is KeyRepeatEvent) {
                if (event.logicalKey == LogicalKeyboardKey.arrowUp) {
                  _submit.requestFocus();
                  return KeyEventResult.handled;
                }
                if (event.logicalKey == LogicalKeyboardKey.arrowDown && state.history.isNotEmpty) {
                  _history[state.history.first]?.requestFocus();
                  return KeyEventResult.handled;
                }
              }
              return KeyEventResult.ignored;
            },
            child: _recentHeader(context),
          ),
          const SizedBox(height: AppSpacing.sm),
          if (tv)
            SizedBox(
              height: rowHeight + AppSpacing.sm,
              child: ListView.separated(
                scrollDirection: Axis.horizontal,
                itemCount: items.length,
                itemBuilder: (_, index) => items[index],
                separatorBuilder: (_, _) => const SizedBox(width: AppSpacing.sm),
              ),
            )
          else
            Wrap(spacing: AppSpacing.sm, runSpacing: AppSpacing.sm, children: items),
          if (_suggestions.isNotEmpty) ...[
            const SizedBox(height: AppSpacing.lg),
            Text('Можно посмотреть', style: Theme.of(context).textTheme.titleLarge),
            const SizedBox(height: AppSpacing.sm),
            SizedBox(
              height: 180,
              child: ListView.separated(
                scrollDirection: Axis.horizontal,
                itemCount: _suggestions.length,
                separatorBuilder: (_, _) => const SizedBox(width: AppSpacing.sm),
                itemBuilder: (context, index) {
                  final anime = _suggestions[index];
                  return SizedBox(
                    width: 120,
                    child: PosterPressIntent(
                      onLongPressed: () => unawaited(
                        showFavoriteActions(context, animeId: anime.id, slug: anime.slug, title: anime.title),
                      ),
                      builder: (context, guardedLongPress) => MediaCard(
                        focusNode: _cardFocus(anime),
                        label: anime.title,
                        imageUrl: anime.posterUri?.toString(),
                        showBookmark:
                            account && favorites.confirmedStatus(anime.id, reported: anime.isFavorite) == true,
                        onPressed: () => _openAnime(anime),
                        onLongPressed: guardedLongPress,
                      ),
                    ),
                  );
                },
              ),
            ),
          ],
        ],
      ),
    );
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final wasCurrent = _routeCurrent;
    _routeCurrent = (ModalRoute.isCurrentOf(context) ?? true) && TickerMode.valuesOf(context).enabled;
    if (!_routeCurrent) {
      _pendingForward = null;
      _focusResultsOnCompletion = false;
      _railMotion
        ..stop()
        ..cancelFocus();
    }
    if (_routeCurrent && !wasCurrent && _returnToPoster) {
      _returnToPoster = false;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (_resultsActive) focusFirst();
      });
    }
    final visible = MediaQuery.viewInsetsOf(context).bottom > 0;
    if (_keyboardVisible && !visible) {
      _editing = false;
    }
    _keyboardVisible = visible;
    final viewport = MediaQuery.sizeOf(context);
    final resized = _lastViewport != null && _lastViewport != viewport;
    _lastViewport = viewport;
    if (resized && AppLayoutScope.isTvOf(context)) _reanchorPending = true;
    if (_resultsActive && _reanchorPending) _reanchorSelected();
  }

  void _reanchorSelected() {
    final state = _bloc.state;
    if (state.items.isEmpty) {
      _reanchorPending = false;
      return;
    }
    final selected = state.items.where((item) => item.id == _selectedId).firstOrNull ?? state.items.first;
    final index = state.items.indexOf(selected);
    if (index < 0) return;
    final bloc = _bloc;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!_resultsActive || bloc != _bloc || _selectedId != selected.id || !_scroll.hasClients) return;
      if (_scroll.position.axis != Axis.horizontal || !_scroll.position.hasContentDimensions) return;
      _railMotion.reanchor(index, CatalogPosterRail.stepOf(context));
      _reanchorPending = false;
    });
  }

  @override
  void didUpdateWidget(covariant SearchScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.active && !oldWidget.active) {
      if (_reanchorPending && _resultsActive) _reanchorSelected();
      WidgetsBinding.instance.addPostFrameCallback((_) => _enterSearch());
    } else if (!widget.active && oldWidget.active) {
      _pendingForward = null;
      _focusResultsOnCompletion = false;
      _railMotion
        ..stop()
        ..cancelFocus();
      if (_editing) {
        _editing = false;
        unawaited(SystemChannels.textInput.invokeMethod<void>('TextInput.hide'));
      }
    }
  }

  @override
  void dispose() {
    unawaited(_bloc.close());
    _query.removeListener(_inputChanged);
    _field.removeListener(_fieldChanged);
    _query.dispose();
    _field.dispose();
    _clear.dispose();
    _submit.dispose();
    _retry.dispose();
    _clearHistory.dispose();
    _lastGenre.dispose();
    _railMotion
      ..cancelFocus()
      ..dispose();
    _scroll.dispose();
    for (final node in _cards.values.followedBy(_history.values).followedBy(_historyRemove.values)) {
      node.dispose();
    }
    super.dispose();
  }

  Widget _searchForm(bool tv) => BlocBuilder<SearchBloc, SearchState>(
    bloc: _bloc,
    buildWhen: (previous, current) => _validationMessage(previous) != _validationMessage(current),
    builder: (context, state) {
      final message = _validationMessage(state);
      final height = tv ? AppSizes.adaptiveTvControl : AppSizes.touchControl;
      final fieldStyle = AppTypography.searchFieldOf(context);
      final gap = tv ? AppSpacing.adaptiveTvControlGap : AppSpacing.sm;
      final glyph = tv ? 2.78.vmin.clamp(18.0, 20.0) : 20.0;
      final clearStyle = tv
          ? ButtonStyle(
              backgroundBuilder: (context, states, child) => AppFocusBorder(
                focused: states.contains(WidgetState.focused),
                immediateStroke: true,
                child: child ?? const SizedBox.shrink(),
              ),
            )
          : null;

      return Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        spacing: AppSpacing.sm,
        children: [
          Focus(
            canRequestFocus: false,
            onKeyEvent: _formKey,
            child: IntrinsicHeight(
              child: Row(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                spacing: gap,
                children: [
                  Expanded(
                    child: Semantics(
                      label: 'Название аниме',
                      child: AppInputFrame(
                        focusNode: _field,
                        hasError: message != null,
                        child: TextField(
                          key: const ValueKey('search-query'),
                          controller: _query,
                          focusNode: _field,
                          readOnly: tv && !_editing,
                          style: fieldStyle,
                          textAlignVertical: TextAlignVertical.center,
                          textInputAction: TextInputAction.search,
                          onTap: tv ? _startEditing : null,
                          onSubmitted: (_) => _search(),
                          decoration: InputDecoration(
                            border: InputBorder.none,
                            enabledBorder: InputBorder.none,
                            focusedBorder: InputBorder.none,
                            contentPadding: const EdgeInsets.symmetric(horizontal: AppSpacing.md),
                            hintText: _field.hasFocus ? null : 'Название аниме',
                            suffixIconConstraints: tv ? BoxConstraints.tightFor(width: height, height: height) : null,
                            suffixIcon: IconButton(
                              key: const ValueKey('search-clear'),
                              style: clearStyle,
                              focusNode: _clear,
                              tooltip: 'Очистить запрос',
                              constraints: tv ? BoxConstraints.tightFor(width: height, height: height) : null,
                              onPressed: _query.text.isEmpty
                                  ? null
                                  : () {
                                      _query.clear();
                                      _bloc.add(const SearchSubmitted(''));
                                      _field.requestFocus();
                                    },
                              icon: AppIcon(AppIconType.x, size: glyph),
                            ),
                          ),
                        ),
                      ),
                    ),
                  ),
                  AppButton(
                    key: const ValueKey('search-submit'),
                    focusNode: _submit,
                    icon: AppIcon(AppIconType.search, size: glyph),
                    label: 'Найти',
                    focusMotion: AppButtonFocusMotion.search,
                    minHeight: height,
                    adaptiveTv: tv,
                    onPressed: _search,
                  ),
                ],
              ),
            ),
          ),
          if (message != null)
            Semantics(
              liveRegion: true,
              child: Text(message, style: const TextStyle(color: AppPalette.danger)),
            ),
        ],
      );
    },
  );

  @override
  Widget build(BuildContext context) {
    ref
      ..listen(searchRepositoryProvider, (_, _) => _sourceChanged())
      ..listen(searchHistoryRepositoryProvider, (_, _) => _sourceChanged());
    final tv = AppLayoutScope.isTvOf(context);

    return LayoutBuilder(
      builder: (context, constraints) {
        final compact = !tv && constraints.maxHeight < 160;
        var formInset = tv ? AppSpacing.lg : AppSpacing.md;
        if (compact) formInset = AppSpacing.xs;
        final form = Padding(
          padding: EdgeInsets.all(formInset),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              if (tv) ...[
                Text('Поиск', style: AppTypography.sectionTitleOf(context)),
                const SizedBox(height: AppSpacing.md),
              ],
              _searchForm(tv),
            ],
          ),
        );
        return Column(
          children: [
            if (tv)
              form
            else
              ConstrainedBox(
                constraints: BoxConstraints(maxHeight: constraints.maxHeight),
                child: SingleChildScrollView(primary: false, child: form),
              ),
            Expanded(
              child: LayoutBuilder(
                builder: (context, resultsConstraints) => BlocConsumer<SearchBloc, SearchState>(
                  bloc: _bloc,
                  listener: _searchStateChanged,
                  buildWhen: (previous, current) => previous != current,
                  builder: (context, state) {
                    if (compact && resultsConstraints.maxHeight < 100) {
                      return const SizedBox.shrink();
                    }
                    if (state.status == SearchStatus.loading) {
                      return const SearchLoading();
                    }
                    if (state.items.isNotEmpty) {
                      return tv ? _tvResults(state) : _mobileResults(state);
                    }
                    if (_validationMessage(state) != null) {
                      return state.history.isNotEmpty ? _recent(state) : _feedback(const SearchState());
                    }
                    if (state.status == SearchStatus.idle && state.history.isNotEmpty) {
                      return _recent(state);
                    }

                    return _feedback(state);
                  },
                ),
              ),
            ),
          ],
        );
      },
    );
  }
}
