// Each request/assertion observes state after a distinct site mutation.

import 'dart:async';

import 'package:anistar/anistar.dart';
import 'package:anistar/html.dart';
import 'package:app_logging/app_logging.dart';
import 'package:dio/dio.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:networking/networking.dart';

import '../../mocks/anistar/test_anistar_client.dart';
import '../../mocks/anistar/watched_fixture_adapter.dart';
import '../../mocks/storage/memory_secure_storage.dart';

void main() {
  late WatchedFixtureAdapter adapter;
  late AnistarClient source;
  setUp(() {
    adapter = WatchedFixtureAdapter();
    final dio = DioClient.create(
      config: NetworkConfig(baseUri: Uri.parse('https://v30.astar.bz/')),
      logger: AppLogger.logger,
    )..httpClientAdapter = adapter;
    source = createTestAnistarClient(dio);
    addTearDown(() => dio.close(force: true));
  });

  test('marks using the selected media ID and confirms fresh site history; already viewed does not write', () async {
    final key =
        (await source.episodes(10938)).singleWhere((episode) => episode.number == 2).key ??
        fail('Fixture episode has no key');
    adapter.requests.clear();
    expect(await source.markWatched(animeId: 10938, episodeKey: key), {key});
    expect(adapter.requests.where((request) => request.uri.path == '/test/player2/videoas_p2p_new.php'), hasLength(2));
    final writes = adapter.requests.where((request) => request.uri.path == '/engine/ajax/ns.php').toList();
    expect(writes, hasLength(1));
    expect(writes.single.queryParameters, {'vid': 'media-2'});
    expect(writes.single.headers['Referer'], 'https://v30.astar.bz/test/player2/videoas_p2p_new.php?id=10938');
    expect(await source.watchedEpisodes(10938), {key});
    adapter.requests.clear();
    await source.markWatched(animeId: 10938, episodeKey: key);
    expect(adapter.requests.where((request) => request.uri.path == '/engine/ajax/ns.php'), isEmpty);
    expect(adapter.requests.where((request) => request.uri.path == '/test/player2/videoas_p2p_new.php'), hasLength(1));
  });

  test('HTTP 200 without persisted viewing is a failure, missing series or media ID never writes', () async {
    final key =
        (await source.episodes(10938)).singleWhere((episode) => episode.number == 1).key ??
        fail('Fixture episode has no key');
    adapter.persist = false;
    await expectLater(source.markWatched(animeId: 10938, episodeKey: key), throwsA(isA<AnistarClientException>()));
    adapter.requests.clear();
    final missing = AnistarEpisodeKey.parse('v1m_${List.filled(64, 'a').join()}') ?? fail('Invalid fixture key');
    await expectLater(source.markWatched(animeId: 10938, episodeKey: missing), throwsA(isA<AnistarClientException>()));
    adapter.missingMediaId = true;
    // A separate malformed media ID must also fail before mutation.
    final labelKey =
        (await source.episodes(10938)).singleWhere((episode) => episode.number == 1).key ??
        fail('Fixture episode has no key');
    await expectLater(source.markWatched(animeId: 10938, episodeKey: labelKey), throwsA(isA<AnistarClientException>()));
    expect(adapter.requests.where((request) => request.uri.path == '/engine/ajax/ns.php'), isEmpty);
  });

  test('failed mutating GET has no automatic retries', () async {
    final key =
        (await source.episodes(10938)).singleWhere((episode) => episode.number == 1).key ??
        fail('Fixture episode has no key');
    adapter.mutationStatus = 503;
    await expectLater(
      source.markWatched(animeId: 10938, episodeKey: key),
      throwsA(
        isA<AnistarClientException>().having((error) => error.category, 'category', AnistarClientErrorCategory.server),
      ),
    );
    expect(adapter.requests.where((request) => request.uri.path == '/engine/ajax/ns.php'), hasLength(1));
    expect(adapter.watched, isEmpty);
  });

  for (final stage in ['after-read', 'before-mutation', 'after-mutation']) {
    test('access change at $stage blocks stale mark and confirmation', () async {
      final firstOrigin = Uri.parse('https://v30.astar.bz/');
      final session = AnistarSession(firstOrigin, MemorySecureStorage());
      addTearDown(session.close);
      await session.initialize();
      final firstGeneration = session.generation;
      await session.saveCookies(firstOrigin, ['dle_user_id=42; Path=/'], firstGeneration);
      await session.authenticate('first', firstGeneration);
      final local = WatchedFixtureAdapter();
      final dio = DioClient.create(
        config: NetworkConfig(baseUri: firstOrigin),
        logger: AppLogger.logger,
      )..httpClientAdapter = local;
      addTearDown(() => dio.close(force: true));
      final reached = Completer<void>();
      final gate = Completer<void>();
      var armed = false;
      dio.interceptors.add(
        InterceptorsWrapper(
          onRequest: (options, handler) {
            if (armed &&
                stage == 'before-mutation' &&
                options.uri.path == '/engine/ajax/ns.php' &&
                !reached.isCompleted) {
              reached.complete();
              unawaited(gate.future.then((_) => handler.next(options)));
            } else {
              handler.next(options);
            }
          },
          onResponse: (response, handler) {
            final path = response.requestOptions.uri.path;
            final stop =
                stage == 'after-read' && path == '/test/player2/videoas_p2p_new.php' ||
                stage == 'after-mutation' && path == '/engine/ajax/ns.php';
            if (armed && stop && !reached.isCompleted) {
              reached.complete();
              unawaited(gate.future.then((_) => handler.next(response)));
            } else {
              handler.next(response);
            }
          },
        ),
      );
      dio.interceptors.add(AnistarSessionInterceptor(session));
      final client = createTestAnistarClient(dio, session: session);
      final key =
          (await client.episodes(10938)).singleWhere((item) => item.number == 1).key ??
          fail('Fixture episode has no key');
      local.requests.clear();
      armed = true;
      final pending = client.markWatched(animeId: 10938, episodeKey: key);
      final failure = expectLater(pending, throwsA(isA<AnistarClientException>()));
      await reached.future;
      await session.clear();
      final secondGeneration = session.generation;
      await session.saveCookies(firstOrigin, ['dle_user_id=99; Path=/'], secondGeneration);
      await session.authenticate('second', secondGeneration);
      gate.complete();
      await failure;
      expect(
        local.requests.where((request) => request.uri.path == '/engine/ajax/ns.php'),
        hasLength(stage == 'after-mutation' ? 1 : 0),
      );
      expect(local.requests.where((request) => request.uri.path == '/test/player2/videoas_p2p_new.php'), hasLength(1));
      for (final request in local.requests) {
        expect(request.headers['Cookie'], isNot(contains('dle_user_id=99')));
      }
    });
  }
}
