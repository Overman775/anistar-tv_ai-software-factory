import 'dart:async';

import 'package:anistar/anistar.dart';
import 'package:anistar/html.dart';
import 'package:dio/dio.dart';
import 'package:flutter_test/flutter_test.dart';

import '../../mocks/anistar/anistar_fixtures.dart';
import '../../mocks/anistar/test_anistar_client.dart';
import '../../mocks/networking/html_fixture_adapter.dart';
import '../../mocks/storage/memory_secure_storage.dart';

String _field(AnistarCatalogSort sort) => switch (sort.criterion) {
  AnistarSortCriterion.date => 'date',
  AnistarSortCriterion.rating => 'rating',
  AnistarSortCriterion.views => 'news_read',
  AnistarSortCriterion.comments => 'comm_num',
  AnistarSortCriterion.title => 'title',
};

String _html(AnistarCatalogSort sort) =>
    '''
<form id="news_set_sort"><a class="sort-actv" onclick="dle_change_sort('${_field(sort)}','${sort.ascending ? 'desc' : 'asc'}'); return false;">sort</a>
<input name="dlenewssortby" value="date"><input name="dledirection" value="DESC"></form>
$catalogHtml
''';

void main() {
  for (final criterion in AnistarSortCriterion.values) {
    for (final ascending in [false, true]) {
      test('GET ${criterion.name} ascending=$ascending keeps order through category and encoded pagination', () async {
        final sort = AnistarCatalogSort(criterion, ascending: ascending);
        final dio = Dio(BaseOptions(baseUrl: 'https://v30.astar.bz/'));
        addTearDown(() => dio.close(force: true));
        for (final path in [
          '/comedy/',
          '/filter/janrs/%EA%EE%EC%E5%E4%E8%FF/',
          '/filter/year/2023/',
          '/filter/director/%C8%F1%E8%F5%E8%F0%E0+%D1%E8%ED%E4%E7%E8/',
          '/filter/author/%f1%e8%ed%ee%f5%e0%f0%e0+%f2%e8%fd/',
        ]) {
          final html = _html(sort);
          final adapter = HtmlFixtureAdapter({Uri.parse(path).path: html, Uri.parse('${path}page/2/').path: html});
          dio.httpClientAdapter = adapter;
          final source = createTestAnistarClient(dio);
          await source.catalog(1, filterPath: path, sort: sort);
          await source.catalog(2, filterPath: path, sort: sort);
          expect(adapter.requests.map((request) => request.path), [path.substring(1), '${path.substring(1)}page/2/']);
          expect(adapter.requests.map((request) => request.uri.path), [
            Uri.parse(path).path,
            Uri.parse('${path}page/2/').path,
          ]);
          final suffix = path.startsWith('/filter/') ? 'xfsearch' : 'cat';
          for (final request in adapter.requests) {
            expect(request.method, 'GET');
            expect(request.uri.query, isEmpty);
            expect(
              request.headers['Cookie'],
              'dle_sort_$suffix=${_field(sort)}; '
              'dle_direction_$suffix=${ascending ? 'asc' : 'desc'}; dle_no_cache=1',
            );
          }
        }
      });
    }
  }

  test('scoped cookies preserve auth, replace old ordering, and never change the shared jar', () async {
    final origin = Uri.parse('https://v30.astar.bz/');
    final session = AnistarSession(origin, MemorySecureStorage());
    addTearDown(session.close);
    await session.saveCookies(origin, [
      'dle_user_id=42; Path=/',
      'dle_sort_cat=rating; Path=/',
      'dle_direction_cat=desc; Path=/',
    ], 0);
    // Read before and after the request to detect mutation.
    final before = await session.cookieHeader(origin);
    const sort = AnistarCatalogSort(AnistarSortCriterion.title, ascending: true);
    final dio = Dio(BaseOptions(baseUrl: origin.toString()));
    addTearDown(() => dio.close(force: true));
    dio.interceptors.add(AnistarSessionInterceptor(session));
    final adapter = HtmlFixtureAdapter(
      {'/comedy/': _html(sort), '/anime/': catalogHtml},
      responseHeaders: {
        'set-cookie': ['dle_sort_cat=title; Path=/', 'dle_direction_cat=asc; Path=/', 'dle_no_cache=1; Path=/'],
      },
    );
    dio.httpClientAdapter = adapter;
    final client = createTestAnistarClient(dio, session: session);
    await client.catalog(1, filterPath: '/comedy/', sort: sort);
    final sent = adapter.requests.single.headers['Cookie'] as String;
    expect(sent, contains('dle_user_id=42'));
    expect(sent, contains('dle_sort_cat=title'));
    expect(sent, isNot(contains('dle_sort_cat=rating')));
    expect(await session.cookieHeader(origin), before);
    await client.catalog(1);
    expect(adapter.requests.last.headers['Cookie'], before);
  });

  for (final path in [
    '/filter/year/2023/',
    '/filter/director/%C8%F1%E8%F5%E8%F0%E0+%D1%E8%ED%E4%E7%E8/',
    '/filter/author/%f1%e8%ed%ee%f5%e0%f0%e0+%f2%e8%fd/',
  ]) {
    test('xfsearch $path rejects unconfirmed order without issuing a fallback request', () async {
      final dio = Dio(BaseOptions(baseUrl: 'https://v30.astar.bz/'));
      addTearDown(() => dio.close(force: true));
      const sort = AnistarCatalogSort(AnistarSortCriterion.title, ascending: true);
      for (final html in [
        catalogHtml,
        _html(const AnistarCatalogSort(AnistarSortCriterion.date)),
        _html(const AnistarCatalogSort(AnistarSortCriterion.title)),
      ]) {
        final adapter = HtmlFixtureAdapter({Uri.parse(path).path: html});
        dio.httpClientAdapter = adapter;
        await expectLater(
          createTestAnistarClient(dio).catalog(1, filterPath: path, sort: sort),
          throwsA(isA<AnistarClientException>()),
        );
        expect(adapter.requests, hasLength(1));
      }
    });

    test('xfsearch $path keeps account cookies and ignores an old generation response', () async {
      final origin = Uri.parse('https://v30.astar.bz/');
      final session = AnistarSession(origin, MemorySecureStorage());
      addTearDown(session.close);
      await session.initialize();
      final initialGeneration = session.generation;
      await session.saveCookies(origin, [
        'dle_user_id=42; Path=/',
        'dle_sort_xfsearch=rating; Path=/',
      ], initialGeneration);
      final firstGeneration = session.generation;
      await session.authenticate('first', firstGeneration);
      final gate = Completer<void>();
      final arrived = Completer<void>();
      final dio = Dio(BaseOptions(baseUrl: origin.toString()));
      addTearDown(() => dio.close(force: true));
      dio.interceptors.add(AnistarSessionInterceptor(session));
      dio.interceptors.add(
        InterceptorsWrapper(
          onRequest: (options, handler) {
            if (options.uri.path == Uri.parse(path).path) {
              arrived.complete();
              unawaited(gate.future.then((_) => handler.next(options)));
            } else {
              handler.next(options);
            }
          },
        ),
      );
      const sort = AnistarCatalogSort(AnistarSortCriterion.title, ascending: true);
      final adapter = HtmlFixtureAdapter(
        {Uri.parse(path).path: _html(sort), '/anime/': catalogHtml},
        responseHeaders: {
          'set-cookie': ['dle_user_id=42; Path=/', 'dle_sort_xfsearch=title; Path=/'],
        },
      );
      dio.httpClientAdapter = adapter;
      final client = createTestAnistarClient(dio, session: session);
      final pending = client.catalog(1, filterPath: path, sort: sort);
      final earlyFailure = Completer<void>();
      var completedBeforeSwitch = false;
      unawaited(
        pending.then<void>(
          (_) {
            completedBeforeSwitch = true;
            if (!arrived.isCompleted) earlyFailure.completeError(TestFailure('Request finished before the barrier'));
          },
          onError: (Object error, StackTrace stack) {
            completedBeforeSwitch = true;
            if (!arrived.isCompleted)
              earlyFailure.completeError(TestFailure('Request failed before the barrier: $error'), stack);
          },
        ),
      );
      await Future.any([arrived.future, earlyFailure.future]).timeout(const Duration(seconds: 3));
      expect(completedBeforeSwitch, isFalse);
      final oldAccess = session.accessGeneration;
      await session.clear();
      final nextGeneration = session.generation;
      await session.saveCookies(origin, ['dle_user_id=99; Path=/'], nextGeneration);
      await session.authenticate('second', nextGeneration);
      expect(session.accessGeneration, isNot(oldAccess));
      gate.complete();
      await expectLater(pending, throwsA(isA<AnistarClientException>()));
      final header = await session.cookieHeader(origin);
      expect(session.account, 'second');
      expect(header, contains('dle_user_id=99'));
      expect(header, isNot(contains('dle_user_id=42')));
      expect(header, isNot(contains('dle_sort_xfsearch')));
      final sent = adapter.requests.single.headers['Cookie'];
      expect(sent, contains('dle_sort_xfsearch=title'));
      expect(sent, isNot(contains('dle_sort_cat=')));
    });
  }

  test('overlapping category and encoded filters isolate sort cookies and preserve the session jar', () async {
    final origin = Uri.parse('https://v30.astar.bz/');
    final session = AnistarSession(origin, MemorySecureStorage());
    addTearDown(session.close);
    await session.initialize();
    final generation = session.generation;
    await session.saveCookies(origin, ['dle_user_id=42; Path=/'], generation);
    await session.authenticate('first', generation);
    final before = await session.cookieHeader(origin);
    const category = '/comedy/';
    const filter = '/filter/janrs/%EA%EE%EC%E5%E4%E8%FF/';
    const catSort = AnistarCatalogSort(AnistarSortCriterion.title, ascending: true);
    const filterSort = AnistarCatalogSort(AnistarSortCriterion.rating);
    final bothArrived = Completer<void>();
    final release = Completer<void>();
    var arrivals = 0;
    final dio = Dio(BaseOptions(baseUrl: origin.toString()));
    addTearDown(() => dio.close(force: true));
    dio.interceptors.add(AnistarSessionInterceptor(session));
    dio.interceptors.add(
      InterceptorsWrapper(
        onRequest: (options, handler) {
          arrivals++;
          if (arrivals == 2) bothArrived.complete();
          unawaited(release.future.then((_) => handler.next(options)));
        },
      ),
    );
    final adapter = HtmlFixtureAdapter({category: _html(catSort), Uri.parse(filter).path: _html(filterSort)});
    dio.httpClientAdapter = adapter;
    final client = createTestAnistarClient(dio, session: session);
    final categoryRequest = client.catalog(1, filterPath: category, sort: catSort);
    final filterRequest = client.catalog(1, filterPath: filter, sort: filterSort);
    final premature = Completer<void>();
    void watchEarly(Future<AnistarCatalogPageDto> request) {
      unawaited(
        request.then<void>(
          (_) {
            if (!bothArrived.isCompleted && !premature.isCompleted) {
              premature.completeError(TestFailure('Request completed before both requests reached the barrier'));
            }
          },
          onError: (Object error, StackTrace stack) {
            if (!bothArrived.isCompleted && !premature.isCompleted) {
              premature.completeError(
                TestFailure('Request failed before both requests reached the barrier: $error'),
                stack,
              );
            }
          },
        ),
      );
    }

    watchEarly(categoryRequest);
    watchEarly(filterRequest);
    await Future.any([bothArrived.future, premature.future]).timeout(const Duration(seconds: 3));
    expect(adapter.requests, isEmpty);
    release.complete();
    await Future.wait([categoryRequest, filterRequest]);
    expect(adapter.requests, hasLength(2));
    final cat = adapter.requests.singleWhere((request) => request.uri.path == category).headers['Cookie'] as String;
    final filtered = adapter.requests.singleWhere((request) => request.uri.path == Uri.parse(filter).path);
    expect(filtered.path, filter.substring(1));
    final xf = filtered.headers['Cookie'] as String;
    expect(cat, contains('dle_sort_cat=title'));
    expect(cat, contains('dle_direction_cat=asc'));
    expect(cat, isNot(contains('dle_sort_xfsearch')));
    expect(xf, contains('dle_sort_xfsearch=rating'));
    expect(xf, contains('dle_direction_xfsearch=desc'));
    expect(xf, isNot(contains('dle_sort_cat')));
    expect(cat, contains('dle_user_id=42'));
    expect(xf, contains('dle_user_id=42'));
    expect(await session.cookieHeader(origin), before);
  });

  test('unchanged indicator, changed direction and absent sort form are errors, never fallback results', () async {
    final dio = Dio(BaseOptions(baseUrl: 'https://v30.astar.bz/'));
    addTearDown(() => dio.close(force: true));
    const requested = AnistarCatalogSort(AnistarSortCriterion.title, ascending: true);
    for (final html in [
      catalogHtml,
      _html(const AnistarCatalogSort(AnistarSortCriterion.date)),
      _html(const AnistarCatalogSort(AnistarSortCriterion.title)),
    ]) {
      dio.httpClientAdapter = HtmlFixtureAdapter({'/comedy/': html});
      await expectLater(
        createTestAnistarClient(dio).catalog(1, filterPath: '/comedy/', sort: requested),
        throwsA(isA<AnistarClientException>()),
      );
    }
  });
}
