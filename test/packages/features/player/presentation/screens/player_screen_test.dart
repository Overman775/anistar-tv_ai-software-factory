import 'dart:async';

import 'package:anistar/providers.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_episode.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_quality.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_session.dart';
import 'package:anistar_tv/packages/features/player/player_providers.dart';
import 'package:anistar_tv/packages/features/player/presentation/screens/player_screen.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_seek_bar.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_view.dart';
import 'package:anistar_tv/packages/features/watch_history/watch_history_providers.dart';
import 'package:anistar_tv/packages/features/watch_history/watched_episodes.dart';
import 'package:core/data.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:video_player/video_player.dart';
import 'package:video_player_platform_interface/video_player_platform_interface.dart' as platform;

import '../../../../../mocks/features/fake_watched_episodes_repository.dart';
import '../../../../../mocks/features/player/fake_playback_repository.dart';
import '../../../../../mocks/features/player/fake_video_platform.dart';
import '../../../../../support/test_app.dart';

// Each await advances the player lifecycle. Repeating pumps and reading mutable
// fake state again is intentional; caching those results changes the test.

void main() {
  late FakeVideoPlatform video;
  late platform.VideoPlayerPlatform previousPlatform;
  late FakePlaybackRepository repository;
  final awakeCalls = <bool>[];
  const awakeChannel = MethodChannel('anistar_tv/playback_screen_awake');

  setUp(() {
    TestWidgetsFlutterBinding.instance.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    awakeCalls.clear();
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger.setMockMethodCallHandler(awakeChannel, (
      call,
    ) async {
      awakeCalls.add(call.arguments as bool);

      return null;
    });
    previousPlatform = platform.VideoPlayerPlatform.instance;
    video = FakeVideoPlatform();
    repository = FakePlaybackRepository();
    platform.VideoPlayerPlatform.instance = video;
  });

  tearDown(() {
    platform.VideoPlayerPlatform.instance = previousPlatform;
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger.setMockMethodCallHandler(awakeChannel, null);
  });

  Future<void> settle(WidgetTester tester) async {
    // Stream cancellation may complete on the real event loop, as native plugin
    // channels do. Flush both loops before waiting for Flutter animations.
    for (var i = 0; i < 8; i++) {
      await tester.pump();
      await tester.runAsync(() => Future<void>.delayed(Duration.zero));
    }
    await tester.pumpAndSettle();
  }

  Future<void> mount(WidgetTester tester) async {
    final epoch = tester.binding.clock.now();
    await pumpTvApp(
      tester,
      PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
      overrides: [
        playbackRepositoryProvider.overrideWithValue(repository),
        playbackSeekClockProvider.overrideWithValue(() => tester.binding.clock.now().difference(epoch)),
      ],
      wrapInScaffold: false,
    );
    await settle(tester);
  }

  for (final number in [1, 9]) {
    testWidgets('legacy number $number requires explicit choice before starting', (tester) async {
      repository.episodes = [
        PlaybackEpisode(
          number: 1,
          numberText: '1',
          title: 'Первый вариант',
          key: playbackFixtureKey(11),
          isAvailable: true,
        ),
        PlaybackEpisode(
          number: 1,
          numberText: '1',
          title: 'Второй вариант',
          key: playbackFixtureKey(12),
          sourceIndex: 1,
          isAvailable: true,
        ),
        PlaybackEpisode(
          number: 2,
          numberText: '2',
          title: 'Episode 2',
          key: playbackFixtureKey(2),
          sourceIndex: 2,
          isAvailable: true,
        ),
      ];
      final history = FakeWatchedEpisodesRepository();
      await pumpTvApp(
        tester,
        PlayerScreen(animeId: 10938, episodeNumber: number, title: 'Аниме'),
        overrides: [
          playbackRepositoryProvider.overrideWithValue(repository),
          watchedEpisodesRepositoryProvider.overrideWithValue(history),
          watchHistoryAccountProvider.overrideWithValue('tester'),
        ],
        wrapInScaffold: false,
      );
      await settle(tester);
      expect(find.text('Выбрать серию'), findsOneWidget);
      expect(find.byKey(const ValueKey('player-back')), findsOneWidget);
      expect(repository.calls, 1);
      expect(video.sources, isEmpty);
      expect(history.writes, 0);
      await tester.tap(find.text('Выбрать серию'));
      await settle(tester);
      await tester.binding.handlePopRoute();
      await settle(tester);
      expect(repository.calls, 1);
      expect(video.sources, isEmpty);
      expect(history.writes, 0);
      await tester.tap(find.text('Выбрать серию'));
      await settle(tester);
      await tester.tap(find.text('Серия 2'));
      await settle(tester);
      expect(repository.calls, 2);
      expect(repository.selectedKey, playbackFixtureKey(2));
      expect(video.sources, hasLength(1));
      expect(history.writes, 1);
      expect(tester.takeException(), isNull);
    });
  }

  testWidgets('empty legacy choices offer Back without a retry or player', (tester) async {
    repository.episodes = [];
    await pumpTvApp(
      tester,
      const PlayerScreen(animeId: 10938, episodeNumber: 9, title: 'Аниме'),
      overrides: [playbackRepositoryProvider.overrideWithValue(repository)],
      wrapInScaffold: false,
    );
    await settle(tester);
    expect(find.text('Список серий недоступен'), findsOneWidget);
    expect(find.text('Вернуться'), findsOneWidget);
    expect(find.text('Повторить'), findsNothing);
    expect(repository.calls, 1);
    expect(video.sources, isEmpty);
  });

  testWidgets('legacy choice is discarded when origin changes with panel open', (tester) async {
    var origin = 'https://first.fixture.test';
    await pumpTvApp(
      tester,
      const PlayerScreen(animeId: 10938, episodeNumber: 9, title: 'Аниме'),
      overrides: [
        playbackRepositoryProvider.overrideWithValue(repository),
        anistarActiveMirrorProvider.overrideWithBuild((ref, _) => Uri.parse(origin)),
      ],
      wrapInScaffold: false,
    );
    await settle(tester);
    await tester.tap(find.text('Выбрать серию'));
    await settle(tester);
    origin = 'https://second.fixture.test';
    ProviderScope.containerOf(tester.element(find.byType(PlayerScreen))).invalidate(anistarActiveMirrorProvider);
    await tester.tap(find.text('Серия 2'));
    await settle(tester);
    expect(repository.calls, 1);
    expect(video.sources, isEmpty);
    expect(tester.takeException(), isNull);
  });

  Future<void> openMenu(WidgetTester tester, {bool episodes = false}) async {
    final desired = episodes ? 'Серии' : 'Качество';
    const top = {'К сериям', 'Серии', 'Качество'};
    for (var i = 0; i < 4 && !top.contains(FocusManager.instance.primaryFocus?.debugLabel); i++) {
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
      await tester.pump();
    }
    for (var i = 0; i < 3 && FocusManager.instance.primaryFocus?.debugLabel != desired; i++) {
      final current = FocusManager.instance.primaryFocus?.debugLabel;
      await tester.sendKeyEvent(current == 'Качество' ? LogicalKeyboardKey.arrowLeft : LogicalKeyboardKey.arrowRight);
      await tester.pump();
    }
    expect(FocusManager.instance.primaryFocus?.debugLabel, desired);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expect(find.text(episodes ? 'Выбор серии' : 'Качество видео'), findsOneWidget);
  }

  Future<void> enterTimeline(WidgetTester tester) async {
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Позиция видео');
  }

  Future<void> shortSeek(WidgetTester tester, LogicalKeyboardKey direction) async {
    await tester.sendKeyEvent(direction);
    await tester.pump(const Duration(milliseconds: 160));
  }

  bool controlsVisible(WidgetTester tester) => tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible;

  PlayerSeekVisual seekVisual(WidgetTester tester) =>
      tester.widget<PlayerSeekBar>(find.byKey(const ValueKey('player-timeline'))).value.value;

  double previewSeconds(WidgetTester tester) =>
      seekVisual(tester).target.inMicroseconds / Duration.microsecondsPerSecond;

  void expectSingleNativeSource(int calls) {
    expect(repository.calls, calls);
    expect(video.sources, hasLength(1));
    expect(video.disposed, isEmpty);
  }

  Future<void> unmount(WidgetTester tester) async {
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    expect(tester.takeException(), isNull);
  }

  testWidgets('screen owns display sleep instead of the video plugin', (tester) async {
    await mount(tester);
    final player = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    expect(player.videoPlayerOptions?.preventsDisplaySleepDuringVideoPlayback, isFalse);
    expect(awakeCalls.last, isTrue);
    await unmount(tester);
    expect(awakeCalls.last, isFalse);
  });

  testWidgets('zero duration skips timeline and restores it when duration arrives', (tester) async {
    video.duration = Duration.zero;
    await mount(tester);
    expect(seekVisual(tester).enabled, isFalse);
    expect(seekVisual(tester).duration, Duration.zero);
    final startupSeeks = List<Duration>.of(video.seekRequests);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Следующая серия');
    expect(video.seekRequests, startupSeeks);

    final player = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    player.value = player.value.copyWith(duration: const Duration(seconds: 90));
    await tester.pump();
    expect(seekVisual(tester).enabled, isTrue);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Позиция видео');
    await unmount(tester);
  });

  testWidgets('duration rebind preserves one native seek queue', (tester) async {
    video
      ..duration = const Duration(seconds: 90)
      ..pendingSeek = Completer<void>();
    await mount(tester);
    await enterTimeline(tester);
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    expect(video.seekRequests, [const Duration(seconds: 10)]);
    final player = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    player.value = player.value.copyWith(duration: Duration.zero);
    await tester.pump();
    expect(seekVisual(tester).enabled, isFalse);
    expect(seekVisual(tester).duration, Duration.zero);
    expect(FocusManager.instance.primaryFocus?.debugLabel, isNot('Позиция видео'));
    player.value = player.value.copyWith(duration: const Duration(seconds: 120));
    await tester.pump();
    expect(seekVisual(tester).enabled, isTrue);
    await enterTimeline(tester);
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    expect(video.seekRequests, [const Duration(seconds: 10)]);
    expect(video.maxActiveSeeks, 1);
    video.pendingSeek?.complete();
    await settle(tester);
    expect(video.seekRequests, [const Duration(seconds: 10), const Duration(seconds: 20)]);
    expect(video.maxActiveSeeks, 1);
    await unmount(tester);
  });

  testWidgets('unexpected source error stays safe and remote retry can initialize video', (tester) async {
    final pending = Completer<Result<PlaybackSession, Failure>>();
    repository.pending = pending;
    await pumpTvApp(
      tester,
      PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
      overrides: [playbackRepositoryProvider.overrideWithValue(repository)],
      wrapInScaffold: false,
    );
    await tester.pump();
    pending.completeError(StateError('https://cdn.test/hls?signature=private-value'));
    await settle(tester);
    expect(find.text('Не удалось загрузить видео. Повторите попытку.'), findsOneWidget);
    expect(find.textContaining('private-value'), findsNothing);
    expect(repository.calls, 1);
    expect(video.sources, isEmpty);
    repository.pending = null;
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expect(find.byType(PlayerView), findsOneWidget);
    // Only the explicit recovery performs another source read.
    expect(repository.calls, 2);
    await unmount(tester);
  });

  for (final direction in [LogicalKeyboardKey.arrowRight, LogicalKeyboardKey.arrowLeft]) {
    testWidgets('short $direction coalesces at 160ms and clears echo at 570ms', (tester) async {
      await mount(tester);
      final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
      video.positions[1] = const Duration(seconds: 100);
      controller.value = controller.value.copyWith(position: const Duration(seconds: 100));
      await tester.pump();
      final plays = video.playCalls.length;
      final pauses = video.pauseCalls.length;
      final target = direction == LogicalKeyboardKey.arrowRight ? 110 : 90;
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pump();
      await tester.sendKeyDownEvent(direction);
      await tester.pump(const Duration(milliseconds: 100));
      expect(previewSeconds(tester), target);
      expect(video.seekRequests, isEmpty);
      await tester.sendKeyUpEvent(direction);
      await tester.pump(const Duration(milliseconds: 159));
      expect(video.seekRequests, isEmpty);
      await tester.pump(const Duration(milliseconds: 1));
      expect(video.seekRequests, [Duration(seconds: target)]);
      expect(seekVisual(tester).showTip, isTrue);
      await tester.pump(const Duration(milliseconds: 409));
      expect(seekVisual(tester).showTip, isTrue);
      await tester.pump(const Duration(milliseconds: 1));
      expect(seekVisual(tester).showTip, isFalse);
      expect(video.playCalls, hasLength(plays));
      expect(video.pauseCalls, hasLength(pauses));
      await unmount(tester);
    });

    testWidgets('held $direction follows measured curve and ignores OS repeats', (tester) async {
      await mount(tester);
      final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
      video.positions[1] = const Duration(seconds: 720);
      controller.value = controller.value.copyWith(position: const Duration(seconds: 720));
      await tester.pump();
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
      await tester.pump();
      await tester.sendKeyDownEvent(direction);
      await tester.pump(const Duration(milliseconds: 309));
      expect(previewSeconds(tester), direction == LogicalKeyboardKey.arrowRight ? 730 : 710);
      for (var repeat = 0; repeat < 3; repeat++) {
        await tester.sendKeyRepeatEvent(direction);
      }
      await tester.pump(const Duration(milliseconds: 1));
      expect(video.seekRequests, isEmpty);
      await tester.pump(const Duration(milliseconds: 2690));
      final expected = 720 + (direction == LogicalKeyboardKey.arrowRight ? 73.34512 : -73.34512);
      expect(previewSeconds(tester), closeTo(expected, .001));
      expect(video.seekRequests, isEmpty);
      await tester.sendKeyUpEvent(direction);
      await tester.pump();
      expect(video.seekRequests.single.inMicroseconds / Duration.microsecondsPerSecond, closeTo(expected, .001));
      await unmount(tester);
    });
  }

  testWidgets('Back at 309ms cancels center arm and ignores late key up', (tester) async {
    await mount(tester);
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(milliseconds: 309));
    expect(video.seekRequests, isEmpty);
    await tester.binding.handlePopRoute();
    await tester.pump();
    expect(find.byType(PlayerScreen), findsOneWidget);
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(milliseconds: 500));
    expect(video.seekRequests, isEmpty);
    await unmount(tester);
  });

  testWidgets('center hold reaches timeline at 310ms and commits once on release', (tester) async {
    await mount(tester);
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(milliseconds: 309));
    expect(video.seekRequests, isEmpty);
    await tester.pump(const Duration(milliseconds: 1));
    await tester.pump();
    expect(previewSeconds(tester), 10);
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Позиция видео');
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump();
    expect(video.seekRequests, [const Duration(seconds: 10)]);
    await unmount(tester);
  });

  testWidgets('reversal continues the measured target and ignores the old key up', (tester) async {
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    video.positions[1] = const Duration(seconds: 720);
    controller.value = controller.value.copyWith(position: const Duration(seconds: 720));
    await tester.pump();
    await enterTimeline(tester);
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(seconds: 3));
    expect(previewSeconds(tester), closeTo(793.34512, .001));
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowLeft);
    await tester.pump();
    expect(previewSeconds(tester), closeTo(783.34512, .001));
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(milliseconds: 500));
    expect(previewSeconds(tester), lessThan(783.34512));
    expect(video.seekRequests, isEmpty);
    final target = previewSeconds(tester);
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowLeft);
    await tester.pump();
    expect(video.seekRequests.single.inMicroseconds / Duration.microsecondsPerSecond, closeTo(target, .001));
    expectSingleNativeSource(1);
    await unmount(tester);
  });

  testWidgets('seek clamps at both ends and does not duplicate an unchanged boundary', (tester) async {
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    await enterTimeline(tester);
    await shortSeek(tester, LogicalKeyboardKey.arrowLeft);
    expect(previewSeconds(tester), 0);
    expect(video.seekRequests, isEmpty);
    await tester.pump(const Duration(milliseconds: 410));
    video.positions[1] = controller.value.duration - const Duration(seconds: 5);
    controller.value = controller.value.copyWith(position: video.positions[1]);
    await tester.pump();
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    expect(video.seekRequests, [controller.value.duration]);
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    expect(video.seekRequests, [controller.value.duration]);
    await unmount(tester);
  });

  testWidgets('opposite short gestures cancel against their group base', (tester) async {
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    video.positions[1] = const Duration(seconds: 100);
    controller.value = controller.value.copyWith(position: const Duration(seconds: 100));
    await tester.pump();
    await enterTimeline(tester);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowRight);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowLeft);
    await tester.pump(const Duration(milliseconds: 160));
    expect(video.seekRequests, isEmpty);
    expect(previewSeconds(tester), 100);
    await unmount(tester);
  });

  testWidgets('native position ticks cannot overwrite the draft target', (tester) async {
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    controller.value = controller.value.copyWith(position: const Duration(seconds: 100));
    await tester.pump();
    await enterTimeline(tester);
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump();
    controller.value = controller.value.copyWith(position: const Duration(seconds: 103));
    await tester.pump();
    expect(previewSeconds(tester), 110);
    expect(video.seekRequests, isEmpty);
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(milliseconds: 160));
    expect(video.seekRequests, [const Duration(seconds: 110)]);
    await unmount(tester);
  });

  testWidgets('A B C native seeks serialize and retain only latest queued target', (tester) async {
    await mount(tester);
    await enterTimeline(tester);
    final gate = Completer<void>();
    video.pendingSeek = gate;
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    expect(video.seekRequests, [const Duration(seconds: 10)]);
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    expect(previewSeconds(tester), 30);
    expect(video.seekRequests, [const Duration(seconds: 10)]);
    video.pendingSeek = null;
    gate.complete();
    await tester.pump();
    expect(video.seekRequests, [const Duration(seconds: 10), const Duration(seconds: 30)]);
    expect(video.maxActiveSeeks, 1);
    expectSingleNativeSource(1);
    await unmount(tester);
  });

  testWidgets('timeline and center step buttons share grouped relative seek', (tester) async {
    await mount(tester);
    await enterTimeline(tester);
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    expect(video.seekRequests, [const Duration(seconds: 10)]);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Пауза / воспроизведение');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Вперёд на 10 секунд');
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pump(const Duration(milliseconds: 160));
    expect(video.seekRequests, [const Duration(seconds: 10), const Duration(seconds: 20)]);
    await unmount(tester);
  });

  testWidgets('leaving timeline cancels held seek without a late command', (tester) async {
    await mount(tester);
    await enterTimeline(tester);
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(milliseconds: 500));
    expect(previewSeconds(tester), greaterThan(10));
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pump();
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(seconds: 1));
    expect(video.seekRequests, isEmpty);
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Пауза / воспроизведение');
    await unmount(tester);
  });

  testWidgets('Back cancels the hold first and a second Back closes the route', (tester) async {
    await pumpTvApp(
      tester,
      const Text('Список серий'),
      overrides: [playbackRepositoryProvider.overrideWithValue(repository)],
    );
    unawaited(
      Navigator.of(tester.element(find.text('Список серий'))).push(
        MaterialPageRoute<PlayerReturn>(
          builder: (_) => PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
        ),
      ),
    );
    await settle(tester);
    await enterTimeline(tester);
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(milliseconds: 500));
    final requests = video.seekRequests.length;
    expect(video.seekRequests, isEmpty);
    await tester.binding.handlePopRoute();
    await tester.pump();
    expect(find.byType(PlayerScreen), findsOneWidget);
    await tester.pump(const Duration(seconds: 1));
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
    await settle(tester);
    expect(video.seekRequests, hasLength(requests));
    await tester.binding.handlePopRoute();
    await settle(tester);
    expect(find.byType(PlayerScreen), findsNothing);
    await settle(tester);
    expect(video.disposed, [1]);
    expect(awakeCalls.last, isFalse);
    await unmount(tester);
  });

  testWidgets('background and disposal while holding cancel repeat', (tester) async {
    await mount(tester);
    await enterTimeline(tester);
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(milliseconds: 500));
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
    final requests = video.seekRequests.length;
    await tester.pump(const Duration(seconds: 2));
    expect(video.seekRequests, hasLength(requests));
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    await tester.pump();
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowLeft);
    await tester.pump();
    final beforeDispose = video.seekRequests.length;
    expect(video.seekRequests, isEmpty);
    await unmount(tester);
    await tester.pump(const Duration(seconds: 2));
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowLeft);
    expect(video.seekRequests, hasLength(beforeDispose));
  });

  for (final cause in ['focus', 'command', 'panel', 'background', 'error', 'replacement']) {
    testWidgets('$cause cancels draft and late key up or timer cannot commit it', (tester) async {
      await mount(tester);
      final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
      video.positions[1] = const Duration(seconds: 100);
      controller.value = controller.value.copyWith(position: const Duration(seconds: 100));
      await tester.pump();
      await enterTimeline(tester);
      await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
      await tester.pump(const Duration(milliseconds: 500));
      expect(previewSeconds(tester), greaterThan(110));
      expect(video.seekRequests, isEmpty);
      switch (cause) {
        case 'focus':
          // External focus loss exercises the focus listener without a key command.
          tester.widget<PlayerView>(find.byType(PlayerView)).episodesFocusNode?.requestFocus();
          await tester.pump();
          await tester.pump();
          expect(FocusManager.instance.primaryFocus?.debugLabel, 'Серии');
        case 'command':
          await tester.sendKeyEvent(LogicalKeyboardKey.mediaPause);
          await tester.pump();
        case 'panel':
          await tester.tap(find.byKey(const ValueKey('player-quality')));
          await settle(tester);
          expect(find.text('Качество видео'), findsOneWidget);
        case 'background':
          tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
          await tester.pump();
        case 'error':
          controller.value = controller.value.copyWith(errorDescription: 'Simulated playback error');
          await settle(tester);
          expect(video.sources, hasLength(2));
        case 'replacement':
          await tester.tap(find.byKey(const ValueKey('player-next-episode')));
          await settle(tester);
          expect(video.sources, hasLength(2));
      }
      final recoverySeeks = List<Duration>.of(video.seekRequests);
      // Recovery may restore confirmed 100s. The cancelled draft must never be submitted.
      expect(recoverySeeks, cause == 'error' ? [const Duration(seconds: 100)] : isEmpty);
      expect(seekVisual(tester).showTip, isFalse);
      expect(previewSeconds(tester), cause == 'replacement' ? 0 : 100);
      await tester.pump(const Duration(seconds: 2));
      await tester.sendKeyRepeatEvent(LogicalKeyboardKey.arrowRight);
      await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
      await tester.pump();
      expect(video.seekRequests, recoverySeeks);
      expect(seekVisual(tester).showTip, isFalse);
      if (cause == 'background') {
        tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
        await tester.pump();
      }
      await unmount(tester);
    });
  }

  testWidgets('paused hold remains paused and release keeps controls visible', (tester) async {
    await mount(tester);
    await tester.sendKeyEvent(LogicalKeyboardKey.mediaPause);
    await tester.pump();
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    final plays = video.playCalls.length;
    final pauses = video.pauseCalls.length;
    await enterTimeline(tester);
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
    for (var tick = 0; tick < 10; tick++) {
      await tester.pump(const Duration(milliseconds: 500));
    }
    expect(video.seekRequests, isEmpty);
    expect(controlsVisible(tester), isTrue);
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(seconds: 6));
    expect(video.seekRequests.single.inMicroseconds / Duration.microsecondsPerSecond, closeTo(283.20232, .001));
    expect(controller.value.isPlaying, isFalse);
    expect(video.playCalls, hasLength(plays));
    expect(video.pauseCalls, hasLength(pauses));
    expect(controlsVisible(tester), isTrue);
    await unmount(tester);
  });

  testWidgets('old native result cannot drain queued gestures into replacement controller', (tester) async {
    await mount(tester);
    await enterTimeline(tester);
    final gate = Completer<void>();
    video.pendingSeek = gate;
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    expect(previewSeconds(tester), 20);
    await tester.tap(find.byKey(const ValueKey('player-next-episode')));
    await settle(tester);
    expect(video.sources, hasLength(2));
    video.pendingSeek = null;
    gate.complete();
    await tester.pump();
    expect(video.seekRequests, [const Duration(seconds: 10)]);
    expect(video.positions[2] ?? Duration.zero, Duration.zero);
    await enterTimeline(tester);
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    expect(video.seekRequests, [const Duration(seconds: 10), const Duration(seconds: 10)]);
    expect(video.maxActiveSeeks, 1);
    await unmount(tester);
  });

  for (final key in [LogicalKeyboardKey.arrowDown, LogicalKeyboardKey.arrowUp]) {
    testWidgets('controls hide after idle with focus on ${key == LogicalKeyboardKey.arrowUp ? 'Серии' : 'timeline'}', (
      tester,
    ) async {
      await mount(tester);
      await tester.pump(const Duration(seconds: 3));
      expect(controlsVisible(tester), isTrue);
      await tester.pump(const Duration(seconds: 1));
      await tester.pump();
      expect(controlsVisible(tester), isFalse);
      expect(FocusManager.instance.primaryFocus?.debugLabel, 'Видео');
      await tester.sendKeyEvent(key);
      await tester.pump();
      await tester.pump();
      expect(controlsVisible(tester), isTrue);
      expect(
        FocusManager.instance.primaryFocus?.debugLabel,
        key == LogicalKeyboardKey.arrowUp ? 'Серии' : 'Позиция видео',
      );
      await unmount(tester);
    });
  }

  testWidgets('hardware Back restarts idle after a drag and ignores late pointer up', (tester) async {
    await mount(tester);
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Пауза / воспроизведение');
    final timeline = find.byType(PlayerSeekBar);
    final rect = tester.getRect(timeline);
    final gesture = await tester.startGesture(rect.center);
    await gesture.moveBy(Offset(rect.width / 4, 0));
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Позиция видео');
    expect(tester.widget<PlayerSeekBar>(timeline).value.value.scrubbing, isTrue);
    await tester.pump(const Duration(seconds: 5));
    expect(controlsVisible(tester), isTrue);

    await tester.sendKeyEvent(LogicalKeyboardKey.goBack, physicalKey: PhysicalKeyboardKey.escape);
    await tester.pump();
    expect(tester.widget<PlayerSeekBar>(timeline).value.value.scrubbing, isFalse);
    await tester.pump(const Duration(seconds: 1));
    await gesture.up();
    await tester.pump(const Duration(milliseconds: 2999));
    expect(controlsVisible(tester), isTrue);
    await tester.pump(const Duration(milliseconds: 1));
    expect(controlsVisible(tester), isFalse);
    expect(video.seekRequests, isEmpty);
    await unmount(tester);
  });

  testWidgets('button navigation repeat and boundary presses renew idle timer', (tester) async {
    await mount(tester);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pump();
    await tester.pump(const Duration(seconds: 3));
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowLeft);
    await tester.pump(const Duration(seconds: 3));
    expect(controlsVisible(tester), isTrue);
    await tester.sendKeyRepeatEvent(LogicalKeyboardKey.arrowLeft);
    await tester.pump(const Duration(seconds: 3));
    expect(controlsVisible(tester), isTrue);
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowLeft);
    await tester.pump(const Duration(seconds: 4));
    expect(controlsVisible(tester), isFalse);
    expect(video.seeks, isEmpty);
    await unmount(tester);
  });

  testWidgets('pause focus change and resume hide only after renewed playing inactivity', (tester) async {
    await mount(tester);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await tester.pump();
    await tester.pump(const Duration(seconds: 6));
    expect(controlsVisible(tester), isTrue);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Серии');
    await tester.pump(const Duration(seconds: 6));
    expect(controlsVisible(tester), isTrue);
    await tester.sendKeyEvent(LogicalKeyboardKey.mediaPlay);
    await tester.pump();
    await tester.pump(const Duration(seconds: 3));
    expect(controlsVisible(tester), isTrue);
    await tester.pump(const Duration(seconds: 1));
    expect(controlsVisible(tester), isFalse);
    await unmount(tester);
  });

  testWidgets('episode reload during hold cancels repeats and does not seek the replacement controller', (
    tester,
  ) async {
    await mount(tester);
    await enterTimeline(tester);
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(milliseconds: 500));
    await tester.tap(find.byKey(const ValueKey('player-next-episode')));
    await settle(tester);
    final requests = video.seekRequests.length;
    await tester.pump(const Duration(seconds: 2));
    await tester.sendKeyRepeatEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump();
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
    expect(video.seekRequests, hasLength(requests));
    expect(video.sources, hasLength(2));
    expect(video.positions[2] ?? Duration.zero, Duration.zero);
    await unmount(tester);
  });

  testWidgets('chooser focus cannot seek background video and restarts hide timer on return', (tester) async {
    await mount(tester);
    await openMenu(tester);
    final requests = video.seekRequests.length;
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
    await tester.sendKeyRepeatEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(seconds: 5));
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
    expect(video.seekRequests, hasLength(requests));
    expect(controlsVisible(tester), isTrue);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowLeft);
    await settle(tester);
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Качество');
    await tester.pump(const Duration(seconds: 4));
    expect(controlsVisible(tester), isFalse);
    await unmount(tester);
  });

  testWidgets('a late native seek after disposal cannot drain pending hold targets', (tester) async {
    await mount(tester);
    await enterTimeline(tester);
    final gate = Completer<void>();
    video.pendingSeek = gate;
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    await tester.sendKeyDownEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump(const Duration(milliseconds: 500));
    await tester.pumpWidget(const SizedBox());
    video.pendingSeek = null;
    gate.complete();
    await tester.sendKeyUpEvent(LogicalKeyboardKey.arrowRight);
    await settle(tester);
    expect(video.seekRequests, [const Duration(seconds: 10)]);
    expect(video.disposed, [1]);
    expect(tester.takeException(), isNull);
  });

  testWidgets('three short steps from 45s coalesce into one 75s native seek', (tester) async {
    video.duration = const Duration(seconds: 90);
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    video.positions[1] = const Duration(seconds: 45);
    controller.value = controller.value.copyWith(position: const Duration(seconds: 45));
    await tester.pump();
    await enterTimeline(tester);
    for (var i = 0; i < 3; i++) {
      await tester.sendKeyEvent(LogicalKeyboardKey.arrowRight);
    }
    expect(previewSeconds(tester), 75);
    await tester.pump(const Duration(milliseconds: 159));
    expect(video.seekRequests, isEmpty);
    await tester.pump(const Duration(milliseconds: 1));
    expect(video.seekRequests, [const Duration(seconds: 75)]);
    expectSingleNativeSource(1);
    await unmount(tester);
  });

  testWidgets('Play after completion replays the same native source', (tester) async {
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    video.positions[1] = controller.value.duration;
    controller.value = controller.value.copyWith(
      position: controller.value.duration,
      isCompleted: true,
      isPlaying: false,
    );
    await tester.pump();
    final playCount = video.playCalls.length;
    await tester.sendKeyEvent(LogicalKeyboardKey.mediaPause);
    await tester.pump();
    final pauseCount = video.pauseCalls.length;
    await tester.sendKeyEvent(LogicalKeyboardKey.mediaPlay);
    await tester.pump();
    expect(video.playCalls, hasLength(playCount + 1));
    expect(video.pauseCalls, hasLength(pauseCount));
    expect(video.seekRequests, [Duration.zero]);
    expectSingleNativeSource(1);
    await unmount(tester);
  });

  testWidgets('screen flag follows play pause resume and native stop without position polling', (tester) async {
    await mount(tester);
    expect(awakeCalls, [false, true]);
    await tester.sendKeyEvent(LogicalKeyboardKey.mediaPause);
    await tester.pump();
    expect(awakeCalls.last, isFalse);
    await tester.sendKeyEvent(LogicalKeyboardKey.mediaPlay);
    await tester.pump();
    expect(awakeCalls.last, isTrue);
    video.events[1]!.add(
      platform.VideoEvent(eventType: platform.VideoEventType.isPlayingStateUpdate, isPlaying: false),
    );
    await tester.pump();
    expect(awakeCalls.last, isFalse);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('buffering releases the flag and only playing bufferingEnd restores it', (tester) async {
    await mount(tester);
    video.events[1]!.add(platform.VideoEvent(eventType: platform.VideoEventType.bufferingStart));
    await tester.pump();
    expect(awakeCalls.last, isFalse);
    video.events[1]!.add(platform.VideoEvent(eventType: platform.VideoEventType.bufferingEnd));
    await tester.pump();
    expect(awakeCalls.last, isTrue);
    await tester.sendKeyEvent(LogicalKeyboardKey.mediaPause);
    await tester.pump();
    video.events[1]!.add(platform.VideoEvent(eventType: platform.VideoEventType.bufferingEnd));
    await tester.pump();
    expect(awakeCalls.last, isFalse);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('inactive hidden paused detached and resume never retain a stale flag', (tester) async {
    await mount(tester);
    for (final state in [
      AppLifecycleState.inactive,
      AppLifecycleState.hidden,
      AppLifecycleState.paused,
      AppLifecycleState.detached,
    ]) {
      tester.binding.handleAppLifecycleStateChanged(state);
      await tester.pump();
      expect(awakeCalls.last, isFalse, reason: state.name);
    }
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    await settle(tester);
    expect(awakeCalls.last, isTrue);
    await tester.sendKeyEvent(LogicalKeyboardKey.mediaPause);
    await tester.pump();
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    await settle(tester);
    expect(awakeCalls.last, isFalse);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('late initialization in background cannot hold the screen before foreground playback', (tester) async {
    video.delayInitialization = true;
    await pumpTvApp(
      tester,
      PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
      overrides: [playbackRepositoryProvider.overrideWithValue(repository)],
      wrapInScaffold: false,
    );
    await tester.pump();
    await tester.runAsync(() => Future<void>.delayed(Duration.zero));
    expect(awakeCalls, isNotEmpty);
    expect(awakeCalls, everyElement(isFalse));
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
    video.events[1]!.add(
      platform.VideoEvent(
        eventType: platform.VideoEventType.initialized,
        duration: const Duration(minutes: 24),
        size: const Size(1280, 720),
      ),
    );
    await settle(tester);
    expect(video.playCalls, isEmpty, reason: 'Late initialization must not start playback in the background');
    // Background initialization must still leave the initial flag disabled.
    expect(awakeCalls, everyElement(isFalse));
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    await tester.pump();
    expect(awakeCalls.last, isTrue);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    expect(awakeCalls.last, isFalse);
  });

  testWidgets('ordinary pages and pop transitions release immediately across repeated player entries', (tester) async {
    await pumpTvApp(
      tester,
      const Text('Каталог'),
      overrides: [playbackRepositoryProvider.overrideWithValue(repository)],
    );
    final navigator = Navigator.of(tester.element(find.text('Каталог')));
    expect(awakeCalls, everyElement(isFalse), reason: 'ordinary screens never enable screen hold');
    for (var i = 0; i < 2; i++) {
      unawaited(
        navigator.push(
          MaterialPageRoute<PlayerReturn>(
            builder: (_) => PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
          ),
        ),
      );
      await settle(tester);
      expect(awakeCalls.last, isTrue);
      unawaited(navigator.push(MaterialPageRoute<void>(builder: (_) => const Text('Обычный экран'))));
      await tester.pump();
      expect(awakeCalls.last, isFalse);
      await settle(tester);
      navigator.pop();
      await settle(tester);
      expect(awakeCalls.last, isTrue);
      navigator.pop();
      await tester.pump();
      expect(awakeCalls.last, isFalse, reason: 'release before reverse transition disposes player');
      await settle(tester);
      expect(find.text('Каталог'), findsOneWidget);
    }
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    expect(video.disposed, [1, 2]);
  });

  testWidgets('channel failure cannot fail playback or leave an unhandled async error', (tester) async {
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger.setMockMethodCallHandler(awakeChannel, (_) async {
      throw PlatformException(code: 'ScreenFlagError');
    });
    await mount(tester);
    expect(tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller.value.isPlaying, isTrue);
    expect(repository.calls, 1);
    await tester.sendKeyEvent(LogicalKeyboardKey.mediaPause);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    expect(tester.takeException(), isNull);
  });

  testWidgets('next and previous replace native playback at zero keeping quality and respecting edges', (tester) async {
    repository.episodes = playbackFixtureEpisodes([3, 1]);
    await mount(tester);
    final first = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    await first.seekTo(const Duration(seconds: 40));
    expect(find.byKey(const ValueKey('player-previous-episode')), findsNothing);
    await tester.tap(find.byKey(const ValueKey('player-next-episode')));
    await tester.pump();
    expect(awakeCalls.last, isFalse);
    await settle(tester);
    final second = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    expect(repository.selectedKey, playbackFixtureKey(3));
    expect(awakeCalls.last, isTrue);
    expect(second, isNot(same(first)));
    expect(second.value.position, Duration.zero);
    expect(repository.quality, PlaybackQuality.high);
    expect(find.byKey(const ValueKey('player-next-episode')), findsNothing);
    await tester.tap(find.byKey(const ValueKey('player-previous-episode')));
    await settle(tester);
    expect(repository.selectedKey, playbackFixtureKey(1));
    expect(repository.calls, 3);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('dedicated media Play and Pause keys do not toggle their requested state', (tester) async {
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    final states = <bool>[];
    for (final key in [
      LogicalKeyboardKey.mediaPlay,
      LogicalKeyboardKey.mediaPause,
      LogicalKeyboardKey.mediaPause,
      LogicalKeyboardKey.mediaPlay,
    ]) {
      await tester.sendKeyEvent(key);
      await settle(tester);
      states.add(controller.value.isPlaying);
    }
    expect(states, [true, false, false, true]);
    expect(video.sources, hasLength(1));
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('hidden controls reveal focus and hide again after pause resume without navigation seeks', (
    tester,
  ) async {
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    await tester.pump(const Duration(seconds: 5));
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pump();
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Серии');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Пауза / воспроизведение');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Позиция видео');
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expect(controller.value.isPlaying, isFalse);
    await tester.sendKeyEvent(LogicalKeyboardKey.mediaPlay);
    await settle(tester);
    await tester.pump(const Duration(seconds: 5));
    await tester.pump();
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isFalse);
    expect(controller.value.position, Duration.zero);
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Видео');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pump();
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Позиция видео');
    await tester.pump(const Duration(seconds: 5));
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isFalse);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('Up and OK leave the player through the visible back button and dispose native video', (tester) async {
    await pumpTvApp(
      tester,
      const Text('Список серий'),
      overrides: [playbackRepositoryProvider.overrideWithValue(repository)],
    );
    unawaited(
      Navigator.of(tester.element(find.text('Список серий'))).push(
        MaterialPageRoute<PlayerReturn>(
          builder: (_) => PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
        ),
      ),
    );
    await settle(tester);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pump();
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Серии');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowLeft);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'К сериям');
    expect(find.byKey(const ValueKey('player-back')), findsOneWidget);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expect(find.byType(PlayerScreen), findsNothing);
    await tester.runAsync(() => Future<void>.delayed(Duration.zero));
    await tester.pump();
    expect(video.disposed, [1]);
  });

  testWidgets('native pause reveals hidden controls; native resume restores their hide timer', (tester) async {
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    await tester.pump(const Duration(seconds: 5));
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isFalse);
    await controller.pause();
    await settle(tester);
    await tester.pump(const Duration(seconds: 5));
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isTrue);
    expect(controller.value.isPlaying, isFalse);
    await controller.play();
    await tester.pump(const Duration(seconds: 5));
    // Check hiding again after a separate native resume transition.
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isFalse);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('completion reveals controls without fetching another source', (tester) async {
    await mount(tester);
    await tester.pump(const Duration(seconds: 5));
    video.events[1]?.add(platform.VideoEvent(eventType: platform.VideoEventType.completed));
    await settle(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    expect(awakeCalls.last, isFalse);
    expect(controller.value.isCompleted, isTrue);
    expect(controller.value.isPlaying, isFalse);
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isTrue);
    expect(repository.calls, 1);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('completed native value keeps the whole control layer visible even if isPlaying remains true', (
    tester,
  ) async {
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    video.positions[1] = controller.value.duration;
    controller.value = controller.value.copyWith(
      position: controller.value.duration,
      isCompleted: true,
      isPlaying: true,
    );
    await tester.pump(const Duration(seconds: 5));
    expect(controlsVisible(tester), isTrue);
    await tester.tapAt(tester.getCenter(find.byType(VideoPlayer)));
    await tester.pump(const Duration(seconds: 5));
    expect(controlsVisible(tester), isTrue);
    expect(repository.calls, 1);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('position-only notifications cannot renew idle and hidden controls have no hit or semantic targets', (
    tester,
  ) async {
    final semantics = tester.ensureSemantics();
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    for (var second = 1; second <= 5; second++) {
      controller.value = controller.value.copyWith(position: Duration(seconds: second));
      await tester.pump(const Duration(seconds: 1));
    }
    expect(controlsVisible(tester), isFalse);
    for (final key in ['back', 'play', 'timeline', 'rewind', 'forward', 'episodes', 'quality']) {
      expect(find.byKey(ValueKey('player-$key')).hitTestable(), findsNothing);
    }
    final labels = tester.semantics.simulatedAccessibilityTraversal().map((node) => node.label);
    expect(labels, isNot(contains('К сериям')));
    expect(labels, isNot(contains('Пауза')));
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Видео');
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    semantics.dispose();
  });

  testWidgets('marks after native play, not during initialization; quality changes do not duplicate writes', (
    tester,
  ) async {
    final storage = FakeWatchedEpisodesRepository();
    final native = video..delayInitialization = true;
    final overrides = [
      playbackRepositoryProvider.overrideWithValue(repository),
      watchedEpisodesRepositoryProvider.overrideWithValue(storage),
      watchHistoryAccountProvider.overrideWithValue('tester'),
    ];
    await pumpTvApp(
      tester,
      PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
      overrides: overrides,
      wrapInScaffold: false,
    );
    await tester.pump();
    await tester.runAsync(() => Future<void>.delayed(Duration.zero));
    expect(storage.writes, 0);
    native.delayInitialization = false;
    native.events[1]!.add(
      platform.VideoEvent(
        eventType: platform.VideoEventType.initialized,
        duration: const Duration(minutes: 24),
        size: const Size(1280, 720),
      ),
    );
    await settle(tester);
    expect(storage.watched[10938], {playbackFixtureKey(1)});
    await openMenu(tester);
    await tester.tap(find.text('SD 360p'));
    await settle(tester);
    expect(storage.writes, 1);
    await openMenu(tester, episodes: true);
    expect(find.bySemanticsLabel('Серия 1, Episode 1, текущая, просмотрена'), findsOneWidget);
    await tester.tap(find.text('Серия 2'));
    await settle(tester);
    expect(storage.watched[10938], {playbackFixtureKey(1), playbackFixtureKey(2)});
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('episode panel keeps current, focus and pending watch confirmation distinct', (tester) async {
    final gate = Completer<void>();
    final storage = FakeWatchedEpisodesRepository()..writeGate = gate;
    await pumpTvApp(
      tester,
      PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
      overrides: [
        playbackRepositoryProvider.overrideWithValue(repository),
        watchedEpisodesRepositoryProvider.overrideWithValue(storage),
        watchHistoryAccountProvider.overrideWithValue('tester'),
      ],
      wrapInScaffold: false,
    );
    await settle(tester);
    expect(storage.writes, 1);
    await openMenu(tester, episodes: true);
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Episode 1');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowLeft);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Episode 2');
    expect(find.bySemanticsLabel('Серия 1, Episode 1, текущая, просмотрена'), findsNothing);
    gate.complete();
    await settle(tester);
    expect(find.bySemanticsLabel('Серия 1, Episode 1, текущая, просмотрена'), findsOneWidget);
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Episode 2');
    expect(storage.writes, 1);
    await unmount(tester);
  });

  testWidgets('failed native initialization never persists a watched mark', (tester) async {
    final storage = FakeWatchedEpisodesRepository();
    video.failInitialization = true;
    await pumpTvApp(
      tester,
      PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
      overrides: [
        playbackRepositoryProvider.overrideWithValue(repository),
        watchedEpisodesRepositoryProvider.overrideWithValue(storage),
        watchHistoryAccountProvider.overrideWithValue('tester'),
      ],
      wrapInScaffold: false,
    );
    await settle(tester);
    expect(storage.writes, 0);
    expect(awakeCalls.last, isFalse);
    expect(find.text('Видео не запустилось'), findsOneWidget);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('history write failure shows a message while playback continues without repeated writes', (tester) async {
    final storage = FakeWatchedEpisodesRepository()..failWrite = true;
    await pumpTvApp(
      tester,
      PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
      overrides: [
        playbackRepositoryProvider.overrideWithValue(repository),
        watchedEpisodesRepositoryProvider.overrideWithValue(storage),
        watchHistoryAccountProvider.overrideWithValue('tester'),
      ],
      wrapInScaffold: false,
    );
    await settle(tester);
    expect(find.text('Не удалось сохранить отметку просмотра.'), findsOneWidget);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    expect(controller.value.isPlaying, isTrue);
    await controller.seekTo(const Duration(seconds: 10));
    await settle(tester);
    expect(storage.writes, 1);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('updating the route replaces the source and resets the position', (tester) async {
    final native = video;
    final repo = repository;
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    await controller.seekTo(const Duration(seconds: 120));
    final epoch = tester.binding.clock.now();
    await pumpTvApp(
      tester,
      PlayerScreen(animeId: 10939, episodeKey: playbackFixtureKey(2), title: 'Другое аниме'),
      overrides: [
        playbackRepositoryProvider.overrideWithValue(repo),
        playbackSeekClockProvider.overrideWithValue(() => tester.binding.clock.now().difference(epoch)),
      ],
      wrapInScaffold: false,
    );
    await settle(tester);
    expect(repo.anime, 10939);
    expect(repo.selectedKey, playbackFixtureKey(2));
    expect(native.disposed, [1]);
    expect(tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller.value.position, Duration.zero);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('a native seek exception recovers once without escaping the UI callback', (tester) async {
    final native = video;
    final repo = repository;
    await mount(tester);
    native.failNextSeek = true;
    await enterTimeline(tester);
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    await settle(tester);
    expect(repo.calls, 2);
    expect(native.disposed, [1]);
    expect(find.byType(VideoPlayer), findsOneWidget);
    expect(tester.takeException(), isNull);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('Back cancels a chooser and returns remote play and seek to the same native stream', (tester) async {
    await mount(tester);
    final native = video;
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    await controller.pause();
    await openMenu(tester);
    await tester.binding.handlePopRoute();
    await settle(tester);
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Качество');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pump();
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expect(controller.value.isPlaying, isTrue);
    await enterTimeline(tester);
    await shortSeek(tester, LogicalKeyboardKey.arrowRight);
    await settle(tester);
    expect(controller.value.position, const Duration(seconds: 10));
    expect(native.sources, hasLength(1));
    expect(native.disposed, isEmpty);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('current episode choice and cancel return focus to episodes without reopening the source', (
    tester,
  ) async {
    await mount(tester);
    final calls = repository.calls;
    void expectEpisodeFocusWithSingleSource() {
      expect(FocusManager.instance.primaryFocus?.debugLabel, 'Серии');
      expectSingleNativeSource(calls);
    }

    await openMenu(tester, episodes: true);
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Episode 1');
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expectEpisodeFocusWithSingleSource();

    await openMenu(tester, episodes: true);
    await tester.binding.handlePopRoute();
    await settle(tester);
    expectEpisodeFocusWithSingleSource();
    await unmount(tester);
  });

  testWidgets('OK retries a failed stream without searching for the retry button', (tester) async {
    video.failInitialization = true;
    await mount(tester);
    expect(awakeCalls.last, isFalse);
    expect(find.text('Видео не запустилось'), findsOneWidget);
    video.failInitialization = false;
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expect(find.byType(VideoPlayer), findsOneWidget);
    expect(tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller.value.isPlaying, isTrue);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('leaving during native initialization disposes the unfinished controller', (tester) async {
    final native = video..delayInitialization = true;
    await pumpTvApp(
      tester,
      PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
      overrides: [playbackRepositoryProvider.overrideWithValue(repository)],
      wrapInScaffold: false,
    );
    await tester.pump();
    await tester.runAsync(() => Future<void>.delayed(Duration.zero));
    expect(native.sources, hasLength(1));
    await tester.pumpWidget(const SizedBox());
    // The native plugin doesn't complete initialize after disposal. Its timeout
    // must discard the obsolete attempt without retrying or creating a player.
    await tester.pump(const Duration(seconds: 36));
    await settle(tester);
    expect(native.disposed, [1]);
    expect(awakeCalls, [false]);
    expect(native.sources, hasLength(1));
    expect(tester.takeException(), isNull);
  });

  testWidgets('pop during initialization prevents late playback and history before disposal', (tester) async {
    final native = video..delayInitialization = true;
    final storage = FakeWatchedEpisodesRepository();
    await pumpTvApp(
      tester,
      const Text('Каталог'),
      overrides: [
        playbackRepositoryProvider.overrideWithValue(repository),
        watchedEpisodesRepositoryProvider.overrideWithValue(storage),
        watchHistoryAccountProvider.overrideWithValue('tester'),
      ],
    );
    final navigator = Navigator.of(tester.element(find.text('Каталог')));
    unawaited(
      navigator.push(
        MaterialPageRoute<PlayerReturn>(
          builder: (_) => PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
        ),
      ),
    );
    await tester.pump();
    await tester.runAsync(() => Future<void>.delayed(Duration.zero));
    await tester.pump(const Duration(milliseconds: 300));
    expect(native.sources, hasLength(1));
    navigator.pop();
    await tester.pump();
    expect(find.byType(PlayerScreen), findsOneWidget, reason: 'reverse transition is still running');
    native.events[1]!.add(
      platform.VideoEvent(
        eventType: platform.VideoEventType.initialized,
        duration: const Duration(minutes: 24),
        size: const Size(1280, 720),
      ),
    );
    await tester.pump();
    await settle(tester);
    expect(native.playCalls, isEmpty);
    expect(storage.writes, 0);
    expect(find.text('Каталог'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('native source receives HLS and Referer; runtime error refreshes once and restores position', (
    tester,
  ) async {
    final native = video;
    final repo = repository;
    await mount(tester);
    expect(native.sources.single.httpHeaders['Referer'], contains('id=10938'));
    expect(native.sources.single.formatHint, platform.VideoFormat.hls);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    await controller.seekTo(const Duration(seconds: 120));
    native.events[1]?.addError(PlatformException(code: 'VideoError', message: 'Expired URL'));
    await tester.pump();
    expect(awakeCalls.last, isFalse);
    await tester.pump(const Duration(milliseconds: 100));
    await settle(tester);
    expect(repo.calls, 2);
    expect(native.sources.last.uri, isNot(native.sources.first.uri));
    expect(native.seeks.last, const Duration(seconds: 120));
    expect(native.disposed, [1]);
    final replacement = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expect(replacement.value.isPlaying, isFalse);
    native.events[2]?.addError(PlatformException(code: 'VideoError', message: 'Persistent source error'));
    await settle(tester);
    expect(native.sources, hasLength(2));
    expect(awakeCalls.last, isFalse);
    expect(find.text('Воспроизведение прервано'), findsOneWidget);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expect(repo.calls, 3);
    final retried = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    expect(retried.value.isPlaying, isFalse);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expect(retried.value.isPlaying, isTrue);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    // Recheck after disposal, following the earlier runtime error.
    expect(awakeCalls.last, isFalse);
    expect(native.disposed, [1, 2, 3]);
  });

  testWidgets('persistent initialization failure has two attempts and a manual retry', (tester) async {
    final native = video;
    final repo = repository;
    native.failInitialization = true;
    await mount(tester);
    expect(repo.calls, 2);
    expect(awakeCalls.last, isFalse);
    expect(find.text('Видео не запустилось'), findsOneWidget);
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Повторить видео');
    expect(native.disposed, [1, 2]);
    native.failInitialization = false;
    await tester.tap(find.text('Повторить'));
    await settle(tester);
    expect(repo.calls, 3);
    expect(find.byType(VideoPlayer), findsOneWidget);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('source recovery preserves a paused player instead of autoplaying', (tester) async {
    final native = video;
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    await controller.seekTo(const Duration(seconds: 120));
    await controller.pause();
    native.events[1]?.addError(PlatformException(code: 'VideoError', message: 'Expired URL'));
    await tester.pump();
    expect(awakeCalls.last, isFalse);
    await settle(tester);
    final replacement = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    expect(replacement.value.position, const Duration(seconds: 120));
    expect(replacement.value.isPlaying, isFalse);
    expect(native.disposed, [1]);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('TV keys select quality and episode; quality keeps position and episode resets it', (tester) async {
    final native = video;
    final repo = repository;
    await mount(tester);
    final controller = tester.widget<VideoPlayer>(find.byType(VideoPlayer)).controller;
    await controller.seekTo(const Duration(seconds: 120));
    await openMenu(tester);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expect(repo.quality, PlaybackQuality.low);
    expect(native.seeks.last, const Duration(seconds: 120));
    await openMenu(tester, episodes: true);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowLeft);
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    await settle(tester);
    expect(repo.selectedKey, playbackFixtureKey(2));
    expect(native.positions[3] ?? Duration.zero, Duration.zero);
    expect(tester.takeException(), isNull);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('leaving during page fetch discards late result without creating a controller', (tester) async {
    final native = video;
    final repo = repository..pending = Completer<Result<PlaybackSession, Failure>>();
    await pumpTvApp(
      tester,
      PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
      overrides: [playbackRepositoryProvider.overrideWithValue(repo)],
      wrapInScaffold: false,
    );
    await tester.pumpWidget(const SizedBox());
    repo.pending?.complete(Result.success(repo.session));
    await settle(tester);
    expect(native.sources, isEmpty);
    expect(tester.takeException(), isNull);
  });
}
