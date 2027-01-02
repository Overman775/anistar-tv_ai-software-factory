import 'dart:async';

import 'package:anistar_tv/packages/features/catalog/domain/models/anime_page.dart';
import 'package:anistar_tv/packages/features/catalog/domain/models/anime_summary.dart';
import 'package:anistar_tv/packages/features/catalog/presentation/bloc/catalog_bloc.dart';
import 'package:anistar_tv/packages/features/catalog/presentation/bloc/catalog_event.dart';
import 'package:anistar_tv/packages/features/catalog/presentation/bloc/catalog_state.dart';
import 'package:app_logging/app_logging.dart';
import 'package:core/data.dart';
import 'package:flutter_test/flutter_test.dart';

import '../../../../../mocks/features/catalog/fake_catalog_repository.dart';
import '../../../../../mocks/features/catalog/fake_catalog_screen_repository.dart';

void main() {
  test('hidden favorite removal preserves earlier pages and reloads only the affected page on return', () async {
    final requests = <int>[];
    var visible = false;
    var changed = false;
    final bloc = CatalogBloc(
      logger: Logger(level: Level.off),
      repository: FakeCatalogScreenRepository(
        load: (page) async {
          requests.add(page);
          final id = changed && page == 2 ? 9 : page;
          return Result.success(_page(id: id, page: page, hasNext: page < 3));
        },
      ),
    );
    addTearDown(bloc.close);
    bloc.add(const CatalogStarted());
    await _flushEvents();
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    expect(requests, [1, 2, 3]);
    changed = true;
    bloc.add(CatalogFavoriteChanged(animeId: 2, favorite: false, canStart: () => visible));
    await _flushEvents();
    expect(bloc.state.items.map((item) => item.id), [1, 3]);
    expect(requests, [1, 2, 3]);
    visible = true;
    bloc.add(CatalogFavoriteRefreshRequested(canStart: () => visible));
    await _flushEvents();
    expect(requests, [1, 2, 3, 2]);
    expect(bloc.state.items.map((item) => item.id), [1, 9]);
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    expect(requests, [1, 2, 3, 2, 3]);
    expect(bloc.state.items.map((item) => item.id), [1, 9, 3]);
  });

  test('confirmed addition to empty favorites waits for the first page rather than guessing its position', () async {
    final pending = Completer<Result<AnimePage, Failure>>();
    final requests = <int>[];
    final bloc = CatalogBloc(
      logger: Logger(level: Level.off),
      repository: FakeCatalogScreenRepository(
        load: (page) async {
          requests.add(page);
          if (requests.length > 1) return pending.future;
          return Result.success(AnimePage(items: const [], page: 1, hasNext: false));
        },
      ),
    );
    addTearDown(bloc.close);
    bloc.add(const CatalogStarted());
    await _flushEvents();
    bloc.add(CatalogFavoriteChanged(animeId: 7, favorite: true, canStart: () => true));
    await _flushEvents();
    expect(bloc.state.items, isEmpty);
    expect(requests, [1, 1]);
    pending.complete(Result.success(_page(id: 7, page: 1, hasNext: false)));
    await _flushEvents();
    expect(bloc.state.items.map((item) => item.id), [7]);
  });

  test('failed favorite refresh keeps confirmed removal and requires explicit same-page retry', () async {
    var calls = 0;
    final bloc = CatalogBloc(
      logger: Logger(level: Level.off),
      repository: FakeCatalogScreenRepository(
        load: (page) async {
          calls++;
          if (calls == 2) return const Result.failure(UnknownFailure());
          return Result.success(_page(id: 1, page: page, hasNext: false));
        },
      ),
    );
    addTearDown(bloc.close);
    bloc.add(const CatalogStarted());
    await _flushEvents();
    bloc.add(CatalogFavoriteChanged(animeId: 1, favorite: false, canStart: () => true));
    await _flushEvents();
    expect(bloc.state, isA<CatalogFailure>());
    expect((bloc.state as CatalogFailure).isFavoriteRefreshFailure, isTrue);
    expect(bloc.state.items, isEmpty);
    expect(calls, 2);
    bloc.add(CatalogFavoriteRefreshRequested(canStart: () => true, retry: true));
    await _flushEvents();
    expect(calls, 3);
    expect(bloc.state.items, isEmpty);
  });
  test('duplicate visibility events do not retry a failed in-flight favorite refresh', () async {
    final pending = Completer<Result<AnimePage, Failure>>();
    final requests = <int>[];
    final bloc = CatalogBloc(
      logger: Logger(level: Level.off),
      repository: FakeCatalogScreenRepository(
        load: (page) async {
          requests.add(page);
          if (requests.length == 2) return pending.future;
          return Result.success(_page(id: 2, page: page, hasNext: false));
        },
      ),
    );
    addTearDown(bloc.close);
    bloc.add(const CatalogStarted());
    await _flushEvents();
    bloc.add(CatalogFavoriteChanged(animeId: 1, favorite: false, canStart: () => true));
    await _flushEvents();
    bloc
      ..add(CatalogFavoriteRefreshRequested(canStart: () => true))
      ..add(CatalogFavoriteRefreshRequested(canStart: () => true));
    await _flushEvents();
    expect(requests, [1, 1]);
    pending.complete(const Result.failure(UnknownFailure()));
    await _flushEvents();
    expect(requests, [1, 1]);
    expect((bloc.state as CatalogFailure).isFavoriteRefreshFailure, isTrue);
    bloc.add(CatalogFavoriteRefreshRequested(canStart: () => true));
    await _flushEvents();
    expect(requests, [1, 1]);
    bloc.add(CatalogFavoriteRefreshRequested(canStart: () => true, retry: true));
    await _flushEvents();
    expect(requests, [1, 1, 1]);
  });

  test('manual pull waits for a newer favorite revision after an older first-page read', () async {
    final oldRead = Completer<Result<AnimePage, Failure>>();
    final currentRead = Completer<Result<AnimePage, Failure>>();
    final manualDone = Completer<void>();
    final requests = <int>[];
    final bloc = CatalogBloc(
      logger: Logger(level: Level.off),
      repository: FakeCatalogScreenRepository(
        load: (page) async {
          requests.add(page);
          if (requests.length == 2) return oldRead.future;
          if (requests.length == 3) return currentRead.future;
          return Result.success(_page(id: 1, page: page, hasNext: false));
        },
      ),
    );
    addTearDown(bloc.close);
    bloc.add(const CatalogStarted());
    await _flushEvents();
    bloc.add(CatalogFavoriteChanged(animeId: 1, favorite: false, canStart: () => true));
    await _flushEvents();
    bloc.add(CatalogStarted(preserveContent: true, completion: manualDone));
    await _flushEvents();
    bloc.add(CatalogFavoriteChanged(animeId: 2, favorite: true, canStart: () => true));
    await _flushEvents();
    expect(requests, [1, 1]);
    expect(manualDone.isCompleted, isFalse);
    oldRead.complete(Result.success(_page(id: 1, page: 1, hasNext: false)));
    await _flushEvents();
    expect(requests, [1, 1, 1]);
    expect(manualDone.isCompleted, isFalse);
    currentRead.complete(Result.success(_page(id: 2, page: 1, hasNext: false)));
    await _flushEvents();
    expect(manualDone.isCompleted, isTrue);
    expect(bloc.state.items.map((item) => item.id), [2]);
    expect(requests, [1, 1, 1]);
  });

  test('section refresh reloads the loaded page window atomically; manual pull still resets to page one', () async {
    var sectionRefresh = false;
    final requests = <int>[];
    final secondPage = Completer<Result<AnimePage, Failure>>();
    AnimePage pageFor(int page) => AnimePage(
      items: [
        if (sectionRefresh && page == 2) const AnimeSummary(id: 1, slug: '1-anime', title: 'Аниме 1', isFavorite: true),
        AnimeSummary(id: page, slug: '$page-anime', title: 'Аниме $page', isFavorite: sectionRefresh),
      ],
      page: page,
      hasNext: true,
    );
    final bloc = CatalogBloc(
      logger: Logger(level: Level.off),
      repository: FakeCatalogScreenRepository(
        load: (page) {
          requests.add(page);
          if (sectionRefresh && page == 2 && !secondPage.isCompleted) {
            return secondPage.future;
          }

          return Future.value(Result.success(pageFor(page)));
        },
      ),
    );
    addTearDown(bloc.close);
    bloc.add(const CatalogStarted());
    await _flushEvents();
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    sectionRefresh = true;
    bloc.add(const CatalogStarted(preserveContent: true, preservePages: true));
    await _flushEvents();
    final pending = bloc.state;
    expect(pending, isA<CatalogRefreshing>());
    expect(pending.items.every((item) => item.isFavorite == false), isTrue);
    expect(requests, [1, 2, 1, 2]);
    secondPage.complete(Result.success(pageFor(2)));
    await _flushEvents();
    final confirmed = bloc.state;
    expect(confirmed.items.map((item) => item.id), [1, 2]);
    expect(confirmed.items.every((item) => item.isFavorite == true), isTrue);
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    final more = bloc.state;
    expect(more.items.map((item) => item.id), [1, 2, 3]);
    expect(requests.last, 3);
    bloc.add(const CatalogStarted(preserveContent: true));
    await _flushEvents();
    expect(bloc.state.items.map((item) => item.id), [1]);
    expect(requests, [1, 2, 1, 2, 3, 1]);
  });

  test('failed second page section refresh keeps the entire previous list and pagination cursor', () async {
    var refreshing = false;
    final requests = <int>[];
    final bloc = CatalogBloc(
      logger: Logger(level: Level.off),
      repository: FakeCatalogScreenRepository(
        load: (page) async {
          requests.add(page);
          if (refreshing && page == 2) {
            return const Result.failure(UnknownFailure());
          }

          return Result.success(_page(id: refreshing ? page + 100 : page, page: page, hasNext: true));
        },
      ),
    );
    addTearDown(bloc.close);
    bloc.add(const CatalogStarted());
    await _flushEvents();
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    refreshing = true;
    bloc.add(const CatalogStarted(preserveContent: true, preservePages: true));
    await _flushEvents();
    final failure = bloc.state;
    expect(failure, isA<CatalogFailure>());
    expect(failure.items.map((item) => item.id), [1, 2]);
    expect(failure.hasMore, isTrue);
    refreshing = false;
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    expect(bloc.state.items.map((item) => item.id), [1, 2, 3]);
    expect(requests, [1, 2, 1, 2, 3]);
  });

  test('replacing a pending section refresh prevents its late first page from starting the old continuation', () async {
    final pending = Completer<Result<AnimePage, Failure>>();
    final oldRequests = <int>[];
    var refreshing = false;
    final old = FakeCatalogScreenRepository(
      load: (page) {
        oldRequests.add(page);

        return refreshing ? pending.future : Future.value(Result.success(_page(id: page, page: page, hasNext: true)));
      },
    );
    final bloc = CatalogBloc(
      logger: Logger(level: Level.off),
      repository: old,
    );
    addTearDown(bloc.close);
    bloc.add(const CatalogStarted());
    await _flushEvents();
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    refreshing = true;
    bloc.add(const CatalogStarted(preserveContent: true, preservePages: true));
    await _flushEvents();
    final newer = FakeCatalogScreenRepository(
      load: (_) async => Result.success(_page(id: 10, page: 1, hasNext: false)),
    );
    bloc.add(CatalogStarted(repository: newer));
    await _flushEvents();
    pending.complete(Result.success(_page(id: 100, page: 1, hasNext: true)));
    await _flushEvents();
    expect(bloc.state.items.single.id, 10);
    expect(oldRequests, [1, 2, 1]);
  });

  test('replacement captures source and generation while late old pages and first pages are ignored', () async {
    final oldMore = Completer<Result<AnimePage, Failure>>();
    final intermediate = Completer<Result<AnimePage, Failure>>();
    final oldRequests = <int>[];
    final latestRequests = <int>[];
    final old = FakeCatalogScreenRepository(
      load: (page) {
        oldRequests.add(page);

        return page == 1 ? Future.value(Result.success(_page(id: 1, page: 1, hasNext: true))) : oldMore.future;
      },
    );
    final middle = FakeCatalogScreenRepository(load: (_) => intermediate.future);
    final latest = FakeCatalogScreenRepository(
      load: (page) {
        latestRequests.add(page);

        return Future.value(Result.success(_page(id: page + 10, page: page, hasNext: true)));
      },
    );
    final bloc = CatalogBloc(
      repository: old,
      logger: Logger(level: Level.off),
    );
    addTearDown(bloc.close);
    bloc.add(const CatalogStarted());
    await _flushEvents();
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    bloc.add(CatalogStarted(repository: middle, preserveContent: true));
    await _flushEvents();
    expect(bloc.state.items, isEmpty);
    bloc.add(CatalogStarted(repository: latest));
    await _flushEvents();
    oldMore.complete(Result.success(_page(id: 2, page: 2, hasNext: true)));
    intermediate.complete(Result.success(_page(id: 3, page: 1, hasNext: true)));
    await _flushEvents();
    final firstLatest = bloc.state;
    expect(firstLatest.items.map((item) => item.id), [11]);
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    final secondLatest = bloc.state;
    expect(secondLatest.items.map((item) => item.id), [11, 12]);
    expect(oldRequests, [1, 2]);
    expect(latestRequests, [1, 2]);
  });

  test('failed pull keeps the loaded pages and next page number, without duplicate refreshes', () async {
    final refresh = Completer<Result<AnimePage, Failure>>();
    final requests = <int>[];
    final bloc = CatalogBloc(
      logger: Logger(),
      repository: FakeCatalogScreenRepository(
        load: (number) {
          requests.add(number);
          if (number == 1 && requests.length > 1) {
            return refresh.future;
          }

          return Future.value(Result.success(_page(id: number, page: number, hasNext: true)));
        },
      ),
    );
    addTearDown(bloc.close);
    bloc.add(const CatalogStarted());
    await _flushEvents();
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    bloc.add(const CatalogStarted(preserveContent: true));
    await _flushEvents();
    final refreshingState = bloc.state;
    expect(refreshingState, isA<CatalogRefreshing>());
    expect(refreshingState.items.map((item) => item.id), [1, 2]);
    bloc
      ..add(const CatalogStarted(preserveContent: true))
      ..add(const CatalogMoreRequested());
    await _flushEvents();
    expect(requests, [1, 2, 1]);
    refresh.complete(const Result.failure(UnknownFailure()));
    await _flushEvents();
    final failureState = bloc.state;
    expect(failureState, isA<CatalogFailure>());
    expect(failureState.items.map((item) => item.id), [1, 2]);
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    expect(requests.last, 3);
    final finalState = bloc.state;
    expect(finalState.items.map((item) => item.id), [1, 2, 3]);
  });

  test('loads the first page and appends the next one', () async {
    final repository = FakeCatalogRepository();
    final bloc = CatalogBloc(repository: repository, logger: Logger());
    final stream = bloc.stream;
    const readyState = TypeMatcher<CatalogReady>();
    final firstPage = readyState.having((state) => state.items.length, 'items', 1);
    final loadingMore = readyState.having((state) => state.isLoadingMore, 'loading more', isTrue);
    final secondPage = readyState
        .having((state) => state.items.length, 'items', 2)
        .having((state) => state.hasMore, 'has more', isFalse);
    addTearDown(bloc.close);

    bloc.add(const CatalogStarted());
    await expectLater(stream, emitsInOrder([isA<CatalogLoading>(), firstPage]));

    bloc.add(const CatalogMoreRequested());
    await expectLater(stream, emitsInOrder([loadingMore, secondPage]));
  });

  test('discards an outdated pagination result after catalog refresh', () async {
    final repository = ControlledCatalogRepository();
    final bloc = CatalogBloc(repository: repository, logger: Logger());
    final states = <CatalogState>[];
    final subscription = bloc.stream.listen(states.add);
    addTearDown(() async {
      await subscription.cancel();
      await bloc.close();
    });

    bloc.add(const CatalogStarted());
    await _flushEvents();
    bloc.add(const CatalogMoreRequested());
    await _flushEvents();
    bloc.add(const CatalogStarted());
    await _flushEvents();
    repository.pagination.complete(_page(id: 2, page: 2, hasNext: false));
    await _flushEvents();

    final lastState = states.last as CatalogReady;
    expect(lastState.items.map((item) => item.id), [101]);
    expect(states.whereType<CatalogReady>().any((state) => state.items.length > 1), isFalse);
  });
}

Future<void> _flushEvents() => Future<void>.delayed(const Duration(milliseconds: 10));

AnimePage _page({required int id, required int page, required bool hasNext}) => AnimePage(
  items: [
    AnimeSummary(id: id, slug: '$id-anime', title: 'Аниме $id', posterUri: Uri.parse('https://images.test/$id.jpg')),
  ],
  page: page,
  hasNext: hasNext,
);
