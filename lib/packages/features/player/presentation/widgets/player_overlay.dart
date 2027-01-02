import 'dart:math' as math;

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';
import 'package:sizer/sizer.dart';
import 'package:ui_kit/ui_kit.dart';
import 'package:video_player/video_player.dart';

import '../../domain/models/playback_session.dart';
import '../playback_quality_label.dart';
import 'player_control_button.dart';
import 'player_progress.dart';
import 'player_seek_bar.dart';

class PlayerOverlay extends StatefulWidget {
  const PlayerOverlay({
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
    this.onSeekKeyEvent,
    this.onSelectQuality,
    this.onSelectEpisode,
    this.onPreviousEpisode,
    this.onNextEpisode,
    this.onBack,
    this.onReturnToVideo,
    this.episodesFocusNode,
    this.timelineFocusNode,
    this.qualityFocusNode,
    this.onArmSeek,
    this.backFocusNode,
    this.playFocusNode,
    super.key,
  });

  final ValueListenable<PlayerSeekVisual> seekVisual;
  final ValueChanged<double> onSeekPoint;
  final ValueChanged<double> onSeekDrag;
  final VoidCallback onSeekRelease;
  final VoidCallback onSeekCancel;
  final bool Function(KeyEvent)? onSeekKeyEvent;
  final ValueChanged<Duration> onSeekRelative;
  final int episodeNumber;
  final String? episodeLabel;
  final VoidCallback? onPreviousEpisode;
  final VoidCallback? onNextEpisode;
  final VoidCallback? onBack;
  final VoidCallback? onReturnToVideo;
  final FocusNode? episodesFocusNode;
  final FocusNode? timelineFocusNode;
  final FocusNode? qualityFocusNode;
  final void Function(LogicalKeyboardKey, FocusNode)? onArmSeek;
  final FocusNode? backFocusNode;
  final FocusNode? playFocusNode;
  final VoidCallback onPlayPause;
  final VoidCallback? onSelectQuality;
  final VoidCallback? onSelectEpisode;
  final PlaybackSession session;
  final String title;
  final VideoPlayerValue value;

  @override
  State<PlayerOverlay> createState() => _PlayerOverlayState();
}

class _PlayerOverlayState extends State<PlayerOverlay> {
  final _timeline = FocusNode(debugLabel: 'Позиция видео');
  int _centerIndex = 1;
  final _back = FocusNode(debugLabel: 'К сериям');
  final _quality = FocusNode(debugLabel: 'Качество');
  final _episodes = FocusNode(debugLabel: 'Серии');
  final _rewind = FocusNode(debugLabel: 'Назад на 10 секунд');
  final _play = FocusNode(debugLabel: 'Пауза / воспроизведение');
  final _previousEpisode = FocusNode(debugLabel: 'Предыдущая серия');
  final _nextEpisode = FocusNode(debugLabel: 'Следующая серия');
  final _forward = FocusNode(debugLabel: 'Вперёд на 10 секунд');

  bool _timelineFocused = false;

  @override
  void initState() {
    super.initState();
    widget.seekVisual.addListener(_onSeekAvailabilityChanged);
  }

