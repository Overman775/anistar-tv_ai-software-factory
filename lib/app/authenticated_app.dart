import 'dart:async';

import 'package:anistar/providers.dart';
import 'package:app_logging/providers.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../packages/features/auth/auth_providers.dart';
import '../packages/features/auth/presentation/login_screen.dart';
import '../packages/features/favorites/favorites_providers.dart';
import '../packages/features/favorites/presentation/favorite_actions_sheet.dart';
import 'app_router.dart';

class AuthenticatedApp extends ConsumerStatefulWidget {
  const AuthenticatedApp({this.handoff, this.onGuestLoginHandoff, super.key});

  final PublicBrowseHandoff? handoff;
  final ValueChanged<PublicBrowseHandoff?>? onGuestLoginHandoff;

  @override
  ConsumerState<AuthenticatedApp> createState() => _AuthenticatedAppState();
}

class _AuthenticatedAppState extends ConsumerState<AuthenticatedApp> {
  late final AppRouter _appRouter;
  AppDeviceProfile? _appliedProfile;
  Route<void>? _loginRoute;

  @override
  void initState() {
    super.initState();
    _appRouter = AppRouter(ref.read(loggerProvider), handoff: widget.handoff);
    _appRouter.restoreRemaining(
      widget.handoff,
      onComplete: widget.handoff?.favoriteIntent == null ? null : _restoreFavoriteIntent,
    );
  }

  void _restoreFavoriteIntent() {
    if (!mounted) return;
    final intent = widget.handoff?.favoriteIntent;
    ref.read(favoriteGuestIntentProvider).clear();
    final navigator = _appRouter.rootNavigatorKey.currentState;
    final overlay = navigator?.overlay?.context;
    if (intent == null ||
        overlay == null ||
        !ref.read(authAccessProvider).canUseAccount ||
        ref.read(anistarActiveMirrorProvider) != intent.origin)
      return;
    unawaited(showFavoriteActions(overlay, animeId: intent.animeId, slug: intent.slug, title: intent.title));
  }

  void _syncLogin() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) return;
      final navigator = _appRouter.rootNavigatorKey.currentState;
      if (navigator == null) return;
      final requested = ref.read(authControllerProvider).value?.loginRequested == true;
      final current = _loginRoute;
      if (requested && current == null) {
        if (ref.read(authAccessProvider) is AnonymousAccess) {
          final store = ref.read(favoriteGuestIntentProvider);
          final intent = store.pending;
          final valid = intent?.origin == ref.read(anistarActiveMirrorProvider) ? intent : null;
          if (valid == null) store.clear();
          widget.onGuestLoginHandoff?.call(_appRouter.snapshotPublic(favoriteIntent: valid));
        }
        final route = MaterialPageRoute<void>(builder: (_) => const LoginScreen(canCancel: true));
        _loginRoute = route;
        unawaited(
          navigator.push<void>(route).then((_) {
            if (!mounted || !identical(_loginRoute, route)) return;
            _loginRoute = null;
            if (ref.read(authControllerProvider).value?.loginRequested == true) {
              unawaited(ref.read(authControllerProvider.notifier).cancelSignIn());
            }
          }),
        );
      } else if (!requested && current != null) {
        ref.read(favoriteGuestIntentProvider).clear();
        widget.onGuestLoginHandoff?.call(null);
        _loginRoute = null;
        if (current.isCurrent) {
          navigator.pop();
        } else if (current.isActive) {
          navigator.removeRoute(current);
        }
      }
    });
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final profile = AppLayoutScope.profileOf(context);
    if (_appliedProfile == profile) {
      return;
    }
    _appliedProfile = profile;
    unawaited(
      SystemChrome.setEnabledSystemUIMode(
        profile == AppDeviceProfile.tv ? SystemUiMode.manual : SystemUiMode.edgeToEdge,
        overlays: profile == AppDeviceProfile.tv ? [] : null,
      ),
    );
  }

  @override
  void dispose() {
    _appRouter.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    ref.listen(authControllerProvider, (previous, next) {
      if (previous?.value?.loginRequested != next.value?.loginRequested) _syncLogin();
    });

    return PublicBrowseScope(
      browse: _appRouter.browse,
      child: MaterialApp.router(
        title: 'Anistar TV',
        debugShowCheckedModeBanner: false,
        theme: AppLayoutScope.isTvOf(context) ? AppTheme.lightTheme : AppTheme.mobileLightTheme,
        darkTheme: AppLayoutScope.isTvOf(context) ? AppTheme.darkTheme : AppTheme.mobileDarkTheme,
        themeMode: ThemeMode.dark,
        builder: (context, child) => Theme(
          data: AppTypography.themeForWindow(context, Theme.of(context)),
          child: child ?? const SizedBox.shrink(),
        ),
        routerConfig: _appRouter.router,
      ),
    );
  }
}
