import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';
import 'package:video_player/video_player.dart';

import '../../domain/models/playback_session.dart';
import 'mobile_player_controls.dart';
import 'player_overlay.dart';
import 'player_retry_view.dart';
import 'player_seek_bar.dart';

class PlayerView extends StatefulWidget {
  const PlayerView({
    required this.controller,
    required this.controlsVisible,
    required this.episodeNumber,
    required this.onPlayPause,
    required this.onSelectQuality,
    required this.onSelectEpisode,
    required this.onRetry,
    required this.onShowControls,
    required this.session,
    required this.title,
    required this.seekVisual,
    required this.onSeekPoint,
    required this.onSeekDrag,
    required this.onSeekRelease,
    required this.onSeekCancel,
    required this.onSeekRelative,
    this.onVideoTapAt,
    this.onSeekKeyEvent,
    this.onRotate,
    this.onPreviousEpisode,
    this.onNextEpisode,
    this.onBack,
    this.onReturnToVideo,
    this.episodesFocusNode,
    this.timelineFocusNode,
    this.qualityFocusNode,
    this.onArmSeek,
    this.controlsFocusNode,
    this.backFocusNode,
    this.playFocusNode,
    super.key,
  });

  final ValueListenable<PlayerSeekVisual> seekVisual;
  final ValueChanged<double> onSeekPoint;
  final ValueChanged<double> onSeekDrag;
  final VoidCallback onSeekRelease;
  final VoidCallback onSeekCancel;
  final void Function(TapUpDetails, Rect)? onVideoTapAt;
  final bool Function(KeyEvent)? onSeekKeyEvent;
  final VoidCallback? onRotate;
  final VideoPlayerController controller;
  final VoidCallback? onPreviousEpisode;
  final VoidCallback? onNextEpisode;
  final VoidCallback? onBack;
  final VoidCallback? onReturnToVideo;
  final FocusNode? episodesFocusNode;
  final FocusNode? timelineFocusNode;
  final FocusNode? qualityFocusNode;
  final void Function(LogicalKeyboardKey, FocusNode)? onArmSeek;
  final FocusNode? controlsFocusNode;
  final FocusNode? backFocusNode;
  final FocusNode? playFocusNode;
  final bool controlsVisible;
  final int episodeNumber;
  final VoidCallback onPlayPause;
  final VoidCallback onSelectQuality;
  final VoidCallback onSelectEpisode;
  final VoidCallback onRetry;
  final ValueChanged<Duration> onSeekRelative;
  final VoidCallback onShowControls;
  final PlaybackSession session;
  final String title;

  @override
  State<PlayerView> createState() => _PlayerViewState();
}

class _PlayerViewState extends State<PlayerView> {
  late VideoPlayerValue _value;

  @override
  void initState() {
    super.initState();
    _value = widget.controller.value;
    widget.controller.addListener(_onValueChanged);
  }

  void _onValueChanged() {
    final next = widget.controller.value;
    final rebuild =
        next.isPlaying != _value.isPlaying ||
        next.isCompleted != _value.isCompleted ||
        next.isBuffering != _value.isBuffering ||
        next.errorDescription != _value.errorDescription ||
        next.isInitialized != _value.isInitialized ||
        next.aspectRatio != _value.aspectRatio;
    // Keep the latest timeline for reveal, without rebuilding invisible controls.
    if (rebuild) {
      setState(() => _value = next);
    } else {
      _value = next;
    }
  }

