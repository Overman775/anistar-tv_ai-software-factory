import 'dart:async';

import 'package:anistar/providers.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:go_router/go_router.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../packages/features/anime/domain/models/anime_episode.dart';
import '../packages/features/anime/domain/models/anime_part.dart';
import '../packages/features/anime/presentation/screens/anime_screen.dart';
import '../packages/features/auth/auth_providers.dart';
import '../packages/features/catalog/domain/models/anime_summary.dart';
import '../packages/features/catalog/domain/models/catalog_filter.dart';
import '../packages/features/catalog/presentation/screens/catalog_screen.dart';
import '../packages/features/catalog/presentation/screens/genres_screen.dart';
import '../packages/features/common/presentation/widgets/error_screen.dart';
import '../packages/features/home/presentation/home_destination.dart';
import '../packages/features/home/presentation/mobile/mobile_home_shell.dart';
import '../packages/features/home/presentation/screens/home_screen.dart';
import '../packages/features/home/presentation/screens/tv_route_shell.dart';
import '../packages/features/log_viewer/presentation/screens/log_viewer_screen.dart';
import '../packages/features/player/domain/models/playback_session.dart';
import '../packages/features/player/presentation/screens/player_screen.dart';
import 'app_config.dart';
import 'app_confirmation.dart';
import 'app_navigation_page.dart';
import 'app_router.dart';
part 'app_mobile_route_shell.dart';
part 'app_routes.g.dart';

/// Routes for the application
class AppRoutes {
  /// Home screen route
  static const String home = '/home';

  /// Movie screen route, relative to its parent.
  static const String anime = 'anime';

  /// Player screen route, relative to its parent.
  static const String player = 'player';

  /// Log Viewer screen route
  static const String logViewer = '/logs';
}

@TypedGoRoute<LogViewerRoute>(path: AppRoutes.logViewer)
class LogViewerRoute extends GoRouteData with $LogViewerRoute {
  const LogViewerRoute();

  @override
  Widget build(BuildContext context, GoRouterState state) => AppConfig.isDebugToolsEnabled
      ? const LogViewerScreen()
      : ErrorScreen(
          text: 'Просмотр логов доступен только в debug-сборке.',
          onReturnHome: () => const HomeRoute().go(context),
        );
}

@TypedGoRoute<HomeRoute>(
  path: AppRoutes.home,
  routes: [
    TypedGoRoute<AnimeRoute>(
      path: AppRoutes.anime,
      routes: [TypedGoRoute<PlayerRoute>(path: AppRoutes.player)],
    ),
  ],
)
class HomeRoute extends GoRouteData with $HomeRoute {
  final HomeDestination destination;

  const HomeRoute({this.destination = HomeDestination.home});

  @override
  Widget build(BuildContext context, GoRouterState state) => Consumer(
    builder: (context, ref, _) {
      final browse = PublicBrowseScope.maybeOf(context);
      return HomeScreen(
        shellController: TvRouteShellScope.maybeOf(context),
        destination: destination,
        onDestinationSelected: (value) => HomeRoute(destination: value).go(context),
        accountName: ref.watch(authAccessProvider).account,
        accountImageUrl: _accountImageUrl(ref),
        onOpenGenres: () => const GenresRoute().push<void>(context),
        onGenreSelected: (filter) => FilterRoute(path: filter.path, title: filter.label).push<void>(context),
        onSignOut: ref.watch(authAccessProvider).canUseAccount ? () => unawaited(_signOut(context, ref)) : null,
        onSignIn: ref.watch(authAccessProvider).canUseAccount
            ? null
            : ref.read(authControllerProvider.notifier).requestSignIn,
        onRootBack: supportsAppExit ? () => unawaited(confirmAppExit(context)) : null,
        onOpenLogs: AppConfig.isDebugToolsEnabled ? () => const LogViewerRoute().push<void>(context) : null,
        onAnimeTap: (anime) => _openHomeAnime(context, anime, destination),
        initialHomeSelectedId: browse?.homeSelectedId,
        onHomePosterSelected: (id) {
          if (browse != null) browse.homeSelectedId = id;
        },
      );
    },
  );
}

class AnimeRoute extends GoRouteData with $AnimeRoute {
  final int animeId;
  final String slug;
  final String title;
  final Object? $extra;
  final HomeDestination destination;

  const AnimeRoute({
    required this.animeId,
    required this.slug,
    required this.title,
    this.destination = HomeDestination.home,
    this.$extra,
  });

