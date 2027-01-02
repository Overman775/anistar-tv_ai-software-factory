import 'dart:async';

import 'package:app_logging/app_logging.dart';
import 'package:app_logging/providers.dart';
import 'package:core/data.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../auth/auth_providers.dart';
import '../../../catalog/domain/models/catalog_filter.dart';
import '../../../common/presentation/rating_presentation.dart';
import '../../../favorites/favorites_providers.dart';
import '../../../favorites/presentation/favorite_button.dart';
import '../../../player/domain/models/playback_session.dart';
import '../../../player/player_providers.dart';
import '../../../watch_history/watched_episodes.dart';
import '../../anime_providers.dart';
import '../../domain/models/anime_episode.dart';
import '../../domain/models/anime_part.dart';
import '../../domain/models/anime_screen_data.dart';
import '../../domain/models/episode_order.dart';
import '../../domain/repositories/anime_repository.dart';
import '../widgets/anime_card_actions.dart';
import '../widgets/anime_detail_filter_actions.dart';
import '../widgets/anime_detail_filter_groups.dart';
import '../widgets/anime_hero.dart';
import '../widgets/anime_layout.dart';
import '../widgets/anime_skeleton.dart';
import '../widgets/anime_watch_order.dart';
import '../widgets/episode_card.dart';
import '../widgets/episode_grid.dart';
import '../widgets/mobile_anime_content.dart';
import '../widgets/mobile_anime_skeleton.dart';

typedef AnimePlaybackLauncher = Future<PlayerReturn?> Function(AnimeEpisode episode, bool reversed, Object routeToken);

class AnimeScreen extends ConsumerStatefulWidget {
  const AnimeScreen({
    required this.animeId,
    required this.slug,
    required this.fallbackTitle,
    this.onEpisodeTap,
    this.onEpisodePlay,
    this.fallbackPosterUri,
    this.onFilterTap,
    this.onPartTap,
    this.embedded = false,
    this.onOpenNavigation,
    super.key,
  }) : assert(onEpisodeTap != null || onEpisodePlay != null);

  final int animeId;
  final bool embedded;
  final VoidCallback? onOpenNavigation;
  final ValueChanged<CatalogFilter>? onFilterTap;
  final ValueChanged<AnimePart>? onPartTap;
  final String fallbackTitle;
  final Uri? fallbackPosterUri;
  final ValueChanged<AnimeEpisode>? onEpisodeTap;
  final AnimePlaybackLauncher? onEpisodePlay;
  final String slug;

  @override
  ConsumerState<AnimeScreen> createState() => _AnimeScreenState();
}

class _AnimeScreenState extends ConsumerState<AnimeScreen> with SingleTickerProviderStateMixin {
  late final _disclosure = AnimationController(vsync: this, animationBehavior: AnimationBehavior.preserve);
  final _scrollController = ScrollController();
  final _contentFocus = FocusScopeNode(debugLabel: 'Карточка аниме');
  final _detailsFocus = FocusNode(debugLabel: 'Подробнее');
  final _favoriteFocus = FocusNode(debugLabel: 'Избранное сериала');
  final _retryFocus = FocusNode(debugLabel: 'Повторить');
  final _emptyBackFocus = FocusNode(debugLabel: 'Вернуться');
  final _orderFocus = FocusNode(debugLabel: 'Порядок серий');
  final _storyFocus = FocusNode(debugLabel: 'Сюжет');
  final _episodeGrid = GlobalKey();
  final _episodeFocus = <String, FocusNode>{};
  final _partFocus = <AnimePart, FocusNode>{};
  final _filterFocus = <String, FocusNode>{};
  List<String> _episodeKeys = [];
  List<CatalogFilter> _filters = [];
  int _episodeColumns = 3;
  double _episodeHeight = 0;
  double _episodeRowGap = 0;
  Size? _lastWindowSize;
  String? _selectedEpisode;
  bool _reversed = true;
  int _returnRevision = 0;
  int _episodeNavigationGeneration = 0;
  int _playbackGeneration = 0;
  bool _playbackInFlight = false;
  bool _expanded = false;
  bool _closingBackHeld = false;
  bool _initialFocusPending = true;
  bool _initialFocusScheduled = false;

  AnimeScreenData? _data;
  String? _loadError;
  Future<void>? _loadFlight;
  Completer<void>? _loadCancellation;
  EpisodeSnapshotWriter? _snapshotWriter;
  int _loadGeneration = 0;
  late (AnimeRepository, String?, bool) _source;

  EpisodeOrder<AnimeEpisode> _order(Iterable<AnimeEpisode> episodes) => EpisodeOrder(
    episodes,
    numberOf: (episode) => episode.exactNumber,
    sourceIndexOf: (episode) => episode.sourceIndex,
    keyOf: (episode) => episode.key,
    available: (episode) => episode.canPlay,
  );

  List<AnimeEpisode> get _displayedEpisodes => _order(_data?.episodes ?? const []).displayed(reversed: _reversed);

  String _tileKey(AnimeEpisode episode) => episode.key ?? 'unavailable:${episode.sourceIndex}';

  @override
  void initState() {
    super.initState();
    _source = _readSource();
    unawaited(_load());
  }

