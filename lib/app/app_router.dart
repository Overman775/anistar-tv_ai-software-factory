import 'dart:async';

import 'package:app_logging/app_logging.dart';
import 'package:go_router/go_router.dart';
import 'package:material_ui/material_ui.dart';

import '../packages/features/catalog/domain/models/catalog_sort.dart';
import '../packages/features/common/presentation/widgets/error_screen.dart';
import '../packages/features/favorites/favorites_state.dart';
import '../packages/features/player/presentation/player_route_observer.dart';
import 'app_routes.dart';

/// Router configuration for the application
class AppRouter {
  final GlobalKey<NavigatorState> rootNavigatorKey = PlayerRoute.$parentNavigatorKey;

  /// Router instance
  late final GoRouter router;
  final PublicBrowseContext browse;

  final Logger _logger;
  bool _disposed = false;

  AppRouter(this._logger, {PublicBrowseHandoff? handoff}) : browse = PublicBrowseContext(handoff) {
    router = GoRouter(
      initialLocation: handoff?.locations.firstOrNull ?? AppRoutes.home,
      overridePlatformDefaultLocation: handoff != null,
      observers: [LoggingNavigatorObserver(_logger), PlayerRouteObserver()],
      routes: [
        $logViewerRoute,
        ShellRoute(
          builder: buildAppRouteShell,
          observers: [PlayerRouteObserver()],
          routes: [$homeRoute, $genresRoute, $filterRoute],
        ),
      ],
      errorBuilder: (context, _) {
        _logger.e('Unable to open application route');

        return ErrorScreen(
          text: 'Не удалось открыть страницу. Вернитесь на главную и выберите аниме заново.',
          onReturnHome: () => context.go(AppRoutes.home),
        );
      },
      navigatorKey: rootNavigatorKey,
    );
  }

  /// Snapshot only known public routes, without extras, playback or private tabs.
  PublicBrowseHandoff snapshotPublic({FavoriteGuestIntent? favoriteIntent}) {
    final configuration = router.routerDelegate.currentConfiguration;
    final locations = <String>[];
    final routeEntries = <int, PublicBrowseEntry>{};
    void add(Uri uri, [LocalKey? key]) {
      final safe = _publicLocation(uri);
      if (safe == null) return;
      locations.add(safe);
      final entry = key == null ? null : browse.entries[key];
      if (entry != null) routeEntries[locations.length - 1] = entry.copy();
    }

    LocalKey? baseKey(Iterable<RouteMatchBase> matches) {
      LocalKey? result;
      for (final match in matches) {
        if (match is ImperativeRouteMatch) continue;
        if (match is ShellRouteMatch) {
          result = baseKey(match.matches) ?? result;
        } else if (match is RouteMatch) {
          result = match.pageKey;
        }
      }
      return result;
    }

    add(configuration.uri, baseKey(configuration.matches));
    void visit(Iterable<RouteMatchBase> matches) {
      for (final match in matches) {
        if (match is ImperativeRouteMatch) {
          add(match.matches.uri, match.pageKey);
        } else if (match is ShellRouteMatch) {
          visit(match.matches);
        }
      }
    }

    visit(configuration.matches);
    if (locations.isEmpty) locations.add(AppRoutes.home);
    return PublicBrowseHandoff(
      locations,
      routeEntries,
      homeSelectedId: browse.homeSelectedId,
      favoriteIntent: favoriteIntent,
    );
  }

  void restoreRemaining(PublicBrowseHandoff? handoff, {VoidCallback? onComplete}) {
    final locations = handoff?.locations.skip(1).toList() ?? const <String>[];
    void pushNext(int index) {
      if (_disposed) return;
      if (index >= locations.length) {
        onComplete?.call();
        return;
      }
      unawaited(router.push<void>(locations[index]));
      WidgetsBinding.instance.addPostFrameCallback((_) => pushNext(index + 1));
    }

    if (locations.isNotEmpty || onComplete != null) WidgetsBinding.instance.addPostFrameCallback((_) => pushNext(0));
  }

  static String? _publicLocation(Uri uri) {
    if (uri.hasScheme || uri.hasAuthority) return null;
    final allowed = switch (uri.path) {
      '/home' => const {'destination'},
      '/genres' => const <String>{},
      '/browse' => const {'path', 'title', 'destination'},
      '/home/anime' => const {'anime-id', 'slug', 'title', 'destination'},
      _ => null,
    };
    if (allowed == null) return null;
    final params = <String, String>{};
    for (final key in allowed) {
      final value = uri.queryParameters[key];
      if (value != null) params[key] = value;
    }
    if (params['destination'] == 'favorites') params.remove('destination');
    if (uri.path == '/browse' && (params['path'] == null || params['title'] == null)) return null;
    if (uri.path == '/home/anime' &&
        (int.tryParse(params['anime-id'] ?? '') == null || params['slug'] == null || params['title'] == null)) {
      return null;
    }
    return Uri(path: uri.path, queryParameters: params.isEmpty ? null : params).toString();
  }

  void dispose() {
    _disposed = true;
    router.dispose();
  }
}

/// Only public navigation values cross the guest-to-account boundary.
final class PublicBrowseHandoff {
  final List<String> locations;
  final Map<int, PublicBrowseEntry> entries;
  final int? homeSelectedId;
  final FavoriteGuestIntent? favoriteIntent;

  PublicBrowseHandoff(
    Iterable<String> locations,
    Map<int, PublicBrowseEntry> entries, {
    this.homeSelectedId,
    this.favoriteIntent,
  }) : locations = List.unmodifiable(locations),
       entries = Map.unmodifiable(entries);
}

final class PublicBrowseEntry {
  PublicBrowseEntry({this.sort = defaultCatalogSort, this.selectedId});

  CatalogSort sort;
  int? selectedId;

  PublicBrowseEntry copy() => PublicBrowseEntry(sort: sort, selectedId: selectedId);
}

final class PublicBrowseContext {
  PublicBrowseContext([PublicBrowseHandoff? handoff]) : homeSelectedId = handoff?.homeSelectedId {
    if (handoff == null) return;
    for (final item in handoff.entries.entries) {
      final path = Uri.parse(handoff.locations[item.key]).queryParameters['path'];
      if (path != null) _pending.putIfAbsent(path, () => []).add(item.value.copy());
    }
  }

  final entries = <LocalKey, PublicBrowseEntry>{};
  int? homeSelectedId;
  final _pending = <String, List<PublicBrowseEntry>>{};

  PublicBrowseEntry forRoute(LocalKey key, String path) => entries.putIfAbsent(key, () {
    final queue = _pending[path];
    if (queue == null || queue.isEmpty) return PublicBrowseEntry();
    return queue.removeAt(0);
  });

  void removeRoute(LocalKey key) => entries.remove(key);
}

class PublicBrowseScope extends InheritedWidget {
  const PublicBrowseScope({required this.browse, required super.child, super.key});

  final PublicBrowseContext browse;

  static PublicBrowseContext? maybeOf(BuildContext context) =>
      context.dependOnInheritedWidgetOfExactType<PublicBrowseScope>()?.browse;

  @override
  bool updateShouldNotify(PublicBrowseScope oldWidget) => !identical(browse, oldWidget.browse);
}
