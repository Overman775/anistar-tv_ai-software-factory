import 'package:flutter/foundation.dart';

/// A session-scoped display cache. The website remains the source of truth.
@immutable
final class FavoritesState {
  final Map<int, bool> known;
  final int revision;
  final int? updatingAnimeId;
  final int? changedAnimeId;
  final bool? changedFavorite;

  bool? confirmedStatus(int animeId, {bool? reported, bool listed = false}) =>
      known[animeId] ?? reported ?? (listed ? true : null);

  const FavoritesState({
    this.known = const {},
    this.revision = 0,
    this.updatingAnimeId,
    this.changedAnimeId,
    this.changedFavorite,
  });
}

typedef FavoriteGuestIntent = ({int animeId, String slug, String title, Uri origin});

final class FavoriteGuestIntentStore {
  FavoriteGuestIntent? pending;

  void clear() => pending = null;
}
