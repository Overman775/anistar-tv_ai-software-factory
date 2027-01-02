// Pumps and focus reads observe successive remote events.

import 'package:anistar_tv/packages/features/player/domain/models/playback_episode.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_quality.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_session.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_overlay.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_progress.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_seek_bar.dart';
import 'package:flutter/rendering.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:video_player/video_player.dart';

import '../../../../../mocks/features/player/fake_playback_repository.dart';
import '../../../../../support/decoded_fixture_image.dart';
import '../../../../../support/test_app.dart';

void main() {
  testWidgets('fits compact TV layout and exposes playback controls', (tester) async {
    Duration? seekPosition;
    var playPauseCalls = 0;

    await pumpTvApp(
      tester,
      Scaffold(
        backgroundColor: Colors.black,
        body: PlayerOverlayTest(
          title: 'Тестовое аниме с достаточно длинным названием',
          episodeNumber: 2,
          session: PlaybackSession(
            manifestUri: Uri.parse('https://parser.test/manifest.m3u8'),
            requestedQuality: PlaybackQuality.high,
            selectedQuality: PlaybackQuality.high,
            availableQualities: const [PlaybackQuality.high],
            episodes: const [],
          ),
          value: const VideoPlayerValue(
            duration: Duration(minutes: 24),
            position: Duration(minutes: 10),
            isInitialized: true,
            isPlaying: true,
          ),
          onPlayPause: () => playPauseCalls++,
          onSeek: (position) => seekPosition = position,
        ),
      ),
      wrapInScaffold: false,
    );

    expect(tester.takeException(), isNull);
    expect(find.textContaining('Серия 2'), findsOneWidget);
    await tester.tap(find.byKey(const ValueKey('player-forward')));
    expect(seekPosition, const Duration(minutes: 10, seconds: 10));
    await tester.tap(find.byKey(const ValueKey('player-play')));
    expect(playPauseCalls, 1);
  });
  testWidgets('remote timeline clamps seeks and returns focus to the selected control', (tester) async {
    final play = FocusNode();
    addTearDown(play.dispose);
    final seeks = <Duration>[];
    var qualityCalls = 0;
    await pumpTvApp(
      tester,
      PlayerOverlayTest(
        title: 'Аниме',
        episodeNumber: 1,
        session: _session,
        value: const VideoPlayerValue(
          duration: Duration(seconds: 24),
          position: Duration(seconds: 20),
          isInitialized: true,
        ),
        playFocusNode: play,
        onPlayPause: () => fail('Unexpected activation'),
        onSeek: seeks.add,
        onSelectQuality: () => qualityCalls++,
      ),
    );
    play.requestFocus();
    await tester.pump();
    // Disabled episode action is omitted from both layout and remote navigation.
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump();
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Качество');
    await tester.sendKeyEvent(LogicalKeyboardKey.select);
    expect(qualityCalls, 1);
    expect(seeks, isEmpty);
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pump();
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Позиция видео');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowRight);
    expect(seeks.last, const Duration(seconds: 24));
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowLeft);
    expect(seeks.last, const Duration(seconds: 10));
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Вперёд на 10 секунд');
    expect(find.byIcon(Icons.fullscreen), findsNothing);
    expect(find.textContaining('OK'), findsNothing);
    expect(tester.takeException(), isNull);
  });

  testWidgets('rewind clamps at zero and touch timeline seeks', (tester) async {
    Duration? target;
    await pumpTvApp(
      tester,
      PlayerOverlayTest(
        title: 'Аниме',
        episodeNumber: 1,
        session: _session,
        value: const VideoPlayerValue(
          duration: Duration(seconds: 24),
          position: Duration(seconds: 2),
          isInitialized: true,
        ),
        onPlayPause: () => fail('Unexpected activation'),
        onSeek: (position) => target = position,
      ),
    );
    await tester.tap(find.byKey(const ValueKey('player-rewind')));
    expect(target, Duration.zero);
    await tester.tapAt(tester.getCenter(find.byType(PlayerSeekBar)));
    expect(target?.inSeconds, closeTo(12, 1));
  });

  testWidgets('timeline accepts seeks at both vertical edges before and after focus', (tester) async {
    final seeks = <Duration>[];
    final play = FocusNode();
    addTearDown(play.dispose);
    await pumpTvApp(
      tester,
      PlayerOverlayTest(
        title: 'Аниме',
        episodeNumber: 1,
        session: _session,
        value: const VideoPlayerValue(duration: Duration(seconds: 100), isInitialized: true),
        playFocusNode: play,
        onPlayPause: () => fail('Unexpected activation'),
        onSeek: seeks.add,
      ),
    );
    play.requestFocus();
    await tester.pumpAndSettle();
    final slider = find.byType(PlayerSeekBar);
    for (final focused in [false, true]) {
      if (focused) {
        await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
        await tester.pumpAndSettle();
        expect(FocusManager.instance.primaryFocus?.debugLabel, 'Позиция видео');
      }
      final rect = tester.getRect(slider);
      expect(rect.height, greaterThanOrEqualTo(48));
      for (final y in [rect.top + 1, rect.bottom - 1]) {
        final before = seeks.length;
        await tester.tapAt(Offset(rect.center.dx, y));
        await tester.pump();
        expect(seeks.length, greaterThan(before));
        expect(seeks.last.inSeconds, closeTo(50, 2));
      }
    }
    expect(tester.takeException(), isNull);
  });

  testWidgets('640x360 keeps the full timer, actions and remote path available', (tester) async {
    final play = FocusNode(debugLabel: 'Пауза / воспроизведение');
    addTearDown(play.dispose);
    await pumpTvApp(
      tester,
      Scaffold(
        backgroundColor: Colors.black,
        body: PlayerOverlayTest(
          title: 'Длинное название аниме для компактного телевизионного экрана',
          episodeNumber: 12,
          session: PlaybackSession(
            manifestUri: Uri.parse('https://parser.test/manifest.m3u8'),
            requestedQuality: PlaybackQuality.high,
            selectedQuality: PlaybackQuality.high,
            availableQualities: const [PlaybackQuality.low, PlaybackQuality.high],
            episodes: List.generate(
              24,
              (index) => PlaybackEpisode(
                number: index + 1,
                numberText: '${index + 1}',
                key: playbackFixtureKey(index + 1),
                sourceIndex: index,
                isAvailable: true,
                title: 'Серия ${index + 1}',
                isWatched: index < 11,
              ),
            ),
          ),
          value: VideoPlayerValue(
            duration: const Duration(hours: 1, minutes: 24, seconds: 35),
            position: const Duration(hours: 1, minutes: 5, seconds: 12),
            buffered: [DurationRange(Duration.zero, const Duration(hours: 1, minutes: 16))],
            isInitialized: true,
            isPlaying: true,
          ),
          playFocusNode: play,
          onPlayPause: () => fail('Unexpected activation'),
          onSeek: (_) => fail('Unexpected seek'),
          onBack: () => fail('Unexpected activation'),
          onSelectEpisode: () => fail('Unexpected activation'),
          onPreviousEpisode: () => fail('Unexpected activation'),
          onNextEpisode: () => fail('Unexpected activation'),
          onSelectQuality: () => fail('Unexpected activation'),
        ),
      ),
      size: const Size(640, 360),
      textScale: 1,
      disableAnimations: true,
      wrapInScaffold: false,
    );
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    final timer = find.text('1:05:12 / 1:24:35');
    expect(timer, findsOneWidget);
    final timerParagraph = tester.renderObject<RenderParagraph>(timer);
    expect(timerParagraph.didExceedMaxLines, isFalse);
    expect(tester.getRect(timer).right, lessThanOrEqualTo(640));
    for (final key in [
      'player-play',
      'player-rewind',
      'player-forward',
      'player-previous-episode',
      'player-next-episode',
      'player-episodes',
      'player-quality',
    ]) {
      final button = find.byKey(ValueKey(key));
      expect(button, findsOneWidget);
      expect(tester.getRect(button).right, lessThanOrEqualTo(640));
      expect(tester.getRect(button).height, greaterThanOrEqualTo(48));
    }
    play.requestFocus();
    await tester.pumpAndSettle();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Пауза / воспроизведение');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowUp);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Серии');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowRight);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Качество');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Пауза / воспроизведение');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Позиция видео');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pump();
    expect(FocusManager.instance.primaryFocus?.debugLabel, 'Предыдущая серия');
    expect(tester.takeException(), isNull);
  });

  testWidgets('player controls and timeline at tv profile', (tester) async {
    final frame = await cacheDecodedFixtureImage(tester, filePath: 'prototype/assets/frieren.jpg');
    final play = FocusNode();
    addTearDown(play.dispose);
    await pumpScreenGolden(
      tester,
      Scaffold(
        backgroundColor: Colors.black,
        body: Stack(
          fit: StackFit.expand,
          children: [
            RawImage(image: frame, fit: BoxFit.cover),
            PlayerOverlayTest(
              title: 'Тестовое аниме с длинным названием',
              episodeNumber: 2,
              session: _session,
              value: VideoPlayerValue(
                duration: const Duration(minutes: 24),
                position: const Duration(minutes: 10),
                buffered: [DurationRange(Duration.zero, const Duration(minutes: 16))],
                isInitialized: true,
                isPlaying: true,
              ),
              playFocusNode: play,
              onPlayPause: () => fail('Unexpected activation'),
              onSeek: (_) => fail('Unexpected seek'),
              onBack: () => fail('Unexpected activation'),
              onSelectEpisode: () => fail('Unexpected activation'),
              onPreviousEpisode: () => fail('Unexpected activation'),
              onNextEpisode: () => fail('Unexpected activation'),
              onSelectQuality: () => fail('Unexpected activation'),
            ),
          ],
        ),
      ),
      wrapInScaffold: false,
    );
    play.requestFocus();
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
    expect(
      tester.getRect(find.byType(PlayerSeekBar)).top,
      greaterThanOrEqualTo(tester.getRect(find.byKey(const ValueKey('player-play'))).bottom),
    );
    final track = find.byKey(const ValueKey('player-seek-track'));
    final thumb = find.byKey(const ValueKey('player-seek-thumb'));
    final baseTrack = tester.getSize(track).height;
    final baseThumb = tester.getSize(thumb).width;
    final baseCenter = tester.getCenter(thumb);
    expect(baseTrack, closeTo(4 * .91, .01));
    await expectScreenGolden('player');
    await tester.sendKeyEvent(LogicalKeyboardKey.arrowDown);
    await tester.pumpAndSettle();
    expect(tester.getSize(track).height, closeTo(baseTrack * 1.55, .01));
    expect(tester.getSize(thumb).width, closeTo(baseThumb * 1.35, .01));
    expect(tester.getCenter(thumb), baseCenter);
    await expectScreenGolden('player_timeline');
  }, tags: ['golden']);
}

