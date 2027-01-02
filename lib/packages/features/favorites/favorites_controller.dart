import 'package:core/data.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import 'domain/favorites_failure.dart';
import 'favorites_repository_provider.dart';
import 'favorites_state.dart';

final class FavoritesController extends Notifier<FavoritesState> {
  int _scopeGeneration = 0;
  int _readGeneration = 0;
  bool _observingRepository = false;

  @override
  FavoritesState build() {
    ref.watch(favoritesAccountProvider);
    _observingRepository = false;
    ++_scopeGeneration;
    ++_readGeneration;

    return const FavoritesState();
  }

  void _observeRepository() {
    if (_observingRepository) return;
    _observingRepository = true;
    ref.listen(favoritesRepositoryProvider, (previous, next) {
      if (!ref.mounted || identical(previous, next)) return;
      ++_scopeGeneration;
      ++_readGeneration;
      state = const FavoritesState();
    });
  }

  void invalidate() {
    _readGeneration++;
  }

  void observe(int animeId, bool? favorite) {
    if (ref.read(favoritesAccountProvider) != null && favorite != null && state.updatingAnimeId == null) {
      state = FavoritesState(known: Map.unmodifiable({...state.known, animeId: favorite}), revision: state.revision);
    }
  }

  void observeListed(Iterable<int> ids) {
    if (ref.read(favoritesAccountProvider) == null) return;
    final known = {...state.known};
    var changed = false;
    for (final id in ids) {
      if (!known.containsKey(id) && state.updatingAnimeId != id) {
        known[id] = true;
        changed = true;
      }
    }
    if (changed) {
      state = FavoritesState(
        known: Map.unmodifiable(known),
        revision: state.revision,
        updatingAnimeId: state.updatingAnimeId,
        changedAnimeId: state.changedAnimeId,
        changedFavorite: state.changedFavorite,
      );
    }
  }

  Future<Result<bool, Failure>> readStatus({required int animeId, required String slug}) async {
    final account = ref.read(favoritesAccountProvider);
    if (account == null) {
      return const Result.failure(FavoritesFailure('Войдите в аккаунт для работы с избранным.'));
    }
    _observeRepository();
    final generation = _scopeGeneration;
    final readGeneration = _readGeneration;
    final revision = state.revision;
    final repository = ref.read(favoritesRepositoryProvider);
    final result = await repository.getStatus(animeId: animeId, slug: slug);
    if (!ref.mounted ||
        generation != _scopeGeneration ||
        readGeneration != _readGeneration ||
        ref.read(favoritesAccountProvider) != account ||
        ref.read(favoritesRepositoryProvider) != repository ||
        state.revision != revision ||
        state.updatingAnimeId == animeId) {
      return const Result.failure(FavoritesFailure('Статус изменился. Обновите избранное.'));
    }
    observe(animeId, result.successOrNull);

    return result;
  }

  Future<Failure?> setFavorite({required int animeId, required String slug, required bool favorite}) async {
    final account = ref.read(favoritesAccountProvider);
    if (account == null) {
      return const FavoritesFailure('Войдите в аккаунт для работы с избранным.');
    }
    if (state.updatingAnimeId != null) {
      return const FavoritesFailure('Дождитесь завершения изменения избранного.');
    }
    _observeRepository();
    final generation = _scopeGeneration;
    final repository = ref.read(favoritesRepositoryProvider);
    final keepAlive = ref.keepAlive();
    state = FavoritesState(known: state.known, revision: state.revision, updatingAnimeId: animeId);
    try {
      final result = await repository.setFavorite(animeId: animeId, slug: slug, favorite: favorite);
      if (!ref.mounted || ref.read(favoritesAccountProvider) != account) return null;
      if (ref.read(favoritesRepositoryProvider) != repository || generation != _scopeGeneration) {
        return const FavoritesFailure('Контекст избранного изменился. Повторите действие.');
      }

      final confirmed = result.successOrNull;
      if (confirmed != favorite) {
        state = FavoritesState(known: state.known, revision: state.revision);

        return result.failureOrNull ?? const FavoritesFailure('AniStar не подтвердил изменение избранного.');
      }
      state = FavoritesState(
        known: Map.unmodifiable({...state.known, animeId: favorite}),
        revision: state.revision + 1,
        changedAnimeId: animeId,
        changedFavorite: favorite,
      );

      return null;
    } finally {
      keepAlive.close();
    }
  }
}