  AnimeSummary? get _summary => switch ($extra) {
    final AnimeSummary summary => summary,
    final _PlayerRouteExtra player => player.summary,
    _ => null,
  };

  @override
  Page<void> buildPage(BuildContext context, GoRouterState state) =>
      NoTransitionPage<void>(key: state.pageKey, child: build(context, state));

  @override
  Widget build(BuildContext context, GoRouterState state) => _RouteShell(
    destination: destination,
    title: title,
    showMobileContextTitle: false,
    builder: (onOpenNavigation) => AnimeScreen(
      embedded: !AppLayoutScope.isTvOf(context),
      onOpenNavigation: onOpenNavigation,
      animeId: animeId,
      slug: slug,
      fallbackTitle: title,
      fallbackPosterUri: _summary?.id == animeId ? _summary?.posterUri : null,
      onFilterTap: (filter) => FilterRoute(path: filter.path, title: filter.label).push<void>(context),
      onPartTap: (part) => _openAnimePart(context, part, animeId, destination),
      onEpisodePlay: (episode, reversed, token) => _openEpisode(
        context,
        episode,
        animeId,
        destination,
        slug,
        title,
        summary: _summary,
        reversed: reversed,
        routeToken: token,
      ),
    ),
  );
}

class PlayerRoute extends GoRouteData with $PlayerRoute {
  static final $parentNavigatorKey = GlobalKey<NavigatorState>();
  final HomeDestination destination;
  final int animeId;
  final int? episodeNumber;
  final String? episodeKey;
  final String slug;
  final String title;
  final Object? $extra;

  const PlayerRoute({
    required this.animeId,
    required this.slug,
    required this.title,
    this.episodeNumber,
    this.episodeKey,
    this.destination = HomeDestination.home,
    this.$extra,
  });

  @override
  Page<PlayerReturn> buildPage(BuildContext context, GoRouterState state) =>
      AppNavigationPage(context: context, key: state.pageKey, child: build(context, state));

  @override
  Widget build(BuildContext context, GoRouterState state) => PlayerScreen(
    animeId: animeId,
    episodeNumber: episodeNumber,
    episodeKey: episodeKey,
    reversed: switch ($extra) {
      final _PlayerRouteExtra player => player.reversed,
      _ => true,
    },
    routeToken: switch ($extra) {
      final _PlayerRouteExtra player => player.routeToken,
      _ => Object(),
    },
    title: title,
  );
}

// GoRouter may provide the same extra to the player and its parent match.
typedef _PlayerRouteExtra = ({AnimeSummary? summary, bool reversed, Object routeToken});

Future<void> _signOut(BuildContext context, WidgetRef ref) async {
  if (ModalRoute.of(context)?.isCurrent != true) {
    return;
  }
  final confirmed = await showAppConfirmation(
    context,
    title: 'Выйти из аккаунта?',
    message: 'Для следующего просмотра понадобится снова войти в аккаунт AniStar.',
    confirmLabel: 'Выйти из аккаунта',
    cancelLabel: 'Остаться',
  );
  if (!confirmed || !context.mounted) {
    return;
  }
  final failure = await ref.read(authControllerProvider.notifier).signOut();
  if (failure != null && context.mounted) {
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(failure.message)));
  }
}

@TypedGoRoute<GenresRoute>(path: '/genres')
class GenresRoute extends GoRouteData with $GenresRoute {
  const GenresRoute();

  @override
  Widget build(BuildContext context, GoRouterState state) => _RouteShell(
    destination: HomeDestination.genres,
    title: 'Жанры',
    showMobileContextTitle: false,
    builder: (onOpenNavigation) => GenresScreen(
      onOpenNavigation: onOpenNavigation,
      onSelected: (filter) => FilterRoute(path: filter.path, title: filter.label).push<void>(context),
    ),
  );
}

@TypedGoRoute<FilterRoute>(path: '/browse')
class FilterRoute extends GoRouteData with $FilterRoute {
  final String path;
  final String title;
  final HomeDestination destination;

  const FilterRoute({required this.path, required this.title, this.destination = HomeDestination.genres});

  @override
  Page<void> buildPage(BuildContext context, GoRouterState state) => AppLayoutScope.isTvOf(context)
      ? NoTransitionPage<void>(key: state.pageKey, child: build(context, state))
      : super.buildPage(context, state);

  @override
  Widget build(BuildContext context, GoRouterState state) =>
      _FilterRouteBody(routeKey: state.pageKey, path: path, title: title, destination: destination);
}