final _session = PlaybackSession(
  manifestUri: Uri.parse('https://parser.test/manifest.m3u8'),
  requestedQuality: PlaybackQuality.high,
  selectedQuality: PlaybackQuality.high,
  availableQualities: const [PlaybackQuality.low, PlaybackQuality.high],
  episodes: const [],
);

class PlayerOverlayTest extends StatefulWidget {
  const PlayerOverlayTest({
    required this.title,
    required this.episodeNumber,
    required this.session,
    required this.value,
    required this.onPlayPause,
    required this.onSeek,
    this.playFocusNode,
    this.onBack,
    this.onSelectEpisode,
    this.onSelectQuality,
    this.onPreviousEpisode,
    this.onNextEpisode,
    super.key,
  });
  final String title;
  final int episodeNumber;
  final PlaybackSession session;
  final VideoPlayerValue value;
  final VoidCallback onPlayPause;
  final ValueChanged<Duration> onSeek;
  final FocusNode? playFocusNode;
  final VoidCallback? onBack;
  final VoidCallback? onSelectEpisode;
  final VoidCallback? onSelectQuality;
  final VoidCallback? onPreviousEpisode;
  final VoidCallback? onNextEpisode;

  @override
  State<PlayerOverlayTest> createState() => _PlayerOverlayTestState();
}

