import 'dart:convert';

import 'package:crypto/crypto.dart';

import 'contract/anistar_episode_key.dart';

/// Produces a stable opaque key without exposing source identifiers.
AnistarEpisodeKey episodeKey({
  required Uri origin,
  required int animeId,
  required String identity,
  required bool media,
}) {
  final kind = media ? 'm' : 'l';
  final fields = jsonEncode(['anistar-episode-v1', origin.origin, animeId, kind, identity]);
  final value = 'v1${kind}_${sha256.convert(utf8.encode(fields))}';
  final key = AnistarEpisodeKey.parse(value);
  if (key == null) throw StateError('Could not construct episode key');
  return key;
}

String normalizedEpisodeLabel(String label) => label.trim().toLowerCase().replaceAll(RegExp(r'\s+'), ' ');
