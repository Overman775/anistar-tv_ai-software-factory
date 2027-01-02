import 'dart:async';

import 'package:app_logging/app_logging.dart';
import 'package:core/data.dart';
import 'package:flutter_bloc/flutter_bloc.dart';

import '../../domain/models/anime_page.dart';
import '../../domain/models/anime_summary.dart';
import '../../domain/repositories/catalog_repository.dart';
import '../../domain/repositories/filtered_catalog_repository.dart';
import 'catalog_event.dart';
import 'catalog_state.dart';

final class CatalogBloc extends Bloc<CatalogEvent, CatalogState> {
  final Logger _logger;
  CatalogRepository _repository;
  int _loadGeneration = 0;
  int _page = 1;
  int? _manualRefreshGeneration;
  final _pages = <AnimePage>[];
  final _removedFavorites = <int>{};
  int? _dirtyFavoritePage;
  bool _favoriteRefreshRunning = false;
  int? _favoriteRefreshPage;
  int? _favoriteRefreshGeneration;
  Completer<void>? _favoriteRefreshCompletion;
  bool _favoriteRefreshAgain = false;
  bool Function()? _favoriteCanRefresh;
  final _pageReads = <int, int>{};

  factory CatalogBloc({required CatalogRepository repository, required Logger logger}) =>
      CatalogBloc._(repository, logger);

  CatalogBloc._(this._repository, this._logger) : super(const CatalogInitial()) {
    on<CatalogStarted>(_onStarted);
    on<CatalogMoreRequested>(_onMoreRequested);
    on<CatalogFavoriteChanged>(_onFavoriteChanged);
    on<CatalogFavoriteRefreshRequested>(_onFavoriteRefreshRequested);
  }

  Future<void> _onMoreRequested(CatalogMoreRequested event, Emitter<CatalogState> emit) async {
    final current = state;
    if (event.canStart?.call() == false ||
        _dirtyFavoritePage != null ||
        !current.hasMore ||
        current is CatalogRefreshing ||
        current.items.isEmpty ||
        current is CatalogReady && current.isLoadingMore ||
        current is CatalogFailure && !current.isRefreshFailure && !event.retry) {
      return;
    }
    final generation = _loadGeneration;
    final repository = _repository;
    final page = _page + 1;
    final currentItems = current.items;
    emit(CatalogReady(items: currentItems, hasMore: true, nextPageSize: current.nextPageSize, isLoadingMore: true));

    final result = await _readPage(repository, page);
    if (isClosed || emit.isDone || generation != _loadGeneration) {
      _logger.debugFor<CatalogBloc>('Ignored outdated page $page response');

      return;
    }
    result.when(
      failure: (failure) {
        _logger.errorFor<CatalogBloc>(
          'Failed to load page $page',
          error: failure.message,
          stackTrace: failure.stackTrace,
        );
        emit(
          CatalogFailure(
            message: failure.message,
            items: currentItems,
            hasMore: current.hasMore,
            nextPageSize: current.nextPageSize,
          ),
        );
      },
      success: (nextPage) {
        _page = nextPage.page;
        _pages.removeWhere((page) => page.page >= nextPage.page);
        _pages.add(nextPage);
        final knownIds = currentItems.map((item) => item.id).toSet();
        final newItems = nextPage.items
            .where((item) => !_removedFavorites.contains(item.id) && knownIds.add(item.id))
            .toList(growable: false);
        _logger.infoFor<CatalogBloc>('Loaded page ${nextPage.page}: ${newItems.length} new items');
        emit(
          CatalogReady(
            items: List.unmodifiable([...currentItems, ...newItems]),
            hasMore: nextPage.hasNext,
            nextPageSize: nextPage.nextPageSize,
            confirmedSort: repository is FilteredCatalogRepository ? repository.sort : null,
          ),
        );
      },
    );
  }

