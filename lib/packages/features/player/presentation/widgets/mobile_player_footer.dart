import 'package:flutter/foundation.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';
import 'package:video_player/video_player.dart';

import 'player_control_button.dart';
import 'player_progress.dart';
import 'player_seek_bar.dart';

class MobilePlayerFooter extends StatelessWidget {
  const MobilePlayerFooter({
    required this.value,
    required this.seekVisual,
    required this.onSeekPoint,
    required this.onSeekDrag,
    required this.onSeekRelease,
    required this.onSeekCancel,
    required this.onSeekRelative,
    this.onPreviousEpisode,
    this.onNextEpisode,
    super.key,
  });

  final ValueListenable<PlayerSeekVisual> seekVisual;
  final ValueChanged<double> onSeekPoint;
  final ValueChanged<double> onSeekDrag;
  final VoidCallback onSeekRelease;
  final VoidCallback onSeekCancel;
  final ValueChanged<Duration> onSeekRelative;
  final VideoPlayerValue value;
  final VoidCallback? onPreviousEpisode;
  final VoidCallback? onNextEpisode;

  @override
  Widget build(BuildContext context) => Column(
    mainAxisSize: MainAxisSize.min,
    children: [
      PlayerSeekBar(
        key: const ValueKey('player-timeline'),
        value: seekVisual,
        onPoint: onSeekPoint,
        onDrag: onSeekDrag,
        onRelease: onSeekRelease,
        onCancel: onSeekCancel,
        isTv: false,
        onIncrease: () => onSeekRelative(const Duration(seconds: 10)),
        onDecrease: () => onSeekRelative(const Duration(seconds: -10)),
      ),
      Row(
        children: [
          if (onPreviousEpisode != null) ...[
            PlayerControlButton(
              buttonKey: 'player-previous-episode',
              label: 'Предыдущая серия',
              onPressed: onPreviousEpisode,
              child: const AppIcon(AppIconType.skipBack),
            ),
            const SizedBox(width: AppSpacing.sm),
          ],
          if (onNextEpisode != null) ...[
            PlayerControlButton(
              buttonKey: 'player-next-episode',
              label: 'Следующая серия',
              onPressed: onNextEpisode,
              child: const AppIcon(AppIconType.skipForward),
            ),
            const SizedBox(width: AppSpacing.sm),
          ],
          if (value.isBuffering) ...[const PlayerBufferIndicator(), const SizedBox(width: AppSpacing.sm)],
          Expanded(
            child: ValueListenableBuilder<PlayerSeekVisual>(
              valueListenable: seekVisual,
              builder: (context, current, _) => Text(
                '${formatPlayerTime(current.target, duration: current.duration)} / ${formatPlayerTime(current.duration, duration: current.duration)}',
                maxLines: 2,
                overflow: TextOverflow.ellipsis,
                textAlign: TextAlign.end,
                style: Theme.of(context).textTheme.bodyLarge
                    ?.copyWith(color: AppPalette.playerText, fontFeatures: const [FontFeature.tabularFigures()]),
              ),
            ),
          ),
        ],
      ),
    ],
  );
}
