import 'package:anistar_tv/packages/features/player/data/repositories/anistar_playback_repository.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_failure.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_quality.dart';
import 'package:dio/dio.dart';
import 'package:flutter_test/flutter_test.dart';

import '../../../../../mocks/anistar/anistar_fixtures.dart';
import '../../../../../mocks/anistar/test_anistar_client.dart';
import '../../../../../mocks/networking/html_fixture_adapter.dart';

void main() {
  test('opaque key selects its own fractional source and metadata', () async {
    const source = """
var playlst=[
      {media_id:'a',title:'1004',files:[{title:'720',file:'https://cdn.test/a'}]},
      {media_id:'b',title:'1004.5',image:'/b.jpg',viewing:true,files:[{title:'720',file:'https://cdn.test/b'}]},
      {media_id:'c',title:'1005',files:[{title:'720',file:'https://cdn.test/c'}]}];""";
    final dio = Dio(BaseOptions(baseUrl: 'https://v30.astar.bz/'))
      ..httpClientAdapter = HtmlFixtureAdapter({'/test/player2/videoas_p2p_new.php': source});
    addTearDown(() => dio.close(force: true));
    final client = createTestAnistarClient(dio);
    final fractional = (await client.episodes(1)).singleWhere((e) => e.title == '1004.5');
    final fractionalKey = fractional.key ?? fail('Fractional episode has no key');
    final result = await AnistarPlaybackRepository(
      client,
      null,
      () => true,
    ).createSession(animeId: 1, episodeKey: fractionalKey.value);
    final session = result.when(failure: (failure) => fail(failure.message), success: (value) => value);
    expect(session.manifestUri, Uri.parse('https://cdn.test/b'));
    expect(session.selectedEpisodeKey, fractionalKey.value);
    expect(session.episodes[1].key, fractionalKey.value);
    expect(session.episodes[1].previewUri, Uri.parse('https://v30.astar.bz/b.jpg'));
    expect(session.episodes[1].isWatched, isTrue);
    expect(session.previousByKey(fractionalKey.value)?.title, '1004');
    expect(session.nextByKey(fractionalKey.value)?.title, '1005');
  });

  test('an out-of-range optional expiry does not discard a playable signed URL', () async {
    final source = playerHtml.replaceAll('end=1893456000', 'end=9999999999999999999999999');
    final dio = Dio(BaseOptions(baseUrl: 'https://v30.astar.bz/'))
      ..httpClientAdapter = HtmlFixtureAdapter({'/test/player2/videoas_p2p_new.php': source});
    addTearDown(() => dio.close(force: true));
    final result = await AnistarPlaybackRepository(
      createTestAnistarClient(dio),
      null,
      () => true,
    ).createSession(animeId: 10938, episodeNumber: 1);
    expect(result.isSuccess, isTrue);
    expect(result.successOrNull?.expiresAt, isNull);
    expect(result.successOrNull?.manifestUri.toString(), contains('end=9999999999999999999999999'));
  });

  test('signed 720 HLS and Referer remain intact; refresh refetches player', () async {
    final dio = Dio(BaseOptions(baseUrl: 'https://v30.astar.bz/'));
    addTearDown(() => dio.close(force: true));
    final adapter = HtmlFixtureAdapter({'/test/player2/videoas_p2p_new.php': playerHtml});
    dio.httpClientAdapter = adapter;
    final repository = AnistarPlaybackRepository(createTestAnistarClient(dio), null, () => true);
    final session = (await repository.createSession(
      animeId: 10938,
      episodeNumber: 1,
    )).when(failure: (failure) => fail(failure.message), success: (value) => value);
    expect(session.manifestUri.toString(), signed720);
    expect(session.httpHeaders['Referer'], 'https://v30.astar.bz/test/player2/videoas_p2p_new.php?id=10938');
    expect(session.episodes.map((episode) => episode.numberText), ['1', '2']);
    expect(session.expiresAt, DateTime.utc(2030));
    final fallback = (await repository.createSession(
      animeId: 10938,
      episodeNumber: 2,
    )).when(failure: (failure) => fail(failure.message), success: (value) => value);
    expect(fallback.selectedQuality, PlaybackQuality.low);
    expect(adapter.requests, hasLength(2));
    expect(adapter.requests.last.headers['Cache-Control'], 'no-cache');
    final missing = await repository.createSession(animeId: 10938, episodeNumber: 9);
    expect(missing.when(failure: (failure) => failure, success: (_) => null), isA<PlaybackSelectionFailure>());
  });

  test('missing and ambiguous legacy numbers expose safe immutable choices from one read', () async {
    const source = """
var playlst=[
  {media_id:'a',title:'1',files:[{title:'720',file:'https://cdn.test/a?secret=1'}]},
  {media_id:'b',title:'1',files:[{title:'720',file:'https://cdn.test/b?secret=2'}]},
  {media_id:'c',title:'2',files:[{title:'720',file:'https://cdn.test/c?secret=3'}]}];""";
    final adapter = HtmlFixtureAdapter({'/test/player2/videoas_p2p_new.php': source});
    final dio = Dio(BaseOptions(baseUrl: 'https://v30.astar.bz/'))..httpClientAdapter = adapter;
    addTearDown(() => dio.close(force: true));
    final repository = AnistarPlaybackRepository(createTestAnistarClient(dio));
    for (final number in [1, 9]) {
      final before = adapter.requests.length;
      final result = await repository.createSession(animeId: 1, episodeNumber: number);
      expect(adapter.requests.length, before + 1);
      final failure = result.failureOrNull;
      expect(failure, isA<PlaybackSelectionFailure>());
      final options = switch (failure) {
        PlaybackSelectionFailure(:final episodes) => episodes,
        _ => fail('Expected selection failure'),
      };
      expect(options, hasLength(3));
      expect(options.every((episode) => episode.canPlay && episode.previewUri == null), isTrue);
      expect(options.map((episode) => episode.key).toSet(), hasLength(3));
      expect(options.clear, throwsUnsupportedError);
    }
    final beforeInvalid = adapter.requests.length;
    final invalid = await repository.createSession(animeId: 1, episodeNumber: 0);
    expect(invalid.failureOrNull, isA<PlaybackFailure>());
    expect(adapter.requests.length, beforeInvalid);
  });

  test('session keeps episode title, nullable preview and account-confirmed watched state', () async {
    final source = playerHtml
        .replaceFirst("image:'/preview.jpg'", 'image:null')
        .replaceFirst('extra:[[1,2]],files:[', 'extra:[[1,2]],viewing:true,files:[');
    final dio = Dio(BaseOptions(baseUrl: 'https://v30.astar.bz/'))
      ..httpClientAdapter = HtmlFixtureAdapter({'/test/player2/videoas_p2p_new.php': source});
    addTearDown(() => dio.close(force: true));
    final client = createTestAnistarClient(dio);

    final accountSession = (await AnistarPlaybackRepository(client, null, () => true).createSession(
      animeId: 10938,
      episodeNumber: 1,
    )).when(failure: (failure) => fail(failure.message), success: (value) => value);

    expect(accountSession.episodes.map((episode) => episode.number), [1, 2]);
    expect(accountSession.episodes[0].title, 'Серия 1');
    expect(accountSession.episodes[0].previewUri, Uri.parse('https://v30.astar.bz/preview.jpg'));
    expect(accountSession.episodes[0].isWatched, isTrue);
    expect(accountSession.episodes[1].title, 'Серия 2');
    expect(accountSession.episodes[1].previewUri, isNull);
    expect(accountSession.episodes[1].isWatched, isFalse);

    final guestSession = (await AnistarPlaybackRepository(client, null, () => false).createSession(
      animeId: 10938,
      episodeNumber: 1,
    )).when(failure: (failure) => fail(failure.message), success: (value) => value);
    expect(guestSession.episodes[0].isWatched, isFalse);
  });
}