  (AnimeRepository, String?, bool) _readSource() {
    final access = ref.read(authAccessProvider);

    return (ref.read(animeRepositoryProvider), access.account, access.canUseAccount);
  }

  Future<void> _load({bool preserveContent = false}) {
    if (_loadFlight case final pending?) return pending;
    if (!preserveContent) _data = null;
    if (_data == null) {
      _loadError = null;
      _initialFocusPending = true;
    }
    final generation = ++_loadGeneration;
    final cancellation = Completer<void>();
    _loadCancellation = cancellation;
    final rememberEpisodes = ref.read(animeKnownEpisodesProvider).beginLoad(widget.animeId, widget.slug);
    _snapshotWriter = rememberEpisodes;
    final flight = _performLoad(generation, preserveContent, cancellation.future, rememberEpisodes).whenComplete(() {
      if (!cancellation.isCompleted) cancellation.complete();
      if (generation == _loadGeneration) {
        _loadFlight = null;
        _loadCancellation = null;
      }
    });
    _loadFlight = flight;

    return flight;
  }

  Future<void> _performLoad(
    int generation,
    bool preserveContent,
    Future<void> cancellation,
    EpisodeSnapshotWriter rememberEpisodes,
  ) async {
    final logger = ref.read(loggerProvider);
    final revision = ref.read(favoritesControllerProvider).revision;
    final repository = _source.$1;
    try {
      final result = await Future.any<Result<AnimeScreenData, Failure>?>([
        repository.getAnime(id: widget.animeId, slug: widget.slug),
        cancellation.then<Result<AnimeScreenData, Failure>?>((_) => null),
      ]);
      if (!_isCurrentLoad(generation) || result == null) return;

      result.when(
        failure: (failure) => _showFailure(failure.message, preserveContent),
        success: (data) {
          if (ref.read(favoritesControllerProvider).revision == revision) {
            ref.read(favoritesControllerProvider.notifier).observe(data.details.id, data.details.isFavorite);
          }
          final episodes = _order(data.episodes).sequence;
          if (data.details.id == widget.animeId) rememberEpisodes(episodes);
          setState(() {
            _data = AnimeScreenData(details: data.details, episodes: episodes);
            _loadError = null;
            if (!episodes.any((episode) => episode.key == _selectedEpisode)) _selectedEpisode = null;
            if (episodes.isEmpty) {
              _expanded = true;
              _disclosure.value = 1;
            }
          });
          logger.infoFor<AnimeScreen>('Anime loaded: ${episodes.length} episodes');
        },
      );
    } on Object {
      if (_isCurrentLoad(generation)) {
        _showFailure('Не удалось загрузить данные аниме. Повторите попытку.', preserveContent);
      }
    }
  }

  bool _isCurrentLoad(int generation) => mounted && generation == _loadGeneration && _source == _readSource();

