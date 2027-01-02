/// Opaque, versioned identity for an episode within one origin and anime.
extension type const AnistarEpisodeKey._(String value) {
  static AnistarEpisodeKey? parse(String value) =>
      RegExp(r'^v1[ml]_[0-9a-f]{64}$').hasMatch(value) ? AnistarEpisodeKey._(value) : null;
}
