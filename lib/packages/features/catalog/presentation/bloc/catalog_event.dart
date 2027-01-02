import 'dart:async';

import 'package:flutter/foundation.dart';

import '../../domain/repositories/catalog_repository.dart';

@immutable
sealed class CatalogEvent {
  const CatalogEvent();
}

@immutable
final class CatalogStarted extends CatalogEvent {
  final bool preserveContent;
  final bool preservePages;
  final CatalogRepository? repository;
  final Completer<void>? completion;

  const CatalogStarted({this.preserveContent = false, this.preservePages = false, this.repository, this.completion});
}

@immutable
final class CatalogMoreRequested extends CatalogEvent {
  final bool retry;
  final bool Function()? canStart;

  const CatalogMoreRequested({this.retry = false, this.canStart});
}

@immutable
final class CatalogFavoriteChanged extends CatalogEvent {
  final int animeId;
  final bool favorite;
  final bool Function() canStart;

  const CatalogFavoriteChanged({required this.animeId, required this.favorite, required this.canStart});
}

@immutable
final class CatalogFavoriteRefreshRequested extends CatalogEvent {
  final bool Function()? canStart;
  final bool retry;

  const CatalogFavoriteRefreshRequested({this.canStart, this.retry = false});
}
