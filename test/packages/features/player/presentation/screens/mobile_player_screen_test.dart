// Lifecycle pumps and native callback observations must read current state.
import 'dart:async';

import 'package:anistar_tv/packages/features/anime/presentation/widgets/episode_card.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_session.dart';
import 'package:anistar_tv/packages/features/player/player_providers.dart';
import 'package:anistar_tv/packages/features/player/presentation/screens/player_screen.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_episode_choices_dialog.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_seek_bar.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_view.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:video_player/video_player.dart';
import 'package:video_player_platform_interface/video_player_platform_interface.dart';

import '../../../../../mocks/features/player/fake_playback_repository.dart';
import '../../../../../mocks/features/player/fake_video_platform.dart';
import '../../../../../support/test_app.dart';

void main() {
  late FakeVideoPlatform video;
  late FakePlaybackRepository repository;
  late VideoPlayerPlatform previous;
  final platformCalls = <MethodCall>[];
  setUp(() {
    TestWidgetsFlutterBinding.instance.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    previous = VideoPlayerPlatform.instance;
    video = FakeVideoPlatform();
    repository = FakePlaybackRepository();
    VideoPlayerPlatform.instance = video;
    platformCalls.clear();
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger.setMockMethodCallHandler(
      SystemChannels.platform,
      (call) async {
        platformCalls.add(call);

        return null;
      },
    );
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger.setMockMethodCallHandler(
      const MethodChannel('anistar_tv/playback_screen_awake'),
      (_) async => null,
    );
  });
  tearDown(() {
    VideoPlayerPlatform.instance = previous;
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger.setMockMethodCallHandler(
      SystemChannels.platform,
      null,
    );
    TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger.setMockMethodCallHandler(
      const MethodChannel('anistar_tv/playback_screen_awake'),
      null,
    );
  });
  Future<void> settle(WidgetTester tester) async {
    for (var i = 0; i < 8; i++) {
      await tester.pump();
      await tester.runAsync(() => Future<void>.delayed(Duration.zero));
    }
    await tester.pumpAndSettle();
  }

  Future<void> mount(WidgetTester tester, {double textScale = 1}) async {
    final epoch = tester.binding.clock.now();
    await pumpMobileApp(
      tester,
      PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
      overrides: [
        playbackRepositoryProvider.overrideWithValue(repository),
        playbackSeekClockProvider.overrideWithValue(() => tester.binding.clock.now().difference(epoch)),
      ],
      textScale: textScale,
      wrapInScaffold: false,
    );
    await settle(tester);
  }

  testWidgets('rotate changes requested orientation without reopening video and Back restores mobile policy', (
    tester,
  ) async {
    await pumpMobileApp(
      tester,
      Builder(
        builder: (context) => TextButton(
          onPressed: () => Navigator.of(context).push(
            MaterialPageRoute<PlayerReturn>(
              builder: (_) => PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
            ),
          ),
          child: const Text('Открыть видео'),
        ),
      ),
      overrides: [playbackRepositoryProvider.overrideWithValue(repository)],
    );
    await tester.tap(find.text('Открыть видео'));
    await settle(tester);
    await tester.tap(find.byKey(const ValueKey('player-rotate')));
    await tester.pump();
    expect(platformCalls.where((call) => call.method == 'SystemChrome.setPreferredOrientations').last.arguments, [
      'DeviceOrientation.landscapeLeft',
      'DeviceOrientation.landscapeRight',
    ]);
    expect(video.sources.length, 1);
    tester.view.physicalSize = const Size(844, 390);
    await tester.pump();
    await tester.tap(find.byKey(const ValueKey('player-rotate')));
    await tester.pump();
    expect(platformCalls.where((call) => call.method == 'SystemChrome.setPreferredOrientations').last.arguments, [
      'DeviceOrientation.portraitUp',
    ]);
    // Returning to portrait must still reuse the original native source.
    expect(video.sources.length, 1);
    await tester.binding.handlePopRoute();
    await settle(tester);
    await tester.runAsync(() => Future<void>.delayed(Duration.zero));
    await tester.pump();
    expect(video.disposed, [1]);
    expect(
      platformCalls.where((call) => call.method == 'SystemChrome.setPreferredOrientations').last.arguments,
      isEmpty,
    );
    expect(
      platformCalls.where((call) => call.method == 'SystemChrome.setEnabledSystemUIMode').last.arguments,
      'SystemUiMode.edgeToEdge',
    );
    expect(find.text('Открыть видео'), findsOneWidget);
    expect(tester.takeException(), isNull);
  });

  testWidgets('touch reveal and hide preserves paused controls; quality sheet isolates commands and retains state', (
    tester,
  ) async {
    await mount(tester);
    var view = tester.widget<PlayerView>(find.byType(PlayerView));
    expect(view.controller.value.isPlaying, isTrue);
    await tester.tapAt(const Offset(200, 250));
    await tester.pump();
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isFalse);
    await tester.tapAt(const Offset(200, 250));
    await tester.pumpAndSettle();
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isTrue);
    await tester.tap(find.byKey(const ValueKey('player-play')));
    await tester.pump();
    await tester.pump(const Duration(seconds: 5));
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isTrue);
    view = tester.widget<PlayerView>(find.byType(PlayerView));
    await view.controller.seekTo(const Duration(seconds: 30));
    await tester.tap(find.byKey(const ValueKey('player-quality')));
    await settle(tester);
    expect(find.byType(BottomSheet), findsOneWidget);
    await tester.sendKeyEvent(LogicalKeyboardKey.mediaPlay);
    await tester.pump();
    expect(view.controller.value.isPlaying, isFalse);
    await tester.tap(find.text('SD 360p'));
    await settle(tester);
    view = tester.widget<PlayerView>(find.byType(PlayerView));
    expect(view.controller.value.position, const Duration(seconds: 30));
    // Switching quality must preserve the pause verified before selection.
    expect(view.controller.value.isPlaying, isFalse);
    expect(video.sources.length, 2);
    TestWidgetsFlutterBinding.instance.handleAppLifecycleStateChanged(AppLifecycleState.paused);
    await tester.pump();
    TestWidgetsFlutterBinding.instance.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    await tester.pump();
    expect(view.controller.value.isPlaying, isFalse);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    expect(tester.takeException(), isNull);
  });
  testWidgets('mobile scrub stays visible during long drag and adjacent episodes reset position', (tester) async {
    repository.episodes = playbackFixtureEpisodes([1, 3, 5]);
    await mount(tester);
    final rect = tester.getRect(find.byType(PlayerSeekBar));
    final gesture = await tester.startGesture(Offset(rect.left + rect.width * .1, rect.center.dy));
    await gesture.moveTo(Offset(rect.left + rect.width * .25, rect.center.dy));
    await tester.pump();
    await tester.pump(const Duration(seconds: 5));
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isTrue);
    expect(video.seekRequests, isEmpty);
    await gesture.up();
    await tester.pump();
    expect(video.seekRequests.single.inMilliseconds, closeTo(const Duration(minutes: 6).inMilliseconds, 2));
    await tester.pump(const Duration(seconds: 5));
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isFalse);
    await tester.tapAt(const Offset(200, 250));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('player-next-episode')));
    await settle(tester);
    final view = tester.widget<PlayerView>(find.byType(PlayerView));
    expect(view.episodeNumber, 3);
    expect(view.controller.value.position, Duration.zero);
    expect(video.sources.length, 2);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    expect(tester.takeException(), isNull);
  });

  testWidgets('replacement with zero duration clears touch seek until duration returns', (tester) async {
    repository.episodes = playbackFixtureEpisodes([1, 3]);
    video.duration = const Duration(seconds: 90);
    await mount(tester);
    var bar = tester.widget<PlayerSeekBar>(find.byType(PlayerSeekBar));
    expect(bar.value.value.enabled, isTrue);
    video.duration = Duration.zero;
    await tester.tap(find.byKey(const ValueKey('player-next-episode')));
    await settle(tester);
    bar = tester.widget<PlayerSeekBar>(find.byType(PlayerSeekBar));
    expect(bar.value.value.enabled, isFalse);
    expect(bar.value.value.duration, Duration.zero);
    expect(bar.value.value.target, Duration.zero);
    final startupSeeks = List<Duration>.of(video.seekRequests);
    await tester.tap(find.byType(PlayerSeekBar));
    await tester.pump(const Duration(milliseconds: 200));
    expect(video.seekRequests, startupSeeks);
    final player = tester.widget<PlayerView>(find.byType(PlayerView)).controller;
    player.value = player.value.copyWith(duration: const Duration(seconds: 90));
    await tester.pump();
    expect(tester.widget<PlayerSeekBar>(find.byType(PlayerSeekBar)).value.value.enabled, isTrue);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('Back cancels captured drag and stale pointer cannot affect a new drag', (tester) async {
    await mount(tester);
    final rect = tester.getRect(find.byType(PlayerSeekBar));
    final old = await tester.startGesture(Offset(rect.left + rect.width * .1, rect.center.dy), pointer: 1);
    await old.moveTo(Offset(rect.left + rect.width * .3, rect.center.dy));
    await tester.pump();
    expect(tester.widget<PlayerSeekBar>(find.byType(PlayerSeekBar)).value.value.scrubbing, isTrue);
    await tester.binding.handlePopRoute();
    await tester.pump();
    expect(tester.widget<PlayerSeekBar>(find.byType(PlayerSeekBar)).value.value.scrubbing, isFalse);
    expect(video.seekRequests, isEmpty);
    final fresh = await tester.startGesture(Offset(rect.left + rect.width * .4, rect.center.dy), pointer: 2);
    await fresh.moveTo(Offset(rect.left + rect.width * .6, rect.center.dy));
    await old.moveTo(Offset(rect.left + rect.width * .9, rect.center.dy));
    await old.up();
    await tester.pump();
    expect(tester.widget<PlayerSeekBar>(find.byType(PlayerSeekBar)).value.value.scrubbing, isTrue);
    expect(video.seekRequests, isEmpty);
    await fresh.up();
    await tester.pump();
    expect(video.seekRequests, hasLength(1));
    expect(
      video.seekRequests.single.inMilliseconds,
      closeTo(const Duration(minutes: 14, seconds: 24).inMilliseconds, 2),
    );
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  for (final cancelWithBack in [true, false]) {
    final cancellation = cancelWithBack ? 'system Back' : 'pointer cancel';
    testWidgets('mobile $cancellation restarts idle after a drag', (tester) async {
      await mount(tester);
      final timeline = find.byType(PlayerSeekBar);
      final rect = tester.getRect(timeline);
      final gesture = await tester.startGesture(rect.center);
      await gesture.moveBy(Offset(rect.width / 4, 0));
      await tester.pump();
      expect(tester.widget<PlayerSeekBar>(timeline).value.value.scrubbing, isTrue);
      await tester.pump(const Duration(seconds: 5));
      expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isTrue);

      if (cancelWithBack) {
        await tester.binding.handlePopRoute();
      } else {
        await gesture.cancel();
      }
      await tester.pump();
      expect(tester.widget<PlayerSeekBar>(timeline).value.value.scrubbing, isFalse);
      await tester.pump(const Duration(seconds: 1));
      if (cancelWithBack) await gesture.up();
      await tester.pump(const Duration(milliseconds: 2999));
      expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isTrue);
      await tester.pump(const Duration(milliseconds: 1));
      expect(tester.widget<PlayerView>(find.byType(PlayerView)).controlsVisible, isFalse);
      expect(video.seekRequests, isEmpty);
      await tester.pumpWidget(const SizedBox());
      await settle(tester);
    });
  }

  testWidgets('mobile loading and source failure keep a visible return button', (tester) async {
    video.delayInitialization = true;
    await pumpMobileApp(
      tester,
      PlayerScreen(animeId: 10938, episodeKey: playbackFixtureKey(1), title: 'Аниме'),
      overrides: [playbackRepositoryProvider.overrideWithValue(repository)],
      wrapInScaffold: false,
    );
    await tester.pump();
    expect(find.byKey(const ValueKey('player-back')), findsOneWidget);
    video.events[1]?.add(
      VideoEvent(
        eventType: VideoEventType.initialized,
        duration: const Duration(minutes: 24),
        size: const Size(1280, 720),
      ),
    );
    await settle(tester);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    video
      ..delayInitialization = false
      ..failInitialization = true;
    await mount(tester);
    expect(find.text('Видео не запустилось'), findsOneWidget);
    // Return must remain available after failure, as it was during loading.
    expect(find.byKey(const ValueKey('player-back')), findsOneWidget);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    expect(tester.takeException(), isNull);
  });
  testWidgets('rapid touch seek taps coalesce and serialize while native seek is pending', (tester) async {
    await mount(tester);
    final gate = Completer<void>();
    video.pendingSeek = gate;
    await tester.tap(find.byKey(const ValueKey('player-forward')));
    await tester.pump(const Duration(milliseconds: 160));
    expect(video.seekRequests, [const Duration(seconds: 10)]);
    for (var tap = 0; tap < 2; tap++) {
      await tester.tap(find.byKey(const ValueKey('player-forward')));
    }
    await tester.pump(const Duration(milliseconds: 160));
    expect(video.seekRequests, [const Duration(seconds: 10)]);
    video.pendingSeek = null;
    gate.complete();
    await tester.pump();
    expect(video.seeks, [const Duration(seconds: 10), const Duration(seconds: 30)]);
    expect(video.maxActiveSeeks, 1);
    for (var tap = 0; tap < 3; tap++) {
      await tester.tap(find.byKey(const ValueKey('player-rewind')));
    }
    await tester.pump(const Duration(milliseconds: 160));
    expect(video.seeks.last, Duration.zero);
    expect(video.maxActiveSeeks, 1);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    expect(tester.takeException(), isNull);
  });

  for (final gap in [319, 320]) {
    testWidgets('same-edge double tap at ${gap}ms obeys strict timing boundary', (tester) async {
      await mount(tester);
      const point = Offset(350, 350);
      await tester.tapAt(point);
      await tester.pump(Duration(milliseconds: gap));
      await tester.tapAt(point);
      await tester.pump(const Duration(milliseconds: 160));
      expect(video.seekRequests, gap == 319 ? [const Duration(seconds: 10)] : isEmpty);
      expect(repository.calls, 1);
      await tester.pumpWidget(const SizedBox());
      await settle(tester);
    });
  }

  for (final distance in [63.0, 64.0]) {
    testWidgets('same-edge double tap at ${distance}px obeys strict distance boundary', (tester) async {
      await mount(tester);
      await tester.tapAt(const Offset(250, 350));
      await tester.pump(const Duration(milliseconds: 100));
      await tester.tapAt(Offset(250 + distance, 350));
      await tester.pump(const Duration(milliseconds: 160));
      expect(video.seekRequests, distance < 64 ? [const Duration(seconds: 10)] : isEmpty);
      expect(repository.calls, 1);
      await tester.pumpWidget(const SizedBox());
      await settle(tester);
    });
  }

  testWidgets('three same-edge taps produce two grouped steps and one seek', (tester) async {
    await mount(tester);
    for (var i = 0; i < 3; i++) {
      await tester.tapAt(const Offset(350, 350));
      if (i < 2) await tester.pump(const Duration(milliseconds: 100));
    }
    expect(video.seekRequests, isEmpty);
    await tester.pump(const Duration(milliseconds: 159));
    expect(video.seekRequests, isEmpty);
    await tester.pump(const Duration(milliseconds: 1));
    expect(video.seekRequests, [const Duration(seconds: 20)]);
    expect(video.sources, hasLength(1));
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('opposite edge and intervening control cannot complete a double tap', (tester) async {
    await mount(tester);
    await tester.tapAt(const Offset(350, 350));
    await tester.pump(const Duration(milliseconds: 100));
    await tester.tapAt(const Offset(30, 350));
    await tester.pump(const Duration(milliseconds: 100));
    expect(video.seekRequests, isEmpty);
    await tester.tap(find.byKey(const ValueKey('player-play')));
    await tester.pump();
    expect(tester.widget<PlayerView>(find.byType(PlayerView)).controller.value.isPlaying, isFalse);
    await tester.tapAt(const Offset(30, 350));
    await tester.pump(const Duration(milliseconds: 160));
    expect(video.seekRequests, isEmpty);
    expect(video.sources, hasLength(1));
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('portrait 200% keeps clock and seek tooltip below the fitted frame', (tester) async {
    await mount(tester, textScale: 2);
    final frame = tester.getRect(find.byType(VideoPlayer));
    final rect = tester.getRect(find.byType(PlayerSeekBar));
    final gesture = await tester.startGesture(Offset(rect.left + rect.width * .1, rect.center.dy));
    await gesture.moveTo(Offset(rect.left + rect.width * .25, rect.center.dy));
    await tester.pump();
    final tip = find.descendant(of: find.byType(PlayerSeekBar), matching: find.text('6:00'));
    expect(tip, findsOneWidget);
    expect(tester.getTopLeft(tip).dy, greaterThanOrEqualTo(frame.bottom));
    final clock = find.text('6:00 / 24:00');
    expect(clock, findsOneWidget);
    expect(tester.getTopLeft(clock).dy, greaterThanOrEqualTo(frame.bottom));
    expect(tester.takeException(), isNull);
    await gesture.up();
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
  });

  testWidgets('episode panel remains open and selected through rotation without another source', (tester) async {
    await mount(tester);
    final controller = tester.widget<PlayerView>(find.byType(PlayerView)).controller;
    await controller.pause();
    await controller.seekTo(const Duration(seconds: 30));
    final calls = repository.calls;
    await tester.tap(find.byKey(const ValueKey('player-episodes')));
    await settle(tester);
    expect(find.text('Выбор серии'), findsOneWidget);
    expect(
      find.descendant(
        of: find.byType(PlayerEpisodeChoicesDialog),
        matching: find.byWidgetPredicate(
          (widget) => widget is EpisodeCard && widget.selected && widget.episode.key == playbackFixtureKey(1),
        ),
      ),
      findsOneWidget,
    );
    tester.view.physicalSize = const Size(844, 390);
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 240));
    expect(find.text('Выбор серии'), findsOneWidget);
    expect(
      find.descendant(
        of: find.byType(PlayerEpisodeChoicesDialog),
        matching: find.byWidgetPredicate(
          (widget) => widget is EpisodeCard && widget.selected && widget.episode.key == playbackFixtureKey(1),
        ),
      ),
      findsOneWidget,
    );
    expect(repository.calls, calls);
    expect(video.sources, hasLength(1));
    await tester.binding.handlePopRoute();
    await settle(tester);
    final current = tester.widget<PlayerView>(find.byType(PlayerView)).controller;
    expect(identical(current, controller), isTrue);
    expect(current.value.position, const Duration(seconds: 30));
    expect(current.value.isPlaying, isFalse);
    expect(repository.calls, calls);
    await tester.pumpWidget(const SizedBox());
    await settle(tester);
    expect(tester.takeException(), isNull);
  });
}
