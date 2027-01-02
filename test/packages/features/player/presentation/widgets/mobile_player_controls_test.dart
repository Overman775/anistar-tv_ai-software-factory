// Golden matrix and callback observations intentionally reuse fixture state.
import 'package:anistar_tv/packages/features/player/domain/models/playback_quality.dart';
import 'package:anistar_tv/packages/features/player/domain/models/playback_session.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/mobile_player_controls.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_progress.dart';
import 'package:anistar_tv/packages/features/player/presentation/widgets/player_seek_bar.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';
import 'package:video_player/video_player.dart';

import '../../../../../support/test_app.dart';

final _session = PlaybackSession(
  manifestUri: Uri.parse('https://fixture.test/manifest.m3u8'),
  requestedQuality: PlaybackQuality.high,
  selectedQuality: PlaybackQuality.high,
  availableQualities: PlaybackQuality.values,
  episodes: const [],
);

void main() {
  testWidgets('touch controls expose transport, choices, back and rotation and clamp seek', (tester) async {
    final calls = <String>[];
    final seeks = <Duration>[];
    await pumpMobileApp(
      tester,
      MobilePlayerControlsTest(
        title: 'Аниме',
        episodeNumber: 2,
        session: _session,
        value: const VideoPlayerValue(duration: Duration(seconds: 24), position: Duration(seconds: 2), isPlaying: true),
        onPlayPause: () => calls.add('pause'),
        onSeek: seeks.add,
        onSelectEpisode: () => calls.add('episodes'),
        onSelectQuality: () => calls.add('quality'),
        onPreviousEpisode: () => calls.add('previous'),
        onNextEpisode: () => calls.add('next'),
        onRotate: () => calls.add('rotate'),
        onBack: () => calls.add('back'),
      ),
    );
    final play = find.byKey(const ValueKey('player-play'));
    final playButton = tester.widget<AppButton>(play);
    expect(playButton.variant, AppButtonVariant.primary);
    expect(playButton.minHeight, 64);
    expect(tester.getSize(play), const Size(64, 64));
    expect(tester.getSize(find.byKey(const ValueKey('player-back'))).shortestSide, greaterThanOrEqualTo(48));
    await tester.tap(find.byKey(const ValueKey('player-rewind')));
    expect(seeks.last, Duration.zero);
    await tester.tap(find.byKey(const ValueKey('player-forward')));
    expect(seeks.last, const Duration(seconds: 12));
    for (final key in ['play', 'episodes', 'quality', 'previous-episode', 'next-episode', 'rotate', 'back']) {
      final finder = find.byKey(ValueKey('player-$key'));
      final rect = tester.getRect(finder);
      expect(rect.width, greaterThanOrEqualTo(48));
      expect(rect.height, greaterThanOrEqualTo(48));
      await tester.tap(finder);
    }
    expect(calls, ['pause', 'episodes', 'quality', 'previous', 'next', 'rotate', 'back']);
    await tester.tapAt(tester.getCenter(find.byType(PlayerSeekBar)));
    expect(seeks.last.inSeconds, closeTo(12, 1));
    expect(tester.takeException(), isNull);
  });

  testWidgets('track drag fades center controls and blocks taps without moving layout', (tester) async {
    var presses = 0;
    await pumpMobileApp(
      tester,
      MobilePlayerControlsTest(
        title: 'Аниме',
        episodeNumber: 1,
        session: _session,
        value: const VideoPlayerValue(duration: Duration(seconds: 90), isPlaying: true),
        onPlayPause: () => presses++,
        onSeek: (_) => fail('Unexpected seek'),
      ),
    );
    final fixture = tester.state<_MobilePlayerControlsTestState>(find.byType(MobilePlayerControlsTest));
    final play = find.byKey(const ValueKey('player-play'));
    final before = tester.getRect(play);
    fixture.visual.value = const PlayerSeekVisual(
      duration: Duration(seconds: 90),
      target: Duration(seconds: 30),
      shown: Duration(seconds: 30),
      buffered: Duration.zero,
      scrubbing: true,
    );
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 200));
    final opacity = find.ancestor(of: play, matching: find.byType(AnimatedOpacity));
    expect(tester.widgetList<AnimatedOpacity>(opacity).any((widget) => widget.opacity == 0), isTrue);
    expect(tester.getRect(play), before);
    await tester.tap(play, warnIfMissed: false);
    expect(presses, 0);
    fixture.visual.value = const PlayerSeekVisual(
      duration: Duration(seconds: 90),
      target: Duration(seconds: 30),
      shown: Duration(seconds: 30),
      buffered: Duration.zero,
    );
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 200));
    await tester.tap(play);
    expect(presses, 1);
  });

  for (final profile in [GoldenProfile.phonePortrait, GoldenProfile.phoneLandscape]) {
    for (final textScale in GoldenTextScale.values) {
      testWidgets(
        'mobile player ${profile.name}${textScale == GoldenTextScale.large ? ' 200%' : ''} fits and keeps all actions visible',
        (tester) async {
          final calls = <String>[];
          final seeks = <Duration>[];
          await testScreenGolden(
            tester,
            'mobile_player',
            profile: profile,
            textScale: textScale,
            screen: MobilePlayerControlsTest(
              title: 'Очень длинное название сериала для проверки доступности управления',
              episodeNumber: 24,
              session: _session,
              value: const VideoPlayerValue(
                duration: Duration(minutes: 24),
                position: Duration(minutes: 10),
                isPlaying: true,
              ),
              onPlayPause: () => calls.add('pause'),
              onSeek: seeks.add,
              onSelectEpisode: () => calls.add('episodes'),
              onSelectQuality: () => calls.add('quality'),
              onPreviousEpisode: () => calls.add('previous'),
              onNextEpisode: () => calls.add('next'),
              onRotate: () => calls.add('rotate'),
              onBack: () => calls.add('back'),
            ),
            prepare: (tester) async {
              await tester.pumpAndSettle();
              expect(tester.takeException(), isNull);
              final play = tester.getRect(find.byKey(const ValueKey('player-play')));
              final back = tester.getRect(find.byKey(const ValueKey('player-back')));
              final timeline = tester.getRect(find.byKey(const ValueKey('player-timeline')));
              expect(play.top, greaterThanOrEqualTo(back.bottom));
              expect(play.bottom, lessThanOrEqualTo(timeline.top));
            },
          );
          for (final key in ['play', 'episodes', 'quality', 'previous-episode', 'next-episode', 'rotate', 'back']) {
            await tester.tap(find.byKey(ValueKey('player-$key')));
          }
          expect(calls, ['pause', 'episodes', 'quality', 'previous', 'next', 'rotate', 'back']);
          await tester.tapAt(tester.getCenter(find.byKey(const ValueKey('player-timeline'))));
          expect(seeks, isNotEmpty);
          expect(seeks.last.inSeconds, closeTo(12 * 60, 1));
        },
        tags: ['golden'],
      );
    }
  }
}