class _PlayerOverlayTestState extends State<PlayerOverlayTest> {
  int releases = 0;
  late final ValueNotifier<PlayerSeekVisual> visual = ValueNotifier(
    PlayerSeekVisual(
      duration: widget.value.duration,
      target: widget.value.position,
      shown: widget.value.position,
      buffered: playerBufferedAt(widget.value.buffered, widget.value.position, widget.value.duration),
    ),
  );
  void _point(double seconds) =>
      widget.onSeek(Duration(microseconds: (seconds * Duration.microsecondsPerSecond).round()));
  void _relative(Duration offset) {
    final micros = (widget.value.position + offset).inMicroseconds.clamp(0, widget.value.duration.inMicroseconds);
    widget.onSeek(Duration(microseconds: micros));
  }

  bool _key(KeyEvent event) {
    if (event is KeyDownEvent)
      _relative(Duration(seconds: event.logicalKey == LogicalKeyboardKey.arrowRight ? 10 : -10));
    return true;
  }

  @override
  void dispose() {
    visual.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => PlayerOverlay(
    title: widget.title,
    episodeNumber: widget.episodeNumber,
    session: widget.session,
    value: widget.value,
    onPlayPause: widget.onPlayPause,
    seekVisual: visual,
    onSeekPoint: _point,
    onSeekDrag: _point,
    onSeekRelease: () => releases++,
    onSeekCancel: () => fail('Unexpected cancellation'),
    onSeekRelative: _relative,
    onSeekKeyEvent: _key,
    playFocusNode: widget.playFocusNode,
    onBack: widget.onBack,
    onSelectEpisode: widget.onSelectEpisode,
    onSelectQuality: widget.onSelectQuality,
    onPreviousEpisode: widget.onPreviousEpisode,
    onNextEpisode: widget.onNextEpisode,
  );
}