class _FilterRouteBody extends StatefulWidget {
  const _FilterRouteBody({required this.routeKey, required this.path, required this.title, required this.destination});

  final LocalKey routeKey;
  final String path;
  final String title;
  final HomeDestination destination;

  @override
  State<_FilterRouteBody> createState() => _FilterRouteBodyState();
}

class _FilterRouteBodyState extends State<_FilterRouteBody> {
  PublicBrowseContext? _browse;
  late PublicBrowseEntry _entry;
  bool _entryInitialized = false;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final browse = PublicBrowseScope.maybeOf(context);
    if (!identical(_browse, browse) || !_entryInitialized) {
      _browse?.removeRoute(widget.routeKey);
      _browse = browse;
      _entry = browse?.forRoute(widget.routeKey, widget.path) ?? PublicBrowseEntry();
      _entryInitialized = true;
    }
  }

  @override
  void dispose() {
    _browse?.removeRoute(widget.routeKey);
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final entry = _entry;
    CatalogScreen catalog(VoidCallback? onNavigation) => CatalogScreen(
      key: ValueKey(widget.path),
      filter: CatalogFilter(label: widget.title, path: widget.path),
      initialSort: entry.sort,
      initialSelectedId: entry.selectedId,
      onSortConfirmed: (sort) => entry.sort = sort,
      onPosterSelected: (id) => entry.selectedId = id,
      onTabSelected: (favorite) =>
          HomeRoute(destination: favorite ? HomeDestination.favorites : HomeDestination.home).go(context),
      onOpenNavigation: onNavigation,
      onFilterSelected: AppLayoutScope.isTvOf(context)
          ? (filter) {
              if (filter.path != widget.path) {
                unawaited(
                  FilterRoute(
                    path: filter.path,
                    title: filter.label,
                    destination: widget.destination,
                  ).push<void>(context),
                );
              }
            }
          : null,
      onAnimeTap: (anime) => _openAnime(context, anime, widget.destination),
    );
    return !AppLayoutScope.isTvOf(context)
        ? _AppMobileRouteShell(
            destination: widget.destination,
            title: widget.title,
            content: catalog(null),
            showContextTitle: false,
          )
        : _RouteShell(destination: widget.destination, title: widget.title, builder: catalog);
  }
}

VoidCallback? _logsAction(BuildContext context) =>
    AppConfig.isDebugToolsEnabled ? () => const LogViewerRoute().push<void>(context) : null;

void _openHomeAnime(BuildContext context, AnimeSummary anime, HomeDestination destination) {
  if (AppLayoutScope.isTvOf(context)) {
    _openAnime(context, anime, destination);

    return;
  }
  AnimeRoute(
    animeId: anime.id,
    slug: anime.slug,
    title: anime.title,
    destination: destination,
    $extra: anime,
  ).go(context);
}

void _openAnimePart(BuildContext context, AnimePart part, int animeId, HomeDestination destination) {
  final id = part.id;
  final partSlug = part.slug;
  if (id != null && partSlug != null && id != animeId) {
    unawaited(AnimeRoute(animeId: id, slug: partSlug, title: part.label, destination: destination).push<void>(context));
  }
}

Future<PlayerReturn?> _openEpisode(
  BuildContext context,
  AnimeEpisode episode,
  int animeId,
  HomeDestination destination,
  String slug,
  String title, {
  required bool reversed,
  required Object routeToken,
  AnimeSummary? summary,
}) async {
  final shell = TvRouteShellScope.maybeOf(context);
  if (shell != null) shell.playerVisible.value = true;
  try {
    if (!episode.canPlay) return null;
    final container = ProviderScope.containerOf(context);
    final origin = container.read(anistarActiveMirrorProvider).origin;
    final generation = container.read(authControllerProvider).value?.profileContextGeneration;
    final result = await PlayerRoute(
      animeId: animeId,
      episodeKey: episode.key,
      destination: destination,
      slug: slug,
      title: title,
      $extra: (summary: summary, reversed: reversed, routeToken: routeToken),
    ).push<PlayerReturn>(context);
    if (!context.mounted ||
        result == null ||
        !identical(result.routeToken, routeToken) ||
        result.animeId != animeId ||
        result.origin != origin ||
        container.read(anistarActiveMirrorProvider).origin != origin ||
        result.accessGeneration != generation ||
        container.read(authControllerProvider).value?.profileContextGeneration != generation) {
      return null;
    }
    return result;
  } finally {
    if (context.mounted && shell != null) shell.playerVisible.value = false;
  }
}

