import 'package:flutter/foundation.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';
import 'package:video_player/video_player.dart';

import '../../domain/models/playback_session.dart';
import 'mobile_player_footer.dart';
import 'mobile_player_header.dart';
import 'mobile_player_tools.dart';
import 'mobile_player_transport.dart';
import 'player_seek_bar.dart';

/// Touch controls use the same playback commands as the television overlay.
class MobilePlayerControls extends StatelessWidget {
  const MobilePlayerControls({
    required this.title,
    required this.episodeNumber,
    required this.session,
    required this.value,
    required this.onPlayPause,
    required this.seekVisual,
    required this.onSeekPoint,
    required this.onSeekDrag,
    required this.onSeekRelease,
    required this.onSeekCancel,
    required this.onSeekRelative,
    this.episodeLabel,
    this.onBack,
    this.onSelectEpisode,
    this.onSelectQuality,
    this.onPreviousEpisode,
    this.onNextEpisode,
    this.onRotate,
    super.key,
  });

  final ValueListenable<PlayerSeekVisual> seekVisual;
  final ValueChanged<double> onSeekPoint;
  final ValueChanged<double> onSeekDrag;
  final VoidCallback onSeekRelease;
  final VoidCallback onSeekCancel;
  final String title;
  final int episodeNumber;
  final String? episodeLabel;
  final PlaybackSession session;
  final VideoPlayerValue value;
  final VoidCallback onPlayPause;
  final ValueChanged<Duration> onSeekRelative;
  final VoidCallback? onBack;
  final VoidCallback? onSelectEpisode;
  final VoidCallback? onSelectQuality;
  final VoidCallback? onPreviousEpisode;
  final VoidCallback? onNextEpisode;
  final VoidCallback? onRotate;

  void _seekRelative(int seconds) => onSeekRelative(Duration(seconds: seconds));

  void _seekBackward() => _seekRelative(-10);

  void _seekForward() => _seekRelative(10);

  Widget _header() => MobilePlayerHeader(
    title: title,
    episodeNumber: episodeNumber,
    episodeLabel: episodeLabel,
    onBack: onBack,
    onRotate: onRotate,
    tools: MobilePlayerTools(session: session, onSelectEpisode: onSelectEpisode, onSelectQuality: onSelectQuality),
  );

  Widget _transport() => ValueListenableBuilder<PlayerSeekVisual>(
    valueListenable: seekVisual,
    builder: (context, current, child) => IgnorePointer(
      ignoring: current.scrubbing,
      child: AnimatedOpacity(
        opacity: current.scrubbing ? 0 : 1,
        duration: AppMotion.durationOf(context, AppMotion.fast),
        child: child,
      ),
    ),
    child: MobilePlayerTransport(
      playing: value.isPlaying,
      onPlayPause: onPlayPause,
      onRewind: _seekBackward,
      onForward: _seekForward,
    ),
  );

  Widget _footer() => MobilePlayerFooter(
    seekVisual: seekVisual,
    onSeekPoint: onSeekPoint,
    onSeekDrag: onSeekDrag,
    onSeekRelease: onSeekRelease,
    onSeekCancel: onSeekCancel,
    onSeekRelative: onSeekRelative,
    value: value,
    onPreviousEpisode: onPreviousEpisode,
    onNextEpisode: onNextEpisode,
  );

  Widget _buildLayout(BuildContext context, BoxConstraints constraints) {
    final media = MediaQuery.of(context);
    final viewport = media.size;
    final ratio = value.aspectRatio > 0 ? value.aspectRatio : 16 / 9;
    final fitted = applyBoxFit(BoxFit.contain, Size(ratio, 1), viewport).destination;
    final frame = Alignment.center.inscribe(fitted, Offset.zero & viewport);
    final safeTop = media.padding.top > AppSpacing.sm ? media.padding.top : AppSpacing.sm;
    final safeBottom = media.padding.bottom > AppSpacing.sm ? media.padding.bottom : AppSpacing.sm;
    final topBand = (frame.top - safeTop).clamp(0.0, constraints.maxHeight);
    final bottomStart = (frame.bottom - safeTop).clamp(0.0, constraints.maxHeight);
    final bottomBand = constraints.maxHeight - bottomStart;
    final portraitBands = viewport.height > viewport.width && topBand >= 130 && bottomBand >= 130;
    if (portraitBands) {
      return Stack(
        clipBehavior: Clip.none,
        children: [
          Positioned(
            top: 0,
            left: 0,
            right: 0,
            height: topBand,
            child: SingleChildScrollView(child: _header()),
          ),
          Positioned(
            left: 0,
            right: 0,
            top: (frame.center.dy - safeTop - 32).clamp(0.0, constraints.maxHeight - 64),
            child: _transport(),
          ),
          Positioned(
            top: bottomStart,
            left: 0,
            right: 0,
            bottom: 0,
            child: SingleChildScrollView(
              child: ConstrainedBox(
                constraints: BoxConstraints(minHeight: bottomBand),
                child: Column(
                  mainAxisAlignment: MainAxisAlignment.end,
                  children: [
                    _footer(),
                    SizedBox(height: safeBottom > AppSpacing.sm ? 0 : AppSpacing.sm),
                  ],
                ),
              ),
            ),
          ),
        ],
      );
    }
    return SingleChildScrollView(
      child: ConstrainedBox(
        constraints: BoxConstraints(minHeight: constraints.maxHeight),
        child: Column(
          mainAxisAlignment: MainAxisAlignment.spaceBetween,
          children: [
            _header(),
            Padding(
              padding: const EdgeInsets.symmetric(vertical: AppSpacing.md),
              child: _transport(),
            ),
            _footer(),
          ],
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) => DecoratedBox(
    decoration: const BoxDecoration(
      gradient: LinearGradient(
        begin: Alignment.topCenter,
        end: Alignment.bottomCenter,
        colors: [AppPalette.playerShadeTop, Colors.transparent, Colors.transparent, AppPalette.playerShadeBottom],
        stops: [0, 0.32, 0.54, 1],
      ),
    ),
    child: SafeArea(
      minimum: const EdgeInsets.symmetric(horizontal: AppSpacing.md, vertical: AppSpacing.sm),
      child: LayoutBuilder(builder: _buildLayout),
    ),
  );
}