  @override
  void didUpdateWidget(covariant PlayerOverlay oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.seekVisual != widget.seekVisual) {
      oldWidget.seekVisual.removeListener(_onSeekAvailabilityChanged);
      widget.seekVisual.addListener(_onSeekAvailabilityChanged);
      _onSeekAvailabilityChanged();
    }
  }

  void _onSeekAvailabilityChanged() {
    final timeline = widget.timelineFocusNode ?? _timeline;
    if (!widget.seekVisual.value.enabled && timeline.hasPrimaryFocus) {
      (widget.playFocusNode ?? _play).requestFocus();
    }
  }

  void _onTimelineFocusChanged(bool focused) => setState(() => _timelineFocused = focused);

  KeyEventResult _handleNavigation(FocusNode node, KeyEvent event) {
    final timeline = widget.timelineFocusNode ?? _timeline;
    final back = widget.backFocusNode ?? _back;
    final episodes = widget.episodesFocusNode ?? _episodes;
    final center = [_rewind, widget.playFocusNode ?? _play, _forward];
    final top = <FocusNode>[
      if (widget.onBack != null) back,
      if (widget.onSelectEpisode != null) episodes,
      if (widget.onSelectQuality != null) widget.qualityFocusNode ?? _quality,
    ];
    final neighbors = <FocusNode>[
      if (widget.onPreviousEpisode != null) _previousEpisode,
      if (widget.onNextEpisode != null) _nextEpisode,
    ];
    final current = FocusManager.instance.primaryFocus;
    final timelineEnabled = widget.seekVisual.value.enabled;
    if (current == null) return KeyEventResult.ignored;
    final key = event.logicalKey;
    if (timelineEnabled &&
        current == timeline &&
        (key == LogicalKeyboardKey.arrowLeft || key == LogicalKeyboardKey.arrowRight)) {
      if (widget.onSeekKeyEvent != null) {
        widget.onSeekKeyEvent?.call(event);
      } else if (event is KeyDownEvent) {
        _seekRelative(Duration(seconds: key == LogicalKeyboardKey.arrowRight ? 10 : -10));
      }
      return KeyEventResult.handled;
    }
    if (timelineEnabled &&
        current == timeline &&
        (key == LogicalKeyboardKey.enter ||
            key == LogicalKeyboardKey.select ||
            key == LogicalKeyboardKey.space ||
            key == LogicalKeyboardKey.gameButtonA)) {
      if (event is KeyDownEvent) widget.onPlayPause();
      return KeyEventResult.handled;
    }
    if (key != LogicalKeyboardKey.arrowLeft &&
        key != LogicalKeyboardKey.arrowRight &&
        key != LogicalKeyboardKey.arrowUp &&
        key != LogicalKeyboardKey.arrowDown)
      return KeyEventResult.ignored;
    if (event is! KeyDownEvent && event is! KeyRepeatEvent) return KeyEventResult.handled;
    FocusNode? target;
    if (top.contains(current)) {
      if (key == LogicalKeyboardKey.arrowDown) {
        target = center[_centerIndex];
      } else if (key == LogicalKeyboardKey.arrowLeft || key == LogicalKeyboardKey.arrowRight) {
        final index = top.indexOf(current);
        target = top[(index + (key == LogicalKeyboardKey.arrowRight ? 1 : -1)).clamp(0, top.length - 1)];
      }
    } else if (center.contains(current)) {
      final index = center.indexOf(current);
      _centerIndex = index;
      if (key == LogicalKeyboardKey.arrowDown) {
        if (timelineEnabled) {
          target = timeline;
        } else if (neighbors.isNotEmpty) {
          target = neighbors.first;
        } else {
          target = current;
        }
      } else if (key == LogicalKeyboardKey.arrowUp && top.isNotEmpty) {
        final preferred = [back, episodes, widget.qualityFocusNode ?? _quality][index];
        target = top.contains(preferred) ? preferred : top[index.clamp(0, top.length - 1)];
      } else if (key == LogicalKeyboardKey.arrowLeft || key == LogicalKeyboardKey.arrowRight) {
        _centerIndex = (index + (key == LogicalKeyboardKey.arrowRight ? 1 : -1)).clamp(0, center.length - 1);
        target = center[_centerIndex];
        if (event is KeyDownEvent && (_centerIndex == 0 || _centerIndex == 2)) {
          widget.onArmSeek?.call(key, target);
        }
      }
    } else if (current == timeline) {
      if (key == LogicalKeyboardKey.arrowUp) target = center[_centerIndex];
      if (key == LogicalKeyboardKey.arrowDown && neighbors.isNotEmpty) target = neighbors.first;
    } else if (neighbors.contains(current)) {
      if (key == LogicalKeyboardKey.arrowUp) {
        target = timelineEnabled ? timeline : center[_centerIndex];
      } else if (key == LogicalKeyboardKey.arrowLeft || key == LogicalKeyboardKey.arrowRight) {
        final index = neighbors.indexOf(current);
        target = neighbors[(index + (key == LogicalKeyboardKey.arrowRight ? 1 : -1)).clamp(0, neighbors.length - 1)];
      }
    } else {
      return KeyEventResult.ignored;
    }
    if (target != null) {
      if (target.canRequestFocus) {
        target.requestFocus();
      } else {
        final pendingTarget = target;
        WidgetsBinding.instance
          ..addPostFrameCallback((_) {
            if (mounted &&
                (ModalRoute.of(context)?.isCurrent ?? true) &&
                FocusManager.instance.primaryFocus == current &&
                pendingTarget.context != null &&
                pendingTarget.canRequestFocus) {
              pendingTarget.requestFocus();
            }
          })
          ..scheduleFrame();
      }
    }
    return KeyEventResult.handled;
  }

  void _seekBackward() => widget.onSeekRelative(const Duration(seconds: -10));

  void _seekForward() => widget.onSeekRelative(const Duration(seconds: 10));

  void _seekRelative(Duration offset) => widget.onSeekRelative(offset);

  @override
  void dispose() {
    widget.seekVisual.removeListener(_onSeekAvailabilityChanged);
    for (final node in [
      _back,
      _quality,
      _episodes,
      _rewind,
      _play,
      _forward,
      _previousEpisode,
      _nextEpisode,
      _timeline,
    ]) {
      node.dispose();
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final selectedQuality = widget.session.selectedQuality;
    final value = widget.value;
    final pad = 4.45.h.clamp(24.0, 32.0);
    final gap = AppSpacing.adaptiveTvControlGap;
    final groupGap = 2.23.h.clamp(12.0, 16.0);
    final glyph = 4.17.vmin.clamp(24.0, 30.0);
    final titleStyle = AppTypography.playerTitleOf(context)?.copyWith(color: AppPalette.playerText);
    final episodeStyle = AppTypography.playerEpisodeOf(context)?.copyWith(color: AppPalette.playerMuted);
    final timeStyle = AppTypography.playerTimeOf(context)
        ?.copyWith(color: AppPalette.playerText, fontFeatures: const [FontFeature.tabularFigures()]);
    final seekBar = PlayerSeekBar(
      key: const ValueKey('player-timeline'),
      value: widget.seekVisual,
      onPoint: widget.onSeekPoint,
      onDrag: widget.onSeekDrag,
      onRelease: widget.onSeekRelease,
      onCancel: widget.onSeekCancel,
      onIncrease: _seekForward,
      onDecrease: _seekBackward,
      focused: _timelineFocused,
      tvScale: math
          .min(MediaQuery.sizeOf(context).width / 1280, MediaQuery.sizeOf(context).height / 720)
          .clamp(.91, 2.0),
    );

    return Focus(
      canRequestFocus: false,
      onKeyEvent: _handleNavigation,
      child: DecoratedBox(
        decoration: const BoxDecoration(
          gradient: LinearGradient(
            begin: Alignment.topCenter,
            end: Alignment.bottomCenter,
            colors: [AppPalette.playerShadeTop, Colors.transparent, Colors.transparent, AppPalette.playerShadeBottom],
            stops: [0, 0.32, 0.54, 1],
          ),
        ),
        child: SafeArea(
          minimum: EdgeInsets.all(pad),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Row(
                children: [
                  if (widget.onBack != null)
                    PlayerControlButton(
                      buttonKey: 'player-back',
                      size: PlayerControlSize.back,
                      label: 'К сериям',
                      focusNode: widget.backFocusNode ?? _back,
                      onPressed: widget.onBack,
                      child: AppIcon(AppIconType.arrowLeft, size: glyph),
                    ),
                  SizedBox(width: groupGap),
                  Expanded(
                    child: Column(
                      crossAxisAlignment: CrossAxisAlignment.start,
                      children: [
                        Text(widget.title, maxLines: 1, overflow: TextOverflow.ellipsis, style: titleStyle),
                        Text(
                          widget.episodeLabel ?? 'Серия ${widget.episodeNumber}',
                          maxLines: 1,
                          overflow: TextOverflow.ellipsis,
                          style: episodeStyle,
                        ),
                      ],
                    ),
                  ),
                  if (widget.onSelectEpisode != null)
                    PlayerControlButton(
                      buttonKey: 'player-episodes',
                      label: 'Серии',
                      focusNode: widget.episodesFocusNode ?? _episodes,
                      onPressed: widget.onSelectEpisode,
                      child: AppIcon(AppIconType.listVideo, size: glyph),
                    ),
                  if (widget.onSelectQuality != null)
                    PlayerControlButton(
                      buttonKey: 'player-quality',
                      label: 'Качество: ${selectedQuality.label}',
                      focusNode: widget.qualityFocusNode ?? _quality,
                      onPressed: widget.onSelectQuality,
                      child: Text(selectedQuality.shortLabel),
                    ),
                ],
              ),
              const Spacer(),
              ValueListenableBuilder<PlayerSeekVisual>(
                valueListenable: widget.seekVisual,
                builder: (context, current, child) => ExcludeFocus(
                  excluding: current.scrubbing,
                  child: IgnorePointer(
                    ignoring: current.scrubbing,
                    child: Opacity(opacity: current.scrubbing ? 0 : 1, child: child),
                  ),
                ),
                child: Row(
                  mainAxisAlignment: MainAxisAlignment.center,
                  children: [
                    PlayerControlButton(
                      buttonKey: 'player-rewind',
                      size: PlayerControlSize.seek,
                      label: 'Назад на 10 секунд',
                      focusNode: _rewind,
                      onPressed: _seekBackward,
                      child: AppIcon(AppIconType.rotateCcw, size: glyph),
                    ),
                    SizedBox(width: gap),
                    PlayerControlButton(
                      buttonKey: 'player-play',
                      label: value.isPlaying ? 'Пауза' : 'Воспроизвести',
                      focusNode: widget.playFocusNode ?? _play,
                      onPressed: widget.onPlayPause,
                      primary: true,
                      child: AppIcon(value.isPlaying ? AppIconType.pause : AppIconType.play, size: glyph),
                    ),
                    SizedBox(width: gap),
                    PlayerControlButton(
                      buttonKey: 'player-forward',
                      size: PlayerControlSize.seek,
                      label: 'Вперёд на 10 секунд',
                      focusNode: _forward,
                      onPressed: _seekForward,
                      child: AppIcon(AppIconType.rotateCw, size: glyph),
                    ),
                  ],
                ),
              ),
              SizedBox(height: gap),
              ValueListenableBuilder<PlayerSeekVisual>(
                valueListenable: widget.seekVisual,
                builder: (context, visual, _) => Focus(
                  canRequestFocus: visual.enabled,
                  focusNode: widget.timelineFocusNode ?? _timeline,
                  onFocusChange: _onTimelineFocusChanged,
                  child: seekBar,
                ),
              ),
              Row(
                children: [
                  if (value.isBuffering) ...[const PlayerBufferIndicator(), SizedBox(width: gap)],
                  ValueListenableBuilder<PlayerSeekVisual>(
                    valueListenable: widget.seekVisual,
                    builder: (context, current, _) => Text(
                      '${formatPlayerTime(current.target, duration: current.duration)} / ${formatPlayerTime(current.duration, duration: current.duration)}',
                      maxLines: 1,
                      softWrap: false,
                      style: timeStyle,
                    ),
                  ),
                ],
              ),
              if (widget.onPreviousEpisode != null || widget.onNextEpisode != null)
                Row(
                  mainAxisAlignment: MainAxisAlignment.center,
                  children: [
                    if (widget.onPreviousEpisode != null)
                      PlayerControlButton(
                        buttonKey: 'player-previous-episode',
                        label: 'Предыдущая серия',
                        focusNode: _previousEpisode,
                        onPressed: widget.onPreviousEpisode,
                        child: AppIcon(AppIconType.skipBack, size: glyph),
                      ),
                    if (widget.onPreviousEpisode != null && widget.onNextEpisode != null) SizedBox(width: gap),
                    if (widget.onNextEpisode != null)
                      PlayerControlButton(
                        buttonKey: 'player-next-episode',
                        label: 'Следующая серия',
                        focusNode: _nextEpisode,
                        onPressed: widget.onNextEpisode,
                        child: AppIcon(AppIconType.skipForward, size: glyph),
                      ),
                  ],
                ),
            ],
          ),
        ),
      ),
    );
  }
}