  Future<void> _onStarted(CatalogStarted event, Emitter<CatalogState> emit) async {
    int? manualGeneration;
    try {
      final replacement = event.repository;
      final preserveContent = event.preserveContent && replacement == null;
      final preservePages = preserveContent && event.preservePages;
      final isManualRefresh = preserveContent && !preservePages;
      while (isManualRefresh && _favoriteRefreshPage == 1) {
        final activeRefresh = _favoriteRefreshCompletion;
        final activeGeneration = _favoriteRefreshGeneration;
        if (activeRefresh == null) break;
        await activeRefresh.future;
        if (isClosed || emit.isDone || _dirtyFavoritePage == null || activeGeneration == _loadGeneration) return;
        if (_favoriteRefreshRunning) continue;
        if (_favoriteCanRefresh?.call() == true) await _refreshFavoritePage(emit);
        return;
      }
      if (preserveContent && _manualRefreshGeneration == _loadGeneration) return;
      if (replacement != null) {
        _repository = replacement;
      }
      final repository = _repository;
      final previous = state;
      final pageCount = preservePages ? _page : 1;
      final generation = ++_loadGeneration;
      if (isManualRefresh) {
        manualGeneration = generation;
        _manualRefreshGeneration = generation;
      }
      if (!preserveContent) {
        _page = 1;
      }
      emit(
        preserveContent
            ? CatalogRefreshing(items: previous.items, hasMore: previous.hasMore, nextPageSize: previous.nextPageSize)
            : const CatalogLoading(),
      );

      var result = await _readPage(repository, 1);
      final loadedPages = <AnimePage>[];
      final mergedItems = <AnimeSummary>[];
      final knownIds = <int>{};
      final firstPage = result.successOrNull;
      if (firstPage != null) {
        loadedPages.add(firstPage);
        mergedItems.addAll(
          firstPage.items.where((item) => !_removedFavorites.contains(item.id) && knownIds.add(item.id)),
        );
      }
      for (var number = 2; number <= pageCount; number++) {
        if (isClosed || emit.isDone || generation != _loadGeneration) {
          return;
        }
        final loaded = result.successOrNull;
        if (loaded == null || !loaded.hasNext) {
          break;
        }
        result = await _readPage(repository, number);
        final page = result.successOrNull;
        if (page != null) {
          loadedPages.add(page);
          mergedItems.addAll(page.items.where((item) => !_removedFavorites.contains(item.id) && knownIds.add(item.id)));
        }
      }
      if (isClosed || emit.isDone || generation != _loadGeneration) {
        return;
      }
      result.when(
        failure: (failure) {
          emit(
            CatalogFailure(
              message: failure.message,
              items: preserveContent ? previous.items : const [],
              hasMore: preserveContent && previous.hasMore,
              nextPageSize: preserveContent ? previous.nextPageSize : null,
              isRefreshFailure: preserveContent,
            ),
          );
        },
        success: (page) {
          _page = page.page;
          _pages
            ..clear()
            ..addAll(loadedPages);
          _dirtyFavoritePage = null;
          _logger.infoFor<CatalogBloc>('Catalog loaded: ${mergedItems.length} items');
          emit(
            CatalogReady(
              items: List.unmodifiable(mergedItems),
              hasMore: page.hasNext,
              nextPageSize: page.nextPageSize,
              confirmedSort: repository is FilteredCatalogRepository ? repository.sort : null,
            ),
          );
        },
      );
    } finally {
      if (manualGeneration != null && _manualRefreshGeneration == manualGeneration) {
        _manualRefreshGeneration = null;
      }
      event.completion?.complete();
    }
  }

  Future<void> _onFavoriteChanged(CatalogFavoriteChanged event, Emitter<CatalogState> emit) async {
    final page = event.favorite
        ? 1
        : _pages.where((page) => page.items.any((item) => item.id == event.animeId)).firstOrNull?.page ?? 1;
    final dirty = _dirtyFavoritePage;
    _dirtyFavoritePage = dirty == null || page < dirty ? page : dirty;
    _favoriteCanRefresh = event.canStart;
    if (event.favorite) {
      _removedFavorites.remove(event.animeId);
    } else {
      _removedFavorites.add(event.animeId);
    }
    _loadGeneration++;
    final current = state;
    final items = current.items.where((item) => !_removedFavorites.contains(item.id)).toList(growable: false);
    emit(CatalogReady(items: List.unmodifiable(items), hasMore: current.hasMore, nextPageSize: current.nextPageSize));
    if (event.canStart()) await _refreshFavoritePage(emit);
  }