class MobilePlayerControlsTest extends StatefulWidget {
  const MobilePlayerControlsTest({
    required this.title,
    required this.episodeNumber,
    required this.session,
    required this.value,
    required this.onPlayPause,
    required this.onSeek,
    this.onSelectEpisode,
    this.onSelectQuality,
    this.onPreviousEpisode,
    this.onNextEpisode,
    this.onRotate,
    this.onBack,
    super.key,
  });
  final String title;
  final int episodeNumber;
  final PlaybackSession session;
  final VideoPlayerValue value;
  final VoidCallback onPlayPause;
  final ValueChanged<Duration> onSeek;
  final VoidCallback? onSelectEpisode;
  final VoidCallback? onSelectQuality;
  final VoidCallback? onPreviousEpisode;
  final VoidCallback? onNextEpisode;
  final VoidCallback? onRotate;
  final VoidCallback? onBack;

  @override
  State<MobilePlayerControlsTest> createState() => _MobilePlayerControlsTestState();
}

class _MobilePlayerControlsTestState extends State<MobilePlayerControlsTest> {
  late final ValueNotifier<PlayerSeekVisual> visual = ValueNotifier(
    PlayerSeekVisual(
      duration: widget.value.duration,
      target: widget.value.position,
      shown: widget.value.position,
      buffered: playerBufferedAt(widget.value.buffered, widget.value.position, widget.value.duration),
    ),
  );
  int releases = 0;
  void _point(double seconds) =>
      widget.onSeek(Duration(microseconds: (seconds * Duration.microsecondsPerSecond).round()));
  void _relative(Duration offset) {
    final micros = (widget.value.position + offset).inMicroseconds.clamp(0, widget.value.duration.inMicroseconds);
    widget.onSeek(Duration(microseconds: micros));
  }

  @override
  void dispose() {
    visual.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => MobilePlayerControls(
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
    onBack: widget.onBack,
    onSelectEpisode: widget.onSelectEpisode,
    onSelectQuality: widget.onSelectQuality,
    onPreviousEpisode: widget.onPreviousEpisode,
    onNextEpisode: widget.onNextEpisode,
    onRotate: widget.onRotate,
  );
}