  void _showFailure(String message, bool preserveContent) {
    if (preserveContent && _data != null) {
      if (ModalRoute.isCurrentOf(context) != false) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('Не удалось обновить аниме. $message')));
      }

      return;
    }
    setState(() => _loadError = message);
  }

  Future<void> _refreshMobile() {
    if (_loadFlight case final pending?) return pending;
    late Future<void> refresh;
    setState(() {
      refresh = _load(preserveContent: true);
    });

    return refresh;
  }

  void _retry() {
    if (_loadFlight != null) return;
    setState(() => unawaited(_load()));
  }

  void _onSourceChanged() {
    final source = _readSource();
    if (source == _source) return;
    setState(() {
      _source = source;
      _resetRouteData();
    });
  }

  void _resetRouteData() {
    _loadCancellation?.complete();
    ++_episodeNavigationGeneration;
    ++_playbackGeneration;
    _playbackInFlight = false;
    _loadFlight = null;
    _snapshotWriter = null;
    _expanded = false;
    _disclosure.value = 0;
    _selectedEpisode = null;
    _episodeKeys = [];
    _reversed = true;
    _filters = [];
    if (_scrollController.hasClients) _scrollController.jumpTo(0);
    unawaited(_load());
  }

  void _scheduleInitialFocus() {
    if (!_initialFocusPending || _initialFocusScheduled || !AppLayoutScope.isTvOf(context)) return;
    if (_data == null && _loadError == null) return;
    _initialFocusScheduled = true;
    WidgetsBinding.instance.addPostFrameCallback((_) {
      _initialFocusScheduled = false;
      if (!mounted || !_initialFocusPending || !_contentFocus.hasFocus || ModalRoute.isCurrentOf(context) == false) {
        return;
      }
      _initialFocusPending = false;
      if (!_contentFocus.hasPrimaryFocus) return;
      final first = _displayedEpisodes.indexWhere((episode) => episode.canPlay);
      if (first < 0) {
        if (_loadError != null) {
          _retryFocus.requestFocus();
        } else if (_data?.episodes.isEmpty == true) {
          (_favoriteFocus.context != null
                  ? _favoriteFocus
                  : _visibleFilters.firstOrNull ?? _visibleParts.firstOrNull ?? _emptyBackFocus)
              .requestFocus();
        } else {
          _detailsFocus.requestFocus();
        }
      } else {
        unawaited(_focusEpisode(-_episodeColumns, first));
      }
    });
  }

  void _toggleDetails() {
    setState(() => _expanded = !_expanded);
    final duration = AppMotion.durationOf(context, _expanded ? AppMotion.page : AppMotion.pageReverse);
    if (duration == Duration.zero) {
      _disclosure.value = _expanded ? 1 : 0;
    } else if (_expanded) {
      unawaited(_disclosure.animateTo(1, duration: duration, curve: Curves.easeOutCubic));
    } else {
      unawaited(_disclosure.animateBack(0, duration: duration, curve: Curves.easeOutCubic));
    }
    if (!_expanded && AppLayoutScope.isTvOf(context)) _focusTarget(_detailsFocus);
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    if (AppMotion.reducedOf(context) && _disclosure.isAnimating) _disclosure.value = _expanded ? 1 : 0;
    final size = MediaQuery.sizeOf(context);
    final previous = _lastWindowSize;
    _lastWindowSize = size;
    if (previous != null && previous != size) {
      final focus = FocusManager.instance.primaryFocus;
      final key = _episodeFocus.entries.where((entry) => identical(entry.value, focus)).firstOrNull?.key;
      if (key != null) {
        final navigationGeneration = _episodeNavigationGeneration;
        WidgetsBinding.instance.addPostFrameCallback((_) {
          final current = FocusManager.instance.primaryFocus;
          if (!mounted ||
              navigationGeneration != _episodeNavigationGeneration ||
              (current != focus && current != _contentFocus && current != null) ||
              ModalRoute.isCurrentOf(context) == false)
            return;
          final index = _episodeKeys.indexOf(key);
          if (index >= 0) unawaited(_focusEpisode(-1, index));
        });
      }
    }
  }

  void _openEpisode(AnimeEpisode episode) {
    if (!episode.canPlay || _playbackInFlight || ModalRoute.isCurrentOf(context) == false) return;
    ++_episodeNavigationGeneration;
    setState(() => _selectedEpisode = episode.key);
    final play = widget.onEpisodePlay;
    if (play == null) {
      widget.onEpisodeTap?.call(episode);
    } else {
      unawaited(_restoreEpisodeAfterPlayback(episode, play));
    }
  }

  Future<void> _restoreEpisodeAfterPlayback(AnimeEpisode episode, AnimePlaybackLauncher play) async {
    final generation = ++_playbackGeneration;
    final loadGeneration = _loadGeneration;
    final source = _source;
    final token = Object();
    final origin = ref.read(playbackOriginProvider);
    final access = ref.read(watchHistoryAccountProvider);
    final accessGeneration = ref.read(authControllerProvider).value?.profileContextGeneration;
    PlayerReturn? result;
    _playbackInFlight = true;
    try {
      result = await play(episode, _reversed, token);
    } finally {
      if (generation == _playbackGeneration) _playbackInFlight = false;
    }
    final playback = result;
    if (mounted &&
        playback == null &&
        generation == _playbackGeneration &&
        loadGeneration == _loadGeneration &&
        source == _readSource() &&
        ref.read(playbackOriginProvider) == origin &&
        ref.read(watchHistoryAccountProvider) == access &&
        ref.read(authControllerProvider).value?.profileContextGeneration == accessGeneration) {
      setState(() => _returnRevision++);
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!mounted || generation != _playbackGeneration || ModalRoute.isCurrentOf(context) == false) return;
        final index = _episodeKeys.indexOf(_tileKey(episode));
        if (index >= 0 && AppLayoutScope.isTvOf(context)) unawaited(_focusEpisode(index, index));
      });
    }
    if (!mounted ||
        playback == null ||
        !identical(playback.routeToken, token) ||
        playback.animeId != widget.animeId ||
        playback.origin != origin ||
        playback.accessScope != access ||
        playback.accessGeneration != accessGeneration ||
        ref.read(playbackOriginProvider) != origin ||
        ref.read(watchHistoryAccountProvider) != access ||
        ref.read(authControllerProvider).value?.profileContextGeneration != accessGeneration ||
        generation != _playbackGeneration ||
        loadGeneration != _loadGeneration ||
        source != _readSource())
      return;
    final confirmed = access == null ? null : ref.read(watchedEpisodesProvider(widget.animeId)).asData?.value;
    final episodes = playback.episodes
        .map(
          (item) => AnimeEpisode(
            number: item.number,
            title: item.title,
            key: item.key,
            numberText: item.numberText,
            sourceIndex: item.sourceIndex,
            isAvailable: item.isAvailable,
            previewUri: item.previewUri,
            isWatched: access != null && (confirmed?.contains(item.key) ?? item.isWatched),
          ),
        )
        .toList();
    final currentData = _data;
    if (currentData == null || !episodes.any((item) => item.key == playback.episodeKey && item.canPlay)) return;
    final ordered = _order(episodes).sequence;
    if (currentData.details.id == widget.animeId) _snapshotWriter?.call(ordered);
    setState(() {
      _data = AnimeScreenData(details: currentData.details, episodes: ordered);
      _reversed = playback.reversed;
      _selectedEpisode = playback.episodeKey;
      _returnRevision++;
    });
    final selected = playback.episodeKey;

    WidgetsBinding.instance
      ..addPostFrameCallback((_) {
        if (!mounted ||
            generation != _playbackGeneration ||
            loadGeneration != _loadGeneration ||
            source != _readSource() ||
            ModalRoute.of(context)?.isCurrent == false) {
          return;
        }
        final index = _episodeKeys.indexOf(selected);
        if (index < 0) return;
        setState(() => _selectedEpisode = selected);
        if (AppLayoutScope.isTvOf(context)) {
          unawaited(_focusEpisode(_episodeKeys.indexOf(_tileKey(episode)), index));
        }
      })
      ..ensureVisualUpdate();
  }

  Widget _errorBody(BuildContext context, String message) {
    final error = TvStateView(
      icon: AppIconType.circleAlert,
      title: 'Не удалось загрузить аниме',
      message: message,
      actionLabel: 'Повторить',
      actionFocusNode: _retryFocus,
      autofocusAction: false,
      onAction: _retry,
      adaptiveTv: true,
    );
    if (AppLayoutScope.isTvOf(context)) return error;

    return RefreshIndicator(
      onRefresh: _refreshMobile,
      child: LayoutBuilder(
        builder: (context, constraints) => SingleChildScrollView(
          physics: const AlwaysScrollableScrollPhysics(),
          child: ConstrainedBox(
            constraints: BoxConstraints(minHeight: constraints.maxHeight),
            child: error,
          ),
        ),
      ),
    );
  }

  AnimeDisclosure _buildDisclosure(AnimeScreenData data) {
    final details = data.details;
    final groups = AnimeDetailFilterGroups.fromDetails(
      details,
      widget.onFilterTap == null ? const [] : details.filters,
    );
    _filters = [
      for (final row in groups.rows)
        for (final value in row.values) ?value.filter,
    ];
    final parts = details.parts.where((part) => part.label.trim().isNotEmpty).toList();

    return AnimeDisclosure(
      progress: _disclosure,
      expanded: _expanded,
      child: AnimeHero(
        data: data,
        storyFocus: _storyFocus,
        forceStoryFocus: data.episodes.isEmpty,
        fallbackPosterUri: widget.fallbackPosterUri,
        metadata: AnimeDetailFilterActions(
          groups: groups,
          focusNodes: _filterFocus,
          onSelected: (filter) {
            if (_expanded && ModalRoute.isCurrentOf(context) != false) widget.onFilterTap?.call(filter);
          },
          rating: RatingPresentation.from(details.rating),
        ),
        watchOrder: parts.isEmpty
            ? null
            : AnimeWatchOrder(
                parts: parts,
                currentId: details.id,
                onSelected: widget.onPartTap,
                focusNodes: _partFocus,
              ),
      ),
    );
  }

  Widget _readyBody(BuildContext context, AnimeScreenData data, bool hasAccount) {
    final tv = AppLayoutScope.isTvOf(context);
    final watched = hasAccount ? ref.watch(watchedEpisodesProvider(widget.animeId)).asData?.value : null;
    final favorite = hasAccount
        ? FavoriteButton(
            focusNode: tv ? _favoriteFocus : null,
            animeId: data.details.id,
            slug: data.details.slug,
            initialFavorite: data.details.isFavorite,
          )
        : null;
    final displayed = AnimeScreenData(details: data.details, episodes: _displayedEpisodes);
    final variants = episodeVariants<AnimeEpisode>(
      data.episodes,
      keyOf: (episode) => episode.key,
      labelOf: (episode) => episode.title,
      sourceIndexOf: (episode) => episode.sourceIndex,
    );
    final disclosure = _buildDisclosure(displayed);
    _episodeKeys = displayed.episodes.map(_tileKey).toList(growable: false);
    if (tv) {
      return _tvBody(context, displayed, favorite, disclosure, watched ?? const <String>{}, variants);
    }

    return MobileAnimeContent(
      key: ValueKey(widget.animeId),
      data: displayed,
      watched: watched ?? const <String>{},
      expanded: _expanded,
      selectedEpisode: _selectedEpisode,
      onToggleDetails: _toggleDetails,
      disclosure: disclosure,
      controller: _scrollController,
      onEpisodeTap: _openEpisode,
      onRefresh: _refreshMobile,
      favoriteAction: favorite,
      variants: variants,
      orderAction: displayed.episodes.length > 1 ? _orderButton(tv: false) : null,
      revealRevision: _returnRevision,
    );
  }

  Widget _orderButton({required bool tv}) => AppButton(
    label: _reversed ? 'С конца списка' : 'С начала списка',
    focusNode: tv ? _orderFocus : null,
    adaptiveTv: tv,
    variant: AppButtonVariant.neutral,
    onPressed: () => setState(() => _reversed = !_reversed),
  );

  Widget _tvBody(
    BuildContext context,
    AnimeScreenData data,
    Widget? favorite,
    Widget disclosure,
    Set<String> watched,
    Map<String, int> variants,
  ) {
    final horizontal = AnimeLayout.horizontalInset;
    final vertical = AnimeLayout.verticalInset;

    return CustomScrollView(
      controller: _scrollController,
      slivers: [
        SliverPadding(
          padding: EdgeInsets.symmetric(horizontal: horizontal, vertical: vertical),
          sliver: SliverToBoxAdapter(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              spacing: AppSpacing.lg,
              children: [
                Semantics(header: true, child: Text(data.details.title, style: AppTypography.detailTitleOf(context))),
                AnimeCardActions(
                  showFavorite: favorite != null,
                  showDetails: data.episodes.isNotEmpty,
                  expanded: _expanded,
                  onToggleDetails: _toggleDetails,
                  detailsFocus: _detailsFocus,
                  favoriteAction: favorite,
                ),
              ],
            ),
          ),
        ),
        SliverToBoxAdapter(child: disclosure),
        if (data.episodes.isEmpty)
          SliverPadding(
            padding: EdgeInsets.symmetric(horizontal: horizontal, vertical: vertical),
            sliver: SliverToBoxAdapter(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text('Список серий недоступен'),
                  AppButton(
                    label: 'Вернуться',
                    focusNode: _emptyBackFocus,
                    onPressed: () => Navigator.of(context).maybePop(),
                  ),
                ],
              ),
            ),
          ),
        if (data.episodes.isNotEmpty)
          SliverPadding(
            padding: EdgeInsets.fromLTRB(horizontal, vertical, horizontal, AppSpacing.sm),
            sliver: SliverToBoxAdapter(
              child: AppSectionHeader(
                title: 'Серии',
                titleStyle: AppTypography.sectionTitleOf(context),
                trailing: data.episodes.length > 1 ? _orderButton(tv: true) : null,
              ),
            ),
          ),
        if (data.episodes.isNotEmpty)
          SliverPadding(
            padding: EdgeInsets.fromLTRB(horizontal, AppSpacing.sm, horizontal, 72),
            sliver: SliverLayoutBuilder(
              builder: (context, constraints) {
                final geometry = EpisodeGrid.measure(
                  context,
                  constraints.crossAxisExtent,
                  data.episodes,
                  tv: true,
                  variants: variants,
                );
                _episodeColumns = geometry.columns;
                _episodeHeight = geometry.tileHeight;
                _episodeRowGap = geometry.rowGap;

                return SliverGrid.builder(
                  key: _episodeGrid,
                  gridDelegate: SliverGridDelegateWithFixedCrossAxisCount(
                    crossAxisCount: _episodeColumns,
                    mainAxisSpacing: geometry.rowGap,
                    crossAxisSpacing: geometry.columnGap,
                    mainAxisExtent: _episodeHeight,
                  ),
                  itemCount: data.episodes.length,
                  findChildIndexCallback: _episodeIndexForKey,
                  itemBuilder: (context, index) {
                    final episode = data.episodes[index];

                    return _EpisodeFocusTile(
                      key: ValueKey(_tileKey(episode)),
                      label: episode.title,
                      onNode: (node, present) {
                        final key = _tileKey(episode);
                        if (present) {
                          _episodeFocus[key] = node;
                        } else if (identical(_episodeFocus[key], node)) {
                          _episodeFocus.remove(key);
                        }
                      },
                      builder: (episodeContext, node) => EpisodeCard(
                        focusNode: node,
                        episode: episode,
                        episodeHeight: _episodeHeight,
                        longNumbers: geometry.longNumbers,
                        selected: _selectedEpisode != null && _selectedEpisode == episode.key,
                        isWatched: watched.contains(episode.key),
                        variant: variants[episode.key],
                        onFocusChanged: (focused) => _revealIfFocused(episodeContext, focused, alignment: 0.58),
                        onTap: () => _openEpisode(episode),
                      ),
                    );
                  },
                );
              },
            ),
          ),
      ],
    );
  }

  int? _episodeIndexForKey(Key key) {
    final index = key is ValueKey<String> ? _episodeKeys.indexOf(key.value) : -1;

    return index < 0 ? null : index;
  }

  int? _nearestPlayable(int index, LogicalKeyboardKey direction) {
    final episodes = _displayedEpisodes;
    final row = index ~/ _episodeColumns;
    final column = index % _episodeColumns;
    if (direction == LogicalKeyboardKey.arrowLeft || direction == LogicalKeyboardKey.arrowRight) {
      final step = direction == LogicalKeyboardKey.arrowRight ? 1 : -1;
      for (var i = index + step; i >= 0 && i < episodes.length && i ~/ _episodeColumns == row; i += step) {
        if (episodes[i].canPlay) return i;
      }
      return null;
    }
    final step = direction == LogicalKeyboardKey.arrowDown ? 1 : -1;
    for (
      var targetRow = row + step;
      targetRow >= 0 && targetRow * _episodeColumns < episodes.length;
      targetRow += step
    ) {
      final start = targetRow * _episodeColumns;
      final end = (start + _episodeColumns).clamp(0, episodes.length);
      final choices = [
        for (var i = start; i < end; i++)
          if (episodes[i].canPlay) i,
      ];
      if (choices.isNotEmpty) {
        choices.sort((a, b) => ((a - start) - column).abs().compareTo(((b - start) - column).abs()));
        return choices.first;
      }
    }
    return null;
  }

  KeyEventResult _handleNavigation(FocusNode node, KeyEvent event) {
    final key = event.logicalKey;
    if (key == LogicalKeyboardKey.escape || key == LogicalKeyboardKey.goBack) {
      if (_expanded && _data?.episodes.isNotEmpty == true && event is KeyDownEvent) {
        _closingBackHeld = true;
        _toggleDetails();

        return KeyEventResult.handled;
      }
      if (_closingBackHeld) {
        if (event is KeyUpEvent) _closingBackHeld = false;

        return KeyEventResult.handled;
      }
    }
    final move = event is KeyDownEvent || event is KeyRepeatEvent;
    final current = FocusManager.instance.primaryFocus;
    final index = _episodeKeys.indexWhere((key) => identical(_episodeFocus[key], current));
    final parts = _visibleParts;
    final filters = _visibleFilters;
    final story = _visibleStory;
    if (story != null && current == story && _isArrowKey(key)) {
      if (move && key == LogicalKeyboardKey.arrowLeft && widget.onOpenNavigation != null) {
        _initialFocusPending = false;
        widget.onOpenNavigation?.call();
      }
      if (move && (key == LogicalKeyboardKey.arrowUp || key == LogicalKeyboardKey.arrowDown)) {
        final down = key == LogicalKeyboardKey.arrowDown;
        if (!_moveStory(down: down)) {
          final target = down ? parts.firstOrNull : filters.lastOrNull ?? _availableDetails ?? _availableFavorite;
          if (target != null) {
            _focusTarget(target);
          } else if (down) {
            final first = _displayedEpisodes.indexWhere((episode) => episode.canPlay);
            if (first >= 0) unawaited(_focusEpisode(-_episodeColumns, first));
          }
        }
      }
      return KeyEventResult.handled;
    }
    if (current == _orderFocus && _isArrowKey(key)) {
      if (move && key == LogicalKeyboardKey.arrowDown) {
        final first = _displayedEpisodes.indexWhere((episode) => episode.canPlay);
        if (first >= 0) unawaited(_focusEpisode(-_episodeColumns, first));
      } else if (move && (key == LogicalKeyboardKey.arrowLeft || key == LogicalKeyboardKey.arrowUp)) {
        final target = parts.lastOrNull ?? story ?? filters.lastOrNull ?? _availableFavorite ?? _detailsFocus;
        if (target.context != null && target.canRequestFocus) {
          _focusTarget(target, storyFromBelow: true);
        }
      }
      return KeyEventResult.handled;
    }
    if (key == LogicalKeyboardKey.arrowLeft &&
        widget.onOpenNavigation != null &&
        (current == _contentFocus ||
            current == _detailsFocus ||
            current == parts.firstOrNull ||
            current == filters.firstOrNull ||
            index >= 0 && index % _episodeColumns == 0)) {
      if (move) {
        _initialFocusPending = false;
        widget.onOpenNavigation?.call();
      }

      return KeyEventResult.handled;
    }
    if (index >= 0) return _handleEpisodeNavigation(index, key, move);
    if (!_isArrowKey(key)) return KeyEventResult.ignored;
    final target = _actionTarget(current, key, parts, filters);
    if (target == null || !target.canRequestFocus || target.context == null) {
      if (key == LogicalKeyboardKey.arrowDown &&
          _episodeKeys.isNotEmpty &&
          (current == _detailsFocus ||
              current == _favoriteFocus ||
              parts.contains(current) ||
              filters.contains(current))) {
        final first = _displayedEpisodes.indexWhere((episode) => episode.canPlay);
        if (move && first >= 0) unawaited(_focusEpisode(-_episodeColumns, first));

        return KeyEventResult.handled;
      }

      return KeyEventResult.ignored;
    }
    if (move) _focusTarget(target, storyFromBelow: key == LogicalKeyboardKey.arrowUp);

    return KeyEventResult.handled;
  }

  bool _isArrowKey(LogicalKeyboardKey key) =>
      key == LogicalKeyboardKey.arrowLeft ||
      key == LogicalKeyboardKey.arrowRight ||
      key == LogicalKeyboardKey.arrowUp ||
      key == LogicalKeyboardKey.arrowDown;

  KeyEventResult _handleEpisodeNavigation(int index, LogicalKeyboardKey key, bool move) {
    if (key == LogicalKeyboardKey.arrowUp && _nearestPlayable(index, key) == null) {
      final target =
          _visibleParts.lastOrNull ??
          _visibleStory ??
          _visibleFilters.lastOrNull ??
          _availableDetails ??
          _availableFavorite ??
          _detailsFocus;
      if (move) {
        _focusTarget(target, storyFromBelow: true);
      }

      return KeyEventResult.handled;
    }
    if (!_isArrowKey(key)) return KeyEventResult.ignored;
    final next = _nearestPlayable(index, key);
    if (key == LogicalKeyboardKey.arrowRight && next == null && _orderFocus.context != null) {
      if (move) _focusTarget(_orderFocus);
      return KeyEventResult.handled;
    }
    if (next != null && move) unawaited(_focusEpisode(index, next));

    return KeyEventResult.handled;
  }

  List<FocusNode> get _visibleParts => !_expanded
      ? const []
      : [
          for (final part in _data?.details.parts ?? const <AnimePart>[])
            if (_partFocus[part] case final node? when node.context != null && node.canRequestFocus) node,
        ];

  List<FocusNode> get _visibleFilters => !_expanded
      ? const []
      : [
          for (final filter in _filters)
            if (_filterFocus[filter.path] case final node? when node.context != null && node.canRequestFocus) node,
        ];

  FocusNode? get _visibleStory =>
      _expanded && _storyFocus.context != null && _storyFocus.canRequestFocus ? _storyFocus : null;

  FocusNode? get _availableFavorite =>
      _favoriteFocus.context != null && _favoriteFocus.canRequestFocus ? _favoriteFocus : null;

  FocusNode? get _availableDetails =>
      _detailsFocus.context != null && _detailsFocus.canRequestFocus ? _detailsFocus : null;

  void _alignStory({required bool fromBelow}) {
    if (!_scrollController.hasClients || _visibleStory == null) return;
    final position = _scrollController.position;
    final viewport = position.viewportDimension;
    final viewportBox = position.context.storageContext.findRenderObject();
    if (viewportBox is! RenderBox) return;
    final top = viewportBox.localToGlobal(Offset.zero).dy;
    final rect = _storyFocus.rect;
    final delta = fromBelow ? rect.bottom - top - viewport * 0.91 : rect.top - top - viewport * 0.09;
    position.jumpTo((position.pixels + delta).clamp(position.minScrollExtent, position.maxScrollExtent));
  }

  bool _moveStory({required bool down}) {
    if (!_scrollController.hasClients || _visibleStory == null) return false;
    final position = _scrollController.position;
    final viewport = position.viewportDimension;
    final viewportBox = position.context.storageContext.findRenderObject();
    if (viewportBox is! RenderBox) return false;
    final top = viewportBox.localToGlobal(Offset.zero).dy;
    final rect = _storyFocus.rect;
    final remaining = down ? rect.bottom - top - viewport * 0.91 : top + viewport * 0.09 - rect.top;
    if (remaining < 2) return false;
    final delta = remaining.clamp(0.0, viewport * 0.75) * (down ? 1 : -1);
    final target = (position.pixels + delta).clamp(position.minScrollExtent, position.maxScrollExtent);
    if ((target - position.pixels).abs() < 2) return false;
    position.jumpTo(target);
    return true;
  }

  FocusNode? _neighborInRow(FocusNode? current, List<FocusNode> targets, {required bool down}) {
    if (current == null || current.context == null) return null;
    final origin = current.rect;
    double bestVertical = double.infinity;
    double bestHorizontal = double.infinity;
    FocusNode? best;
    for (final target in targets) {
      final bounds = target.rect;
      // Wrap aligns row members by their top edge, even with multiline labels.
      final distance = down ? bounds.top - origin.top : origin.top - bounds.top;
      if (distance < 0.5) continue;
      final horizontal = (origin.center.dx - bounds.center.dx).abs();
      if (distance < bestVertical - 0.5 || (distance <= bestVertical + 0.5 && horizontal < bestHorizontal)) {
        best = target;
        bestVertical = distance;
        bestHorizontal = horizontal;
      }
    }

    return best;
  }

  FocusNode? _actionTarget(FocusNode? current, LogicalKeyboardKey key, List<FocusNode> parts, List<FocusNode> filters) {
    final inParts = parts.contains(current);
    final targets = inParts ? parts : filters;
    final index = targets.indexWhere((node) => identical(node, current));
    if (index >= 0) {
      return switch (key) {
        LogicalKeyboardKey.arrowUp =>
          _neighborInRow(current, targets, down: false) ??
              (inParts ? _visibleStory ?? filters.lastOrNull : null) ??
              _detailsFocus,
        LogicalKeyboardKey.arrowDown =>
          _neighborInRow(current, targets, down: true) ?? (inParts ? null : _visibleStory ?? parts.firstOrNull),
        LogicalKeyboardKey.arrowLeft => targets.elementAtOrNull(index - 1) ?? current,
        LogicalKeyboardKey.arrowRight => targets.elementAtOrNull(index + 1) ?? current,
        _ => null,
      };
    }
    if (current == _detailsFocus || current == _favoriteFocus) {
      return switch (key) {
        LogicalKeyboardKey.arrowDown => filters.firstOrNull ?? _visibleStory ?? parts.firstOrNull,
        LogicalKeyboardKey.arrowUp => current,
        LogicalKeyboardKey.arrowRight when current == _detailsFocus =>
          _favoriteFocus.context == null ? current : _favoriteFocus,
        LogicalKeyboardKey.arrowLeft when current == _favoriteFocus => _detailsFocus,
        _ => null,
      };
    }

    return null;
  }

  void _focusTarget(FocusNode target, {bool storyFromBelow = false}) {
    ++_episodeNavigationGeneration;
    target.requestFocus();
    if (target == _visibleStory) _alignStory(fromBelow: storyFromBelow);
    if (target == _detailsFocus || target == _favoriteFocus) {
      if (target.context case final targetContext?) _revealIfFocused(targetContext, true);
    }
  }

  Future<void> _focusEpisode(int from, int to) async {
    if (to < 0 || to >= _episodeKeys.length || !_displayedEpisodes[to].canPlay) return;
    final generation = ++_episodeNavigationGeneration;
    final episodeKey = _episodeKeys[to];
    final target = _episodeFocus[episodeKey];
    if (target?.context != null) {
      target?.requestFocus();

      return;
    }
    if (!_scrollController.hasClients) return;
    final gridContext = _episodeGrid.currentContext;
    if (from < 0 && gridContext != null) {
      await Scrollable.ensureVisible(gridContext, alignment: 0);
      if (!mounted || generation != _episodeNavigationGeneration || !_scrollController.hasClients) return;
      final position = _scrollController.position;
      final rowOffset = (to ~/ _episodeColumns) * (_episodeHeight + _episodeRowGap);
      _scrollController.jumpTo((position.pixels + rowOffset).clamp(position.minScrollExtent, position.maxScrollExtent));
    } else {
      final rowDelta = to ~/ _episodeColumns - from ~/ _episodeColumns;
      final position = _scrollController.position;
      final offset = (position.pixels + rowDelta * (_episodeHeight + _episodeRowGap)).clamp(
        position.minScrollExtent,
        position.maxScrollExtent,
      );
      final duration = AppMotion.durationOf(context, AppMotion.fast);
      if (duration == Duration.zero) {
        _scrollController.jumpTo(offset);
      } else {
        await _scrollController.animateTo(offset, duration: duration, curve: AppMotion.enterCurve);
      }
    }
    if (!mounted || generation != _episodeNavigationGeneration || ModalRoute.isCurrentOf(context) == false) return;
    WidgetsBinding.instance
      ..addPostFrameCallback((_) {
        if (mounted && generation == _episodeNavigationGeneration && _episodeKeys.contains(episodeKey)) {
          final next = _episodeFocus[episodeKey];
          if (next?.context != null) next?.requestFocus();
        }
      })
      ..ensureVisualUpdate();
  }

  void _revealIfFocused(BuildContext target, bool focused, {double alignment = 0.5}) {
    if (!focused) return;
    unawaited(
      Scrollable.ensureVisible(
        target,
        alignment: alignment,
        duration: AppMotion.durationOf(context, AppMotion.standard),
        curve: AppMotion.enterCurve,
      ),
    );
  }

  @override
  void didUpdateWidget(covariant AnimeScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.animeId != widget.animeId || oldWidget.slug != widget.slug) _resetRouteData();
  }

  @override
  void dispose() {
    _loadCancellation?.complete();
    _disclosure.dispose();
    _scrollController.dispose();
    _contentFocus.dispose();
    _detailsFocus.dispose();
    _favoriteFocus.dispose();
    _retryFocus.dispose();
    _emptyBackFocus.dispose();
    _orderFocus.dispose();
    _storyFocus.dispose();
    for (final node in [..._partFocus.values, ..._filterFocus.values]) {
      node.dispose();
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    ref
      ..listen(animeRepositoryProvider, (_, _) => _onSourceChanged())
      ..listen(
        authAccessProvider.select((access) => (access.account, access.canUseAccount)),
        (_, _) => _onSourceChanged(),
      );
    final tv = AppLayoutScope.isTvOf(context);
    final hasAccount = ref.watch(authAccessProvider).canUseAccount;
    final body = switch ((_data, _loadError)) {
      (final data?, _) => _readyBody(context, data, hasAccount),
      (_, final message?) => _errorBody(context, message),
      _ =>
        tv
            ? AnimeSkeleton(title: widget.fallbackTitle, showFavorite: hasAccount)
            : MobileAnimeSkeleton(title: widget.fallbackTitle, showFavorite: hasAccount),
    };
    _scheduleInitialFocus();

    return PopScope(
      canPop: !tv || !_expanded || _data?.episodes.isEmpty == true,
      onPopInvokedWithResult: (didPop, _) {
        if (!didPop && tv && _expanded && _data?.episodes.isNotEmpty == true && _contentFocus.hasFocus)
          _toggleDetails();
      },
      child: FocusScope(
        node: _contentFocus,
        autofocus: tv,
        onFocusChange: (focused) {
          if (focused) {
            _scheduleInitialFocus();
          } else {
            _initialFocusPending = false;
            _closingBackHeld = false;
            ++_episodeNavigationGeneration;
          }
        },
        onKeyEvent: tv ? _handleNavigation : null,
        child: TvBackdrop(
          child: Scaffold(
            backgroundColor: Colors.transparent,
            appBar: tv || widget.embedded
                ? null
                : AppBar(
                    leading: ModalRoute.canPopOf(context) == true
                        ? IconButton(
                            tooltip: 'Назад к каталогу',
                            onPressed: () => Navigator.of(context).maybePop(),
                            icon: const AppIcon(AppIconType.arrowLeft),
                          )
                        : null,
                    backgroundColor: Colors.transparent,
                    surfaceTintColor: Colors.transparent,
                    flexibleSpace: const TvHeaderSurface(),
                  ),
            body: SafeArea(top: false, child: body),
          ),
        ),
      ),
    );
  }
}

class _EpisodeFocusTile extends StatefulWidget {
  const _EpisodeFocusTile({required this.label, required this.onNode, required this.builder, super.key});
  final String label;
  final void Function(FocusNode, bool) onNode;
  final Widget Function(BuildContext, FocusNode) builder;

  @override
  State<_EpisodeFocusTile> createState() => _EpisodeFocusTileState();
}

class _EpisodeFocusTileState extends State<_EpisodeFocusTile> {
  late final FocusNode _node = FocusNode(debugLabel: widget.label);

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
  Widget build(BuildContext context) => widget.builder(context, _node);
}