void _openAnime(BuildContext context, AnimeSummary anime, HomeDestination destination) {
  unawaited(
    AnimeRoute(
      animeId: anime.id,
      slug: anime.slug,
      title: anime.title,
      destination: destination,
      $extra: anime,
    ).push<void>(context),
  );
}

String? _accountImageUrl(WidgetRef ref) {
  final access = ref.watch(authAccessProvider);
  if (access is! AuthenticatedAccess) {
    return null;
  }
  final session = ref.watch(authControllerProvider).value;
  final profile = ref.watch(authProfileStateProvider);
  if (profile.account != access.account ||
      profile.origin != ref.watch(anistarActiveMirrorProvider) ||
      profile.contextGeneration != session?.profileContextGeneration) {
    return null;
  }

  return profile.profile?.imageUri?.toString();
}

class _RouteShell extends ConsumerWidget {
  const _RouteShell({
    required this.destination,
    required this.title,
    required this.builder,
    this.showMobileContextTitle = true,
  });

  final HomeDestination destination;
  final String title;
  final Widget Function(VoidCallback? onOpenNavigation) builder;
  final bool showMobileContextTitle;

  @override
  Widget build(BuildContext context, WidgetRef ref) => AppLayoutScope.isTvOf(context)
      ? _tvContent(context)
      : _AppMobileRouteShell(
          destination: destination,
          title: title,
          content: builder(null),
          showContextTitle: showMobileContextTitle,
        );

  Widget _tvContent(BuildContext context) {
    final controller = TvRouteShellScope.maybeOf(context);
    if (controller == null) return builder(null);
    return ValueListenableBuilder<bool>(
      valueListenable: controller.expanded,
      builder: (context, expanded, _) => PopScope(
        canPop: !expanded,
        onPopInvokedWithResult: (didPop, _) {
          if (!didPop && expanded) controller.closeNavigation?.call();
        },
        child: builder(controller.openNavigation),
      ),
    );
  }
}

Widget buildAppRouteShell(BuildContext context, GoRouterState state, Widget navigator) =>
    AppLayoutScope.isTvOf(context) ? _PersistentTvShell(state: state, navigator: navigator) : navigator;

class _PersistentTvShell extends ConsumerStatefulWidget {
  const _PersistentTvShell({required this.state, required this.navigator});

  final GoRouterState state;
  final Widget navigator;

  @override
  ConsumerState<_PersistentTvShell> createState() => _PersistentTvShellState();
}

class _PersistentTvShellState extends ConsumerState<_PersistentTvShell> {
  final _controller = TvRouteShellController();

  @override
  void dispose() {
    _controller.expanded.dispose();
    _controller.playerVisible.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final uri = widget.state.uri;
    final destination =
        HomeDestination.values.where((value) => value.name == uri.queryParameters['destination']).firstOrNull ??
        (uri.path == '/browse' || uri.path == '/genres' ? HomeDestination.genres : HomeDestination.home);
    final access = ref.watch(authAccessProvider);
    final fullScreen = uri.path.endsWith('/player');

    return Scaffold(
      backgroundColor: AppPalette.background,
      body: SafeArea(
        top: !fullScreen,
        bottom: !fullScreen,
        left: !fullScreen,
        right: !fullScreen,
        child: TvRouteShell(
          destination: destination,
          accountName: access.account,
          accountImageUrl: _accountImageUrl(ref),
          onDestinationSelected: (value) => HomeRoute(destination: value).go(context),
          onSignOut: access.canUseAccount ? () => unawaited(_signOut(context, ref)) : null,
          onSignIn: access.canUseAccount ? null : ref.read(authControllerProvider.notifier).requestSignIn,
          onOpenLogs: _logsAction(context),
          onRootBack: supportsAppExit ? () => unawaited(confirmAppExit(context)) : null,
          onActivateContent: () => _controller.focusFirst?.call(),
          consumeBack: () => _controller.consumeBack?.call() ?? false,
          root: uri.path == AppRoutes.home,
          fullScreen: fullScreen,
          restoreFocusOnDestinationChange: false,
          onExpansionChanged: (expanded) => _controller.expanded.value = expanded,
          controller: _controller,
          builder: (openNavigation) {
            _controller.openNavigation = openNavigation;
            return TvRouteShellScope(
              controller: _controller,
              child: ValueListenableBuilder<bool>(
                valueListenable: _controller.playerVisible,
                builder: (context, playerVisible, _) => TickerMode(enabled: !playerVisible, child: widget.navigator),
              ),
            );
          },
        ),
      ),
    );
  }
}
