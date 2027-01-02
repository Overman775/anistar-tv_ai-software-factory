import 'package:lucide_icons_flutter/lucide_icons.dart';
import 'package:material_ui/material_ui.dart';

/// Decorative by default; an informative standalone icon receives a label.
class AppIcon extends StatelessWidget {
  const AppIcon(this.icon, {this.size, this.color, this.semanticLabel, super.key});

  final AppIconType icon;
  final double? size;
  final Color? color;
  final String? semanticLabel;

  @override
  Widget build(BuildContext context) {
    final theme = IconTheme.of(context);
    final extent = size ?? theme.size ?? 28;
    return Icon(icon.glyph, size: extent, color: color, semanticLabel: semanticLabel);
  }
}

/// The Lucide font glyph used by every functional application icon.
enum AppIconType {
  arrowDown('arrow-down', LucideIcons.arrowDown),
  arrowLeft('arrow-left', LucideIcons.arrowLeft),
  arrowUp('arrow-up', LucideIcons.arrowUp),
  audioLines('audio-lines', LucideIcons.audioLines),
  check('check', LucideIcons.check),
  chevronRight('chevron-right', LucideIcons.chevronRight),
  circleAlert('circle-alert', LucideIcons.circleExclamationPoint),
  eye('eye', LucideIcons.eye),
  eyeOff('eye-off', LucideIcons.eyeOff),
  fastForward('fast-forward', LucideIcons.fastForward),
  funnel('funnel', LucideIcons.funnel),
  heart('heart', LucideIcons.heart),
  heartMinus('heart-minus', LucideIcons.heartMinus),
  heartOff('heart-off', LucideIcons.heartOff),
  heartPlus('heart-plus', LucideIcons.heartPlus),
  home('house', LucideIcons.house),
  info('info', LucideIcons.info),
  layoutGrid('layout-grid', LucideIcons.layoutGrid),
  list('list', LucideIcons.list),
  listFilter('list-filter', LucideIcons.listFilter),
  listVideo('list-video', LucideIcons.listVideo),
  loaderCircle('loader-circle', LucideIcons.loaderCircle),
  logOut('log-out', LucideIcons.logOut),
  logIn('log-in', LucideIcons.logIn),
  pause('pause', LucideIcons.pause),
  play('play', LucideIcons.play),
  refresh('refresh-cw', LucideIcons.refreshCw),
  rewind('rewind', LucideIcons.rewind),
  rotateCcw('rotate-ccw', LucideIcons.rotateCcw),
  rotateCw('rotate-cw', LucideIcons.rotateCw),
  rotateSquare('rotate-cw-square', LucideIcons.rotateCwSquare),
  search('search', LucideIcons.search),
  settings2('settings-2', LucideIcons.settings2),
  share('share-2', LucideIcons.share2),
  skipBack('skip-back', LucideIcons.skipBack),
  skipForward('skip-forward', LucideIcons.skipForward),
  smartphone('smartphone', LucideIcons.smartphone),
  star('star', LucideIcons.star),
  user('user', LucideIcons.user),
  x('x', LucideIcons.x);

  const AppIconType(this.assetName, this.glyph);

  final String assetName;
  final IconData glyph;
}