  Future<void> _onFavoriteRefreshRequested(CatalogFavoriteRefreshRequested event, Emitter<CatalogState> emit) {
    if (event.canStart case final canStart?) _favoriteCanRefresh = canStart;
    if (_favoriteCanRefresh?.call() == false || _favoriteRefreshRunning) return Future.value();
    if (state case final CatalogFailure failure when failure.isFavoriteRefreshFailure && !event.retry) {
      return Future.value();
    }
    return _refreshFavoritePage(emit);
  }

  Future<void> _refreshFavoritePage(Emitter<CatalogState> emit) async {
    final page = _dirtyFavoritePage;
    if (page == null) return;
    if (_favoriteRefreshRunning || (_pageReads[page] ?? 0) > 0) {
      _favoriteRefreshAgain = true;
      return;
    }
    _favoriteRefreshRunning = true;
    _favoriteRefreshPage = page;
    _favoriteRefreshGeneration = _loadGeneration;
    final completion = _favoriteRefreshCompletion = Completer<void>();
    final generation = _loadGeneration;
    final before = state;
    final prefix = _pages.where((value) => value.page < page).toList(growable: false);
    emit(CatalogRefreshing(items: before.items, hasMore: before.hasMore, nextPageSize: before.nextPageSize));
    try {
      final result = await _readPage(_repository, page);
      if (isClosed || emit.isDone || generation != _loadGeneration) return;
      result.when(
        failure: (failure) => emit(
          CatalogFailure(
            message: failure.message,
            items: before.items,
            hasMore: before.hasMore,
            nextPageSize: before.nextPageSize,
            isRefreshFailure: true,
            isFavoriteRefreshFailure: true,
          ),
        ),
        success: (fresh) {
          _pages
            ..clear()
            ..addAll(prefix)
            ..add(fresh);
          _page = fresh.page;
          _dirtyFavoritePage = null;
          final ids = <int>{};
          final items = <AnimeSummary>[
            for (final entry in _pages)
              for (final item in entry.items)
                if (!_removedFavorites.contains(item.id) && ids.add(item.id)) item,
          ];
          emit(CatalogReady(items: List.unmodifiable(items), hasMore: fresh.hasNext, nextPageSize: fresh.nextPageSize));
        },
      );
    } finally {
      _favoriteRefreshRunning = false;
      _favoriteRefreshPage = null;
      _favoriteRefreshGeneration = null;
      _favoriteRefreshCompletion = null;
      if (_favoriteRefreshAgain) {
        _favoriteRefreshAgain = false;
        if (!isClosed && _dirtyFavoritePage != null && _favoriteCanRefresh?.call() == true) {
          add(CatalogFavoriteRefreshRequested(canStart: _favoriteCanRefresh));
        }
      }
      completion.complete();
    }
  }

  Future<Result<AnimePage, Failure>> _readPage(CatalogRepository repository, int page) async {
    _pageReads[page] = (_pageReads[page] ?? 0) + 1;
    try {
      return await repository.getPage(page);
    } finally {
      final remaining = (_pageReads[page] ?? 1) - 1;
      if (remaining == 0) {
        _pageReads.remove(page);
      } else {
        _pageReads[page] = remaining;
      }
      if (remaining == 0 &&
          !_favoriteRefreshRunning &&
          _favoriteRefreshAgain &&
          _dirtyFavoritePage == page &&
          _favoriteCanRefresh?.call() == true &&
          !isClosed) {
        _favoriteRefreshAgain = false;
        add(CatalogFavoriteRefreshRequested(canStart: _favoriteCanRefresh));
      }
    }
  }
}
