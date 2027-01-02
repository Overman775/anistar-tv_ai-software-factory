import 'package:material_ui/material_ui.dart';

export 'app_motion.dart';
export 'app_sizes.dart';

/// Semantic colours shared by TV and touch surfaces.
abstract final class AppPalette {
  static const background = Color(0xFF0C0E14);
  static const backgroundElevated = Color(0xFF21232B);
  static const surface = Color(0xFF21232B);
  static const surfaceElevated = Color(0xFF21232B);
  static const catalogHorizon = Color(0xFF0C0E14);
  static const menuControl = Color(0xFF232630);
  static const focusSurface = Color(0xFF362435);
  static const focusSurfaceEnd = focusSurface;
  static const focusOutline = primary;
  static const focusGlow = Color(0x33FF94BC);
  static const primary = Color(0xFFFF94BC);
  static const primarySoft = Color(0xFFFF94BC);
  static const onPrimary = Color(0xFF24141C);
  static const accentSubtle = Color(0x10FF94BC);
  static const secondary = primary;
  static const success = Color(0xFFA9D4BC);
  static const warning = Color(0xFFE2CB9A);
  static const danger = Color(0xFFFFB7B0);
  static const textPrimary = Color(0xFFFAFAFA);
  static const textSecondary = Color(0xFFC4C5D0);
  static const outline = Color(0x16FFFFFF);
  static const media = Color(0xFF080C0D);
  static const mediaCaptionShade = Color(0xE6080C0D);
  static const badge = Color(0xA3101214);
  static const inspector = Color(0xE6101214);
  static const favoriteRibbon = badge;
  static const shadowStrong = Color(0x88000000);
  static const shadowSoft = Color(0x55000000);
  static const scrim = Color(0x99000000);
  static const scrimHeavy = Color(0xAA000000);
  static const playerBackground = Color(0xFF0D0F18);
  static const playerSurface = Color(0x9E0D0F18);
  static const playerText = Color(0xFFFAFAFA);
  static const playerMuted = Color(0xFFC4C5D0);
  static const playerOnLight = Color(0xFF121517);
  static const playerShadeTop = Color(0xC2000000);
  static const playerShadeBottom = Color(0xE0000000);
}
