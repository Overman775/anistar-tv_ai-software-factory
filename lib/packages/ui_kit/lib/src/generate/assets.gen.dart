// dart format width=120

/// GENERATED CODE - DO NOT MODIFY BY HAND
/// *****************************************************
///  FlutterGen
/// *****************************************************

// coverage:ignore-file
// ignore_for_file: type=lint
// ignore_for_file: deprecated_member_use,directives_ordering,implicit_dynamic_list_literal,unnecessary_import

import 'package:flutter/widgets.dart';

class $AssetsFontsGen {
  const $AssetsFontsGen();

  /// File path: assets/fonts/Manrope-400.ttf
  String get manrope400 => 'packages/ui_kit/assets/fonts/Manrope-400.ttf';

  /// File path: assets/fonts/Manrope-500.ttf
  String get manrope500 => 'packages/ui_kit/assets/fonts/Manrope-500.ttf';

  /// File path: assets/fonts/Manrope-600.ttf
  String get manrope600 => 'packages/ui_kit/assets/fonts/Manrope-600.ttf';

  /// File path: assets/fonts/Manrope-700.ttf
  String get manrope700 => 'packages/ui_kit/assets/fonts/Manrope-700.ttf';

  /// File path: assets/fonts/Manrope-800.ttf
  String get manrope800 => 'packages/ui_kit/assets/fonts/Manrope-800.ttf';

  /// File path: assets/fonts/Manrope-OFL.txt
  String get manropeOFL => 'packages/ui_kit/assets/fonts/Manrope-OFL.txt';

  /// List of all assets
  List<String> get values => [manrope400, manrope500, manrope600, manrope700, manrope800, manropeOFL];
}

class $AssetsImagesGen {
  const $AssetsImagesGen();

  /// File path: assets/images/anistar_launcher.png
  AssetGenImage get anistarLauncher => const AssetGenImage('assets/images/anistar_launcher.png');

  /// File path: assets/images/anistar_logo.png
  AssetGenImage get anistarLogo => const AssetGenImage('assets/images/anistar_logo.png');

  /// File path: assets/images/anistar_tv_banner.png
  AssetGenImage get anistarTvBanner => const AssetGenImage('assets/images/anistar_tv_banner.png');

  /// List of all assets
  List<AssetGenImage> get values => [anistarLauncher, anistarLogo, anistarTvBanner];
}

abstract final class Assets {
  static const String package = 'ui_kit';

  static const $AssetsFontsGen fonts = $AssetsFontsGen();
  static const $AssetsImagesGen images = $AssetsImagesGen();
}

class AssetGenImage {
  const AssetGenImage(this._assetName, {this.size, this.flavors = const {}, this.animation});

  final String _assetName;

  static const String package = 'ui_kit';

  final Size? size;
  final Set<String> flavors;
  final AssetGenImageAnimation? animation;

  Image image({
    Key? key,
    AssetBundle? bundle,
    ImageFrameBuilder? frameBuilder,
    ImageErrorWidgetBuilder? errorBuilder,
    String? semanticLabel,
    bool excludeFromSemantics = false,
    double? scale,
    double? width,
    double? height,
    Color? color,
    Animation<double>? opacity,
    BlendMode? colorBlendMode,
    BoxFit? fit,
    AlignmentGeometry alignment = Alignment.center,
    ImageRepeat repeat = ImageRepeat.noRepeat,
    Rect? centerSlice,
    bool matchTextDirection = false,
    bool gaplessPlayback = true,
    bool isAntiAlias = false,
    @Deprecated('Do not specify package for a generated library asset') String? package = package,
    FilterQuality filterQuality = FilterQuality.medium,
    int? cacheWidth,
    int? cacheHeight,
  }) {
    return Image.asset(
      _assetName,
      key: key,
      bundle: bundle,
      frameBuilder: frameBuilder,
      errorBuilder: errorBuilder,
      semanticLabel: semanticLabel,
      excludeFromSemantics: excludeFromSemantics,
      scale: scale,
      width: width,
      height: height,
      color: color,
      opacity: opacity,
      colorBlendMode: colorBlendMode,
      fit: fit,
      alignment: alignment,
      repeat: repeat,
      centerSlice: centerSlice,
      matchTextDirection: matchTextDirection,
      gaplessPlayback: gaplessPlayback,
      isAntiAlias: isAntiAlias,
      package: package,
      filterQuality: filterQuality,
      cacheWidth: cacheWidth,
      cacheHeight: cacheHeight,
    );
  }

  ImageProvider provider({
    AssetBundle? bundle,
    @Deprecated('Do not specify package for a generated library asset') String? package = package,
  }) {
    return AssetImage(_assetName, bundle: bundle, package: package);
  }

  String get path => _assetName;

  String get keyName => 'packages/ui_kit/$_assetName';
}

class AssetGenImageAnimation {
  const AssetGenImageAnimation({required this.isAnimation, required this.duration, required this.frames});

  final bool isAnimation;
  final Duration duration;
  final int frames;
}