  @override
  void didUpdateWidget(covariant PlayerView oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.controller != widget.controller) {
      oldWidget.controller.removeListener(_onValueChanged);
      widget.controller.addListener(_onValueChanged);
    }
    _value = widget.controller.value;
  }

  @override
  void dispose() {
    widget.controller.removeListener(_onValueChanged);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final value = _value;
    final selected = widget.session.episodes
        .where((episode) => episode.key != null && episode.key == widget.session.selectedEpisodeKey)
        .firstOrNull;
    var episodeLabel = 'Серия ${widget.episodeNumber}';
    if (selected != null) {
      final numberText = selected.numberText;
      episodeLabel = numberText == null ? selected.title : 'Серия $numberText';
    }
    if (value.hasError) {
      return PlayerRetryView(
        icon: AppIconType.circleAlert,
        title: 'Воспроизведение прервано',
        message: 'Не удалось продолжить поток. Повторите попытку или выберите другое качество.',
        onRetry: widget.onRetry,
        onBack: widget.onBack,
      );
    }
    final aspectRatio = value.aspectRatio == 0 ? 16 / 9 : value.aspectRatio;

    return LayoutBuilder(
      builder: (context, constraints) {
        final viewport = Size(constraints.maxWidth, constraints.maxHeight);
        final fitted = applyBoxFit(BoxFit.contain, Size(aspectRatio, 1), viewport).destination;
        final frame = Alignment.center.inscribe(fitted, Offset.zero & viewport);
        return GestureDetector(
          behavior: HitTestBehavior.opaque,
          onTapUp: (details) {
            final callback = widget.onVideoTapAt;
            if (!AppLayoutScope.isTvOf(context) && callback != null) {
              callback(details, frame);
            } else {
              widget.onShowControls();
            }
          },
          child: Stack(
            fit: StackFit.expand,
            children: [
              Center(
                child: AspectRatio(aspectRatio: aspectRatio, child: VideoPlayer(widget.controller)),
              ),
              AnimatedOpacity(
                opacity: widget.controlsVisible ? 1 : 0,
                duration: AppMotion.durationOf(context, AppMotion.fast),
                child: IgnorePointer(
                  ignoring: !widget.controlsVisible,
                  child: ExcludeSemantics(
                    excluding: !widget.controlsVisible,
                    child: ExcludeFocus(
                      excluding: !widget.controlsVisible,
                      child: Focus(
                        focusNode: widget.controlsFocusNode,
                        skipTraversal: true,
                        child: !AppLayoutScope.isTvOf(context)
                            ? MobilePlayerControls(
                                title: widget.title,
                                episodeNumber: widget.episodeNumber,
                                episodeLabel: episodeLabel,
                                session: widget.session,
                                value: value,
                                seekVisual: widget.seekVisual,
                                onSeekPoint: widget.onSeekPoint,
                                onSeekDrag: widget.onSeekDrag,
                                onSeekRelease: widget.onSeekRelease,
                                onSeekCancel: widget.onSeekCancel,
                                onPlayPause: widget.onPlayPause,
                                onSeekRelative: widget.onSeekRelative,
                                onBack: widget.onBack,
                                onRotate: widget.onRotate,
                                onSelectEpisode: widget.onSelectEpisode,
                                onSelectQuality: widget.onSelectQuality,
                                onPreviousEpisode: widget.onPreviousEpisode,
                                onNextEpisode: widget.onNextEpisode,
                              )
                            : PlayerOverlay(
                                onPreviousEpisode: widget.onPreviousEpisode,
                                onNextEpisode: widget.onNextEpisode,
                                onBack: widget.onBack,
                                onReturnToVideo: widget.onReturnToVideo,
                                episodesFocusNode: widget.episodesFocusNode,
                                timelineFocusNode: widget.timelineFocusNode,
                                qualityFocusNode: widget.qualityFocusNode,
                                onArmSeek: widget.onArmSeek,
                                backFocusNode: widget.backFocusNode,
                                playFocusNode: widget.playFocusNode,
                                title: widget.title,
                                episodeNumber: widget.episodeNumber,
                                episodeLabel: episodeLabel,
                                session: widget.session,
                                value: value,
                                onPlayPause: widget.onPlayPause,
                                onSelectQuality: widget.onSelectQuality,
                                onSelectEpisode: widget.onSelectEpisode,
                                onSeekRelative: widget.onSeekRelative,
                                seekVisual: widget.seekVisual,
                                onSeekPoint: widget.onSeekPoint,
                                onSeekDrag: widget.onSeekDrag,
                                onSeekRelease: widget.onSeekRelease,
                                onSeekCancel: widget.onSeekCancel,
                                onSeekKeyEvent: widget.onSeekKeyEvent,
                              ),
                      ),
                    ),
                  ),
                ),
              ),
            ],
          ),
        );
      },
    );
  }
}
