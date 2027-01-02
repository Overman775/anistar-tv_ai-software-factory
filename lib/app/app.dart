import 'package:anistar/providers.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../packages/features/auth/auth_providers.dart';
import '../packages/features/auth/presentation/intro_screen.dart';
import '../packages/features/auth/presentation/login_screen.dart';
import '../packages/features/auth/presentation/startup_screen.dart';
import '../packages/features/favorites/favorites_providers.dart';
import 'app_router.dart';
import 'authenticated_app.dart';

/// Browsing routes exist only for explicit guest access or a confirmed account.
class App extends ConsumerStatefulWidget {
  const App({super.key});

  @override
  ConsumerState<App> createState() => _AppState();
}

class _AppState extends ConsumerState<App> {
  AuthAccess? _previousAccess;
  Uri? _origin;
  PublicBrowseHandoff? _guestHandoff;
  (Type, String?, Uri)? _routerIdentity;
  (Type, String?, Uri)? _handoffIdentity;
  PublicBrowseHandoff? _nextHandoff;
  bool _retiringRouter = false;

  @override
  Widget build(BuildContext context) {
    final access = ref.watch(authAccessProvider);
    final origin = ref.watch(anistarActiveMirrorProvider);
    if (_origin != origin) {
      _guestHandoff = null;
      ref.read(favoriteGuestIntentProvider).clear();
    }
    final handoff = access is AuthenticatedAccess && _previousAccess is AnonymousAccess && _origin == origin
        ? _guestHandoff
        : null;
    if (access is! AnonymousAccess) _guestHandoff = null;
    if (access is! AnonymousAccess && handoff == null) ref.read(favoriteGuestIntentProvider).clear();
    _previousAccess = access;
    _origin = origin;
    if (access.canBrowse) {
      final identity = (access.runtimeType, access.account, origin);
      if (_routerIdentity != null && _routerIdentity != identity) {
        _routerIdentity = null;
        _handoffIdentity = identity;
        _nextHandoff = handoff;
        if (!_retiringRouter) {
          _retiringRouter = true;
          WidgetsBinding.instance.addPostFrameCallback((_) {
            if (mounted) setState(() => _retiringRouter = false);
          });
        }
        return const SizedBox.shrink();
      }
      if (_retiringRouter) return const SizedBox.shrink();
      final restored = _handoffIdentity == identity ? _nextHandoff : handoff;
      _handoffIdentity = null;
      _nextHandoff = null;
      _routerIdentity = identity;
      return AuthenticatedApp(
        key: ValueKey(identity),
        handoff: restored,
        onGuestLoginHandoff: (value) {
          if (mounted && _origin == origin && _previousAccess is AnonymousAccess) _guestHandoff = value;
        },
      );
    }

    _routerIdentity = null;
    _handoffIdentity = null;
    _nextHandoff = null;

    final loginRequested = ref.watch(authControllerProvider).value?.loginRequested ?? false;
    final home = switch (ref.watch(authStartupStageProvider)) {
      AuthStartupStage.complete => loginRequested ? const LoginScreen(canCancel: true) : const IntroScreen(),
      _ => const StartupScreen(),
    };

    return MaterialApp(
      title: 'Anistar TV',
      debugShowCheckedModeBanner: false,
      theme: AppLayoutScope.isTvOf(context) ? AppTheme.lightTheme : AppTheme.mobileLightTheme,
      darkTheme: AppLayoutScope.isTvOf(context) ? AppTheme.darkTheme : AppTheme.mobileDarkTheme,
      themeMode: ThemeMode.dark,
      builder: (context, child) => Theme(
        data: AppTypography.themeForWindow(context, Theme.of(context)),
        child: child ?? const SizedBox.shrink(),
      ),
      home: home,
    );
  }
}
