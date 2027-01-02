import 'dart:async';

import 'package:app_logging/app_logging.dart';
import 'package:app_logging/providers.dart';
import 'package:core/data.dart';
import 'package:flutter/scheduler.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';
import 'package:video_player/video_player.dart';

import '../../../auth/auth_providers.dart';
import '../../../watch_history/watched_episodes.dart';
import '../../domain/models/playback_episode.dart';
import '../../domain/models/playback_failure.dart';
import '../../domain/models/playback_quality.dart';
import '../../domain/models/playback_refresh_budget.dart';
import '../../domain/models/playback_session.dart';
import '../../player_providers.dart';
import '../playback_quality_label.dart';
import '../playback_screen_awake.dart';
import '../player_route_observer.dart';
import '../player_seek_coordinator.dart';
import '../player_seek_queue.dart';
import '../widgets/player_choices_dialog.dart';
import '../widgets/player_control_button.dart';
import '../widgets/player_episode_choices_dialog.dart';
import '../widgets/player_progress.dart';
import '../widgets/player_retry_view.dart';
import '../widgets/player_seek_bar.dart';
import '../widgets/player_view.dart';

class PlayerScreen extends ConsumerStatefulWidget {
  const PlayerScreen({
    required this.animeId,
    required this.title,
    this.episodeNumber,
    this.episodeKey,
    this.reversed = true,
    this.routeToken,
    super.key,
  });

  final int animeId;
  final int? episodeNumber;
  final String? episodeKey;
  final String title;
  final bool reversed;
  final Object? routeToken;

  @override
  ConsumerState<PlayerScreen> createState() => _PlayerScreenState();
}

class _PlayerScreenState extends ConsumerState<PlayerScreen>
    with SingleTickerProviderStateMixin, WidgetsBindingObserver, RouteAware {
  late Future<_PlayerData> _future;
  late final Logger _logger;
  late final PlaybackScreenAwake _screenAwake;
  PageRoute<Object?>? _route;
  PlayerRouteObserver? _routeObserver;
  bool _routeActive = true;
  bool _appResumed = false;
  bool _lifecycleResumePlaying = false;
  final FocusNode _focusNode = FocusNode(debugLabel: 'Видео', skipTraversal: true);
  final _controlsFocus = FocusNode(debugLabel: 'Меню видео', skipTraversal: true);
  final _backFocus = FocusNode(debugLabel: 'К сериям');
  final _playFocus = FocusNode(debugLabel: 'Пауза / воспроизведение');
  final _episodesFocus = FocusNode(debugLabel: 'Серии');
  final _qualityFocus = FocusNode(debugLabel: 'Качество');
  final _timelineFocus = FocusNode(debugLabel: 'Позиция видео');
  Timer? _controlsTimer;
  final Stopwatch _seekClock = Stopwatch()..start();
  PlayerSeekCoordinator? _seekCoordinator;
  PlayerSeekQueue? _seekQueue;
  Timer? _seekTimer;
  late final Ticker _seekTicker;
  Timer? _seekArmTimer;
  LogicalKeyboardKey? _seekArmKey;
  LogicalKeyboardKey? _swallowBackKey;
  FocusNode? _seekArmFocus;
  Timer? _edgeTapTimer;
  Duration? _edgeTapAt;
  Offset? _edgeTapPosition;
  int? _edgeTapSide;
  LogicalKeyboardKey? _seekKey;
  FocusNode? _seekFocus;
  final ValueNotifier<PlayerSeekVisual> _seekVisual = ValueNotifier(
    const PlayerSeekVisual(
      duration: Duration.zero,
      target: Duration.zero,
      shown: Duration.zero,
      buffered: Duration.zero,
      enabled: false,
    ),
  );
  bool _seekReducedMotion = false;
  VideoPlayerController? _controller;
  bool _controlsVisible = true;
  bool _disposed = false;
  bool _popped = false;
  bool _isTv = true;
  bool _scrubbing = false;
  bool _draggingSeek = false;
  int _seekCaptureGeneration = 0;
  bool _panelOpen = false;
  int _initializationId = 0;
  late int _episodeNumber;
  String? _episodeKey;
  int? _legacyNumber;
  PlayerReturn? _lastReturn;
  PlaybackQuality _quality = PlaybackQuality.high;
  PlaybackSession? _session;
  final PlaybackRefreshBudget _refreshBudget = PlaybackRefreshBudget();
  final Set<String> _markedEpisodes = {};
  late final String? _historyAccount;
  late final String _origin;
  late final int? _accessGeneration;
  Duration _resumePosition = Duration.zero;
  bool _resumePlaying = true;
  int _playIntent = 0;
  bool _desiredPlaying = true;

  @override
  void initState() {
    super.initState();
    _seekTicker = createTicker(_onSeekFrame);
    _logger = ref.read(loggerProvider);
    _screenAwake = PlaybackScreenAwake(_logger);
    HardwareKeyboard.instance.addHandler(_observeKey);
    FocusManager.instance.addListener(_onFocusChanged);
    _appResumed = WidgetsBinding.instance.lifecycleState == AppLifecycleState.resumed;
    WidgetsBinding.instance.addObserver(this);
    unawaited(_screenAwake.setEnabled(false));
    unawaited(SystemChrome.setEnabledSystemUIMode(SystemUiMode.immersiveSticky));
    _episodeNumber = widget.episodeNumber ?? 0;
    _legacyNumber = widget.episodeNumber;
    _episodeKey = widget.episodeKey;
    _historyAccount = ref.read(watchHistoryAccountProvider);
    _origin = ref.read(playbackOriginProvider);
    _accessGeneration = ref.read(authControllerProvider).value?.profileContextGeneration;
    _future = _initialize(++_initializationId);
    _focusNode.requestFocus();
  }

  Widget _buildFuture(BuildContext context, AsyncSnapshot<_PlayerData> snapshot) {
    if (snapshot.connectionState != ConnectionState.done) {
      const progress = TvProgressView(label: 'Загружаем видео…', adaptiveTv: true);
      if (_isTv) {
        return progress;
      }

      return Stack(
        fit: StackFit.expand,
        children: [
          progress,
          Positioned(
            top: 8,
            left: 8,
            child: SafeArea(
              child: PlayerControlButton(
                buttonKey: 'player-back',
                label: 'К сериям',
                onPressed: _backToEpisodes,
                child: const AppIcon(AppIconType.arrowLeft),
              ),
            ),
          ),
        ],
      );
    }
    final error = snapshot.error;
    if (error is PlaybackSelectionFailure) {
      final available = error.episodes.any((episode) => episode.canPlay);
      return Stack(
        fit: StackFit.expand,
        children: [
          TvStateView(
            icon: AppIconType.circleAlert,
            title: available ? 'Выберите серию' : 'Список серий недоступен',
            message: available ? error.message : 'Нет доступных для воспроизведения серий.',
            actionLabel: available ? 'Выбрать серию' : 'Вернуться',
            onAction: available ? () => unawaited(_chooseLegacyEpisode(error)) : _backToEpisodes,
            adaptiveTv: true,
          ),
          if (available)
            Positioned(
              top: 8,
              left: 8,
              child: SafeArea(
                child: PlayerControlButton(
                  buttonKey: 'player-back',
                  label: 'К сериям',
                  onPressed: _backToEpisodes,
                  child: const AppIcon(AppIconType.arrowLeft),
                ),
              ),
            ),
        ],
      );
    }
    if (error != null) {
      return PlayerRetryView(
        icon: AppIconType.circleAlert,
        title: 'Видео не запустилось',
        message: error is Failure
            ? error.message
            : 'Не удалось загрузить видео. Повторите попытку или вернитесь к сериалу.',
        onRetry: _retry,
        onBack: _backToEpisodes,
      );
    }

    final data = snapshot.requireData;

    final episodeKey = _episodeKey;
    return PlayerView(
      onPreviousEpisode: episodeKey == null || data.session.previousByKey(episodeKey) == null ? null : _previousEpisode,
      onNextEpisode: episodeKey == null || data.session.nextByKey(episodeKey) == null ? null : _nextEpisode,
      onBack: _backToEpisodes,
      onReturnToVideo: _returnToVideo,
      controlsFocusNode: _controlsFocus,
      episodesFocusNode: _episodesFocus,
      timelineFocusNode: _timelineFocus,
      qualityFocusNode: _qualityFocus,
      onArmSeek: _armCenterSeek,
      backFocusNode: _backFocus,
      playFocusNode: _playFocus,
      controller: data.controller,
      controlsVisible: _controlsVisible,
      seekVisual: _seekVisual,
      onSeekPoint: _seekPoint,
      onSeekDrag: _seekDrag,
      onSeekRelease: _seekRelease,
      onSeekCancel: _cancelActiveSeek,
      onVideoTapAt: _onVideoTapAt,
      episodeNumber: _episodeNumber,
      onSelectQuality: _selectQuality,
      onSelectEpisode: _selectEpisode,
      onPlayPause: _togglePlayback,
      onRetry: _retry,
      onSeekRelative: _seekRelativeFromControl,
      onSeekKeyEvent: _handleSeekKey,
      onShowControls: _onVideoTap,
      onRotate: _isTv ? null : _rotateScreen,
      session: data.session,
      title: widget.title,
    );
  }

  KeyEventResult _handleKey(FocusNode node, KeyEvent event) {
    if (_panelOpen) return KeyEventResult.ignored;
    if (_focusNode.hasPrimaryFocus && _controller != null && _handleSeekKey(event)) {
      if (event is KeyDownEvent) {
        _showControls();
        _focusMenu(_timelineFocus, movingSeek: true);
      }
      return KeyEventResult.handled;
    }
    if (event is! KeyDownEvent || _controller == null) {
      return KeyEventResult.ignored;
    }
    if (event.logicalKey == LogicalKeyboardKey.mediaPlay ||
        event.logicalKey == LogicalKeyboardKey.mediaPause ||
        event.logicalKey == LogicalKeyboardKey.mediaPlayPause) {
      _showControls();
      if (event.logicalKey == LogicalKeyboardKey.mediaPlayPause) {
        _togglePlayback();
      } else {
        _setPlaying(event.logicalKey == LogicalKeyboardKey.mediaPlay);
      }

      return KeyEventResult.handled;
    }
    if (!_focusNode.hasPrimaryFocus) {
      return KeyEventResult.ignored;
    }
    _showControls();
    if (event.logicalKey == LogicalKeyboardKey.enter ||
        event.logicalKey == LogicalKeyboardKey.select ||
        event.logicalKey == LogicalKeyboardKey.space ||
        event.logicalKey == LogicalKeyboardKey.mediaPlayPause ||
        event.logicalKey == LogicalKeyboardKey.gameButtonA) {
      _focusMenu(_playFocus);
      _togglePlayback();
    } else if (event.logicalKey == LogicalKeyboardKey.arrowUp) {
      _focusMenu(_episodesFocus);
    } else if (event.logicalKey == LogicalKeyboardKey.arrowDown) {
      _focusMenu(_seekVisual.value.enabled ? _timelineFocus : _playFocus);
    } else {
      return KeyEventResult.ignored;
    }

    return KeyEventResult.handled;
  }

  bool _observeKey(KeyEvent event) {
    if (_disposed ||
        _panelOpen ||
        !_appResumed ||
        !_routeActive ||
        !(_route?.isCurrent ?? true) ||
        !_focusNode.hasFocus) {
      return false;
    }
    final key = event.logicalKey;
    if (_swallowBackKey == key && event is KeyUpEvent) {
      _swallowBackKey = null;
      return true;
    }
    final isBack =
        key == LogicalKeyboardKey.escape ||
        key == LogicalKeyboardKey.browserBack ||
        key == LogicalKeyboardKey.backspace ||
        key == LogicalKeyboardKey.goBack;
    if (isBack && event is KeyDownEvent && _hasUnfinishedSeek) {
      _swallowBackKey = key;
      _cancelActiveSeek();
      return true;
    }
    if (key == LogicalKeyboardKey.goBack && event is KeyDownEvent) {
      _swallowBackKey = key;
      _backToEpisodes();
      return true;
    }
    if (isBack) return false;
    if (event is KeyUpEvent) {
      if (_seekArmKey == key) _cancelSeekArm();
      _handleSeekKey(event);
    } else if (event is KeyDownEvent || event is KeyRepeatEvent) {
      if (event.logicalKey != LogicalKeyboardKey.arrowLeft && event.logicalKey != LogicalKeyboardKey.arrowRight) {
        _interruptSeek();
      }
      _showControls();
    }

    return false;
  }

  bool _handleSeekKey(KeyEvent event) {
    final player = _controller;
    if (!_isTv ||
        _panelOpen ||
        !_appResumed ||
        !_routeActive ||
        !(_route?.isCurrent ?? true) ||
        player == null ||
        !player.value.isInitialized ||
        player.value.hasError) {
      return false;
    }
    if (event is KeyDownEvent) {
      _seekFocus = FocusManager.instance.primaryFocus;
    }

    final key = event.logicalKey;
    if (key != LogicalKeyboardKey.arrowLeft && key != LogicalKeyboardKey.arrowRight) return false;
    final seek = _seekCoordinator;
    if (seek == null) return false;
    if (event is KeyDownEvent) {
      _seekKey = key;
      seek.begin(key == LogicalKeyboardKey.arrowRight ? 1 : -1);
      _seekChanged();
    } else if (event is KeyUpEvent && key == _seekKey) {
      _seekKey = null;
      seek.release(paused: !player.value.isPlaying);
      _seekChanged();
      _scheduleControlsHide();
    }
    return true;
  }

  void _onFocusChanged() {
    if (_seekArmKey != null && FocusManager.instance.primaryFocus != _seekArmFocus) _cancelSeekArm();
    if ((_seekCoordinator?.isHeld ?? false) && FocusManager.instance.primaryFocus != _seekFocus) {
      _cancelSeekGesture();
    }
    if (!_disposed && _controlsVisible && _appResumed && (_route?.isCurrent ?? true) && _focusNode.hasFocus) {
      _scheduleControlsHide();
    }
  }

  void _backToEpisodes() {
    _clearEdgeTap();
    if (_hasUnfinishedSeek) {
      _cancelActiveSeek();
      return;
    }
    _cancelSeekGesture();
    if (_popped) return;
    _popped = true;
    _seekCoordinator?.cancelPending();
    _initializationId++;
    Navigator.of(context).pop(_lastReturn);
  }

  void _focusMenu(FocusNode target, {bool movingSeek = false}) {
    // Hidden controls are excluded from focus until the next frame.
    WidgetsBinding.instance
      ..addPostFrameCallback((_) {
        if (mounted && !_disposed && target.context != null) {
          if (movingSeek && (_seekCoordinator?.isHeld ?? false)) _seekFocus = target;
          target.requestFocus();
        }
      })
      // Paused video and already visible controls may not schedule a frame.
      ..scheduleFrame();
  }

  void _returnToVideo() {
    _focusNode.requestFocus();
    _showControls();
  }

  bool get _hasUnfinishedSeek => _seekArmKey != null || (_seekCoordinator?.isHeld ?? false) || _scrubbing;

  void _cancelSeekArm() {
    _seekArmTimer?.cancel();
    _seekArmTimer = null;
    _seekArmKey = null;
    _seekArmFocus = null;
  }

  void _armCenterSeek(LogicalKeyboardKey key, FocusNode target) {
    if (_seekArmKey == key || _panelOpen || _seekCoordinator == null) return;
    _cancelSeekArm();
    _seekArmKey = key;
    _seekArmFocus = target;
    _seekArmTimer = Timer(const Duration(milliseconds: 310), () {
      if (_seekArmKey != key || FocusManager.instance.primaryFocus != target || !_isCurrent(_initializationId)) {
        _cancelSeekArm();
        return;
      }
      _cancelSeekArm();
      _seekKey = key;
      _seekFocus = target;
      _seekCoordinator?.begin(key == LogicalKeyboardKey.arrowRight ? 1 : -1, recognized: true);
      _seekChanged();
      _focusMenu(_timelineFocus, movingSeek: true);
    });
  }

  Future<_PlayerData> _initialize(int initializationId) async {
    if (!_isCurrent(initializationId)) {
      throw const _PlaybackInitializationCancelled();
    }
    try {
      return await _openSource(initializationId);
    } on _SourceUnavailable catch (error, stackTrace) {
      Error.throwWithStackTrace(error.failure, stackTrace);
    } on _PlaybackInitializationCancelled {
      rethrow;
    } on Object catch (_, stackTrace) {
      if (!_isCurrent(initializationId)) {
        Error.throwWithStackTrace(const _PlaybackInitializationCancelled(), stackTrace);
      }
      if (!_refreshBudget.take()) {
        Error.throwWithStackTrace(
          const PlaybackFailure(message: 'Не удалось загрузить видео. Повторите попытку или выберите другое качество.'),
          stackTrace,
        );
      }
      _logger.warningFor<PlayerScreen>('Refreshing source after playback initialization error');

      return _openSource(initializationId);
    }
  }

  Future<_PlayerData> _openSource(int initializationId) async {
    late final PlaybackSession session;
    try {
      final sessionResult = await ref
          .read(playbackRepositoryProvider)
          .createSession(
            animeId: widget.animeId,
            episodeKey: _episodeKey,
            episodeNumber: _episodeKey == null ? _legacyNumber : null,
            quality: _quality,
          );
      session = sessionResult.when(
        failure: (failure) => throw _SourceUnavailable(failure),
        success: (session) => session,
      );
    } on _SourceUnavailable {
      rethrow;
    } on Object catch (_, stackTrace) {
      if (!_isCurrent(initializationId)) {
        Error.throwWithStackTrace(const _PlaybackInitializationCancelled(), stackTrace);
      }
      Error.throwWithStackTrace(
        const _SourceUnavailable(PlaybackFailure(message: 'Не удалось загрузить видео. Повторите попытку.')),
        stackTrace,
      );
    }
    if (!_isCurrent(initializationId)) {
      throw const _PlaybackInitializationCancelled();
    }
    final player = VideoPlayerController.networkUrl(
      session.manifestUri,
      httpHeaders: session.httpHeaders,
      formatHint: VideoFormat.hls,
      // This screen owns foreground pause/resume together with its screen flag.
      videoPlayerOptions: VideoPlayerOptions(
        allowBackgroundPlayback: true,
        preventsDisplaySleepDuringVideoPlayback: false,
      ),
    );
    _controller = player;
    try {
      await player.initialize().timeout(const Duration(seconds: 35));
      if (!_isCurrent(initializationId)) {
        throw const _PlaybackInitializationCancelled();
      }
      final duration = player.value.duration;
      final position = _resumePosition > duration ? duration : _resumePosition;
      if (position > Duration.zero) {
        await player.seekTo(position);
      }
      if (!_isCurrent(initializationId)) {
        throw const _PlaybackInitializationCancelled();
      }
      if (_resumePlaying && _appResumed) {
        await player.play();
      } else if (_resumePlaying) {
        _lifecycleResumePlaying = true;
      }
      if (!_isCurrent(initializationId)) {
        throw const _PlaybackInitializationCancelled();
      }
      _session = session;
      final openedKey = session.selectedEpisodeKey;
      if (openedKey != null) {
        _episodeKey = openedKey;
        _legacyNumber = null;
        final opened = session.episodes.where((episode) => episode.key == openedKey).firstOrNull;
        if (opened != null) _episodeNumber = opened.number;
        _lastReturn = PlayerReturn(
          animeId: widget.animeId,
          episodeKey: openedKey,
          reversed: widget.reversed,
          episodes: session.episodes,
          origin: _origin,
          accessGeneration: _accessGeneration,
          accessScope: _historyAccount,
          routeToken: widget.routeToken ?? this,
        );
      }
      _setupSeek(player);
      _publishSeek();
      player.addListener(_onPlayerChanged);
      _updateScreenAwake();
      _markStarted(player);
      _scheduleControlsHide();
      if (_isTv && _routeActive && _appResumed) _focusMenu(_playFocus);
      _logger.infoFor<PlayerScreen>('Playback started (${session.selectedQuality.height}p)');

      return _PlayerData(controller: player, session: session);
    } on Object catch (_, stackTrace) {
      if (identical(_controller, player)) {
        _controller = null;
        _updateScreenAwake();
        await player.dispose();
      }
      if (!_isCurrent(initializationId)) {
        Error.throwWithStackTrace(const _PlaybackInitializationCancelled(), stackTrace);
      }
      Error.throwWithStackTrace(const PlaybackFailure(message: 'Не удалось открыть видеопоток AniStar.'), stackTrace);
    }
  }

  void _onPlayerChanged() {
    final player = _controller;
    if (_disposed || _popped || player == null) {
      return;
    }
    _updateScreenAwake();
    var seek = _seekCoordinator;
    final duration = player.value.duration.inMicroseconds / Duration.microsecondsPerSecond;
    if (seek != null && (duration <= 0 || !duration.isFinite || seek.duration != duration)) {
      _cancelSeekGesture();
      seek.cancelPending();
      _seekCoordinator = null;
      seek = null;
    }
    if (seek == null && player.value.isInitialized && !player.value.hasError && duration > 0 && duration.isFinite) {
      _setupSeek(player);
      seek = _seekCoordinator;
    }
    if (seek != null) seek.confirmed = player.value.position.inMicroseconds / Duration.microsecondsPerSecond;
    if (player.value.hasError) {
      seek?.cancelPending();
      _cancelSeekGesture();
    }
    if (!player.value.hasError) {
      _publishSeek();
      _markStarted(player);
      _resumePosition = player.value.position;
      final wasPlaying = _resumePlaying;
      _resumePlaying = player.value.isPlaying;
      if (!player.value.isPlaying || player.value.isCompleted) {
        _controlsTimer?.cancel();
        if (!_controlsVisible) {
          setState(() => _controlsVisible = true);
        }
      } else if (!wasPlaying) {
        _scheduleControlsHide();
      }

      return;
    }
    final refreshAllowed = _refreshBudget.take();
    if (refreshAllowed) {
      _logger.warningFor<PlayerScreen>('Refreshing interrupted HLS source');
      final initializationId = _initializationId;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (_isCurrent(initializationId)) {
          _reload(resetBudget: false, preservePosition: true);
        }
      });
    }
  }

  void _markStarted(VideoPlayerController player) {
    if (!_isCurrent(_initializationId) ||
        !identical(_controller, player) ||
        !player.value.isPlaying ||
        player.value.hasError)
      return;
    final account = ref.read(watchHistoryAccountProvider);
    final episode = _session?.selectedEpisodeKey;
    final anime = widget.animeId;
    if (account == null ||
        episode == null ||
        episode != _episodeKey ||
        !_routeActive ||
        !(_route?.isCurrent ?? true) ||
        account != _historyAccount ||
        !_markedEpisodes.add(episode) ||
        _session?.episodes.any((item) => item.key == episode && item.isWatched) == true) {
      return;
    }
    final history = ref.read(watchedEpisodesProvider(anime).notifier);
    unawaited(
      history.markStarted(episode).then((saved) {
        if (!saved &&
            mounted &&
            !_disposed &&
            anime == widget.animeId &&
            episode == _episodeKey &&
            identical(_controller, player) &&
            ref.read(watchHistoryAccountProvider) == account) {
          ScaffoldMessenger.of(context)
              .showSnackBar(const SnackBar(content: Text('Не удалось сохранить отметку просмотра.')));
        }
      }),
    );
  }

  bool get _canAutoHideControls {
    final value = _controller?.value;
    return mounted &&
        !_disposed &&
        !_popped &&
        _appResumed &&
        _routeActive &&
        (_route?.isCurrent ?? true) &&
        !_panelOpen &&
        value != null &&
        value.isInitialized &&
        value.isPlaying &&
        !value.isCompleted &&
        !value.hasError;
  }

  void _onControlsTimer() {
    if (!_canAutoHideControls) return;
    if ((_seekCoordinator?.isHeld ?? false) || _scrubbing) {
      _scheduleControlsHide();

      return;
    }
    setState(() => _controlsVisible = false);
    _focusNode.requestFocus();
  }

  void _retry() => _reload(resetBudget: true, preservePosition: true);

  void _reload({required bool resetBudget, required bool preservePosition}) =>
      setState(() => _restart(resetBudget: resetBudget, preservePosition: preservePosition));

  void _restart({required bool resetBudget, required bool preservePosition}) {
    if (_disposed || _popped) {
      return;
    }
    _controlsTimer?.cancel();
    _playIntent++;
    _clearEdgeTap();
    _scrubbing = false;
    _cancelSeekGesture();
    _seekCoordinator?.cancelPending();
    _seekQueue?.reset();
    _seekCoordinator = null;
    _seekQueue = null;
    if (resetBudget) _refreshBudget.reset();
    final player = _controller;
    if (preservePosition && player != null && !player.value.hasError) {
      _resumePosition = player.value.position;
      _resumePlaying = _appResumed ? player.value.isPlaying : _lifecycleResumePlaying;
    } else if (!preservePosition) {
      _resumePosition = Duration.zero;
      _resumePlaying = true;
    }
    _controller = null;
    _publishSeek();
    _updateScreenAwake();
    _session = null;
    player?.removeListener(_onPlayerChanged);
    final initializationId = ++_initializationId;
    final disposal = player?.dispose() ?? Future<void>.value();
    _controlsVisible = true;
    _future = disposal.then((_) => _initialize(initializationId));
    _focusNode.requestFocus();
  }

  void _selectQuality() => unawaited(_chooseQuality());

  Future<void> _chooseQuality() async {
    final initializationId = _initializationId;
    final session = _session;
    if (session == null) {
      return;
    }
    if (_panelOpen) return;
    final choice = await _showPanel<PlaybackQuality>(
      (context) => PlayerChoicesDialog<PlaybackQuality>(
        title: 'Качество видео',
        choices: session.availableQualities,
        selected: session.selectedQuality,
        label: (quality) => quality.label,
      ),
    );
    if (_isCurrent(initializationId)) {
      _focusMenu(_qualityFocus);
    }
    if (!_isCurrent(initializationId) || choice == null || choice == session.selectedQuality) {
      return;
    }
    _quality = choice;
    _reload(resetBudget: true, preservePosition: true);
  }

  void _previousEpisode() {
    final key = _episodeKey;
    _switchEpisode(key == null ? null : _session?.previousByKey(key));
  }

  void _nextEpisode() {
    final key = _episodeKey;
    _switchEpisode(key == null ? null : _session?.nextByKey(key));
  }

  void _switchEpisode(PlaybackEpisode? episode) {
    if (episode == null || !episode.canPlay || episode.key == _episodeKey) {
      return;
    }
    _episodeKey = episode.key;
    _legacyNumber = null;
    _reload(resetBudget: true, preservePosition: false);
  }

  Future<void> _chooseLegacyEpisode(PlaybackSelectionFailure failure) async {
    final initializationId = _initializationId;
    bool current() =>
        _isCurrent(initializationId) &&
        _routeActive &&
        (_route?.isCurrent ?? true) &&
        ref.read(watchHistoryAccountProvider) == _historyAccount;
    if (_panelOpen || !current()) return;
    final choice = await _showPanel<String>(
      (_) => PlayerEpisodeChoicesDialog(
        episodes: failure.episodes,
        selectedKey: null,
        reversed: widget.reversed,
        showWatched: _historyAccount != null,
      ),
      episodes: true,
    );
    if (!current() || choice == null || !failure.episodes.any((episode) => episode.key == choice && episode.canPlay))
      return;
    _episodeKey = choice;
    _legacyNumber = null;
    _reload(resetBudget: true, preservePosition: false);
  }

  void _selectEpisode() => unawaited(_chooseEpisode());

  Future<void> _chooseEpisode() async {
    final initializationId = _initializationId;
    final session = _session;
    if (session == null) {
      return;
    }
    if (_panelOpen) return;
    final anime = widget.animeId;
    final selected = _episodeKey;
    final choice = await _showPanel<String>(
      (_) => Consumer(
        builder: (context, sheetRef, _) {
          final account = sheetRef.watch(watchHistoryAccountProvider);
          final canWatch = account != null && account == _historyAccount;
          final history = canWatch ? sheetRef.watch(watchedEpisodesProvider(anime)) : null;
          final confirmed = history != null && !history.isLoading ? history.asData?.value : null;

          return PlayerEpisodeChoicesDialog(
            episodes: session.episodes,
            selectedKey: selected,
            watchedKeys: confirmed ?? const <String>{},
            reversed: widget.reversed,
            showWatched: canWatch,
          );
        },
      ),
      episodes: true,
    );
    if (_isCurrent(initializationId)) {
      _focusMenu(_episodesFocus);
    }
    if (!_isCurrent(initializationId) || choice == null || choice == _episodeKey) {
      return;
    }
    _switchEpisode(session.episodes.where((episode) => episode.key == choice).firstOrNull);
  }

  Future<T?> _showPanel<T>(WidgetBuilder builder, {bool episodes = false}) async {
    _clearEdgeTap();
    _panelOpen = true;
    _interruptSeek();
    _controlsTimer?.cancel();
    try {
      return await (episodes
          ? showPlayerEpisodePanel<T>(context: context, builder: builder)
          : showAppActionSheet<T>(context: context, builder: builder));
    } finally {
      _panelOpen = false;
    }
  }

  void _scheduleControlsHide() {
    _controlsTimer?.cancel();
    if (_panelOpen || (_seekCoordinator?.isHeld ?? false)) {
      return;
    }
    _controlsTimer = Timer(const Duration(seconds: 4), _onControlsTimer);
  }

  Duration _seekNow() => ref.read(playbackSeekClockProvider)?.call() ?? _seekClock.elapsed;

  void _setupSeek(VideoPlayerController player) {
    final duration = player.value.duration.inMicroseconds / Duration.microsecondsPerSecond;
    if (duration <= 0 || !duration.isFinite) return;
    final generation = _initializationId;
    final queue = _seekQueue ??= PlayerSeekQueue(
      seek: (seconds) async {
        if (!_isCurrent(generation) || !identical(_controller, player) || player.value.hasError) return;
        await player.seekTo(Duration(microseconds: (seconds * Duration.microsecondsPerSecond).round()));
      },
      onError: (error, stackTrace) {
        if (_isCurrent(generation) && identical(_controller, player)) {
          player.value = player.value.copyWith(errorDescription: 'Не удалось выполнить команду видеоплеера.');
        }
      },
      onChanged: () {
        scheduleMicrotask(() {
          if (mounted && _isCurrent(generation) && identical(_controller, player)) _seekChanged();
        });
      },
    );
    _seekCoordinator = PlayerSeekCoordinator(
      queue: queue,
      now: _seekNow,
      duration: duration,
      confirmed: player.value.position.inMicroseconds / Duration.microsecondsPerSecond,
    );
  }

  void _seekChanged() {
    _seekTimer?.cancel();
    final seek = _seekCoordinator;
    if (seek == null || _disposed || _popped || !_appResumed || !_routeActive) {
      _seekTicker.stop();
      return;
    }
    seek.advance();
    _publishSeek();
    final deadline = seek.nextDeadline;
    if (deadline != null) {
      final delay = deadline - _seekNow();
      _seekTimer = Timer(delay.isNegative ? Duration.zero : delay, _seekChanged);
    }
    _syncSeekTicker();
  }

  void _onSeekFrame(Duration elapsed) {
    _publishSeek();
    _syncSeekTicker();
  }

  void _syncSeekTicker() {
    final seek = _seekCoordinator;
    final needsFrame =
        !_disposed &&
        !_popped &&
        _appResumed &&
        _routeActive &&
        seek != null &&
        seek.needsFrames(reducedMotion: _seekReducedMotion);
    if (needsFrame && !_seekTicker.isActive) {
      _seekTicker.start();
    } else if (!needsFrame && _seekTicker.isActive) {
      _seekTicker.stop();
    }
  }

  void _interruptSeek() {
    _cancelSeekArm();
    _seekKey = null;
    _scrubbing = false;
    _draggingSeek = false;
    _seekCaptureGeneration++;
    _seekCoordinator?.interrupt();
    _seekChanged();
  }

  void _cancelActiveSeek() {
    if (!_hasUnfinishedSeek) return;
    _cancelSeekGesture();
    if (_controlsVisible && _canAutoHideControls) _scheduleControlsHide();
  }

  void _cancelSeekGesture() {
    _cancelSeekArm();
    _seekKey = null;
    _scrubbing = false;
    _draggingSeek = false;
    _seekCaptureGeneration++;
    _seekCoordinator?.cancel();
    _seekTimer?.cancel();
    _seekTicker.stop();
    _publishSeek();
  }

  void _publishSeek() {
    final seek = _seekCoordinator;
    final player = _controller;
    if (_disposed) return;
    if (seek == null ||
        player == null ||
        !player.value.isInitialized ||
        player.value.hasError ||
        player.value.duration <= Duration.zero) {
      final duration = player?.value.duration ?? Duration.zero;
      _seekVisual.value = PlayerSeekVisual(
        duration: duration > Duration.zero ? duration : Duration.zero,
        target: Duration.zero,
        shown: Duration.zero,
        buffered: Duration.zero,
        enabled: false,
        captureGeneration: _seekCaptureGeneration,
      );
      return;
    }
    final value = player.value;
    Duration asDuration(double seconds) => Duration(
      microseconds: (seconds * Duration.microsecondsPerSecond).round().clamp(0, value.duration.inMicroseconds),
    );
    final origin = seek.origin;
    _seekVisual.value = PlayerSeekVisual(
      duration: value.duration,
      target: asDuration(seek.hasDraft ? seek.target : (seek.echoTarget ?? seek.target)),
      shown: asDuration(seek.shown(reducedMotion: _seekReducedMotion)),
      buffered: playerBufferedAt(value.buffered, value.position, value.duration),
      origin: origin == null ? null : asDuration(origin),
      showTip: seek.hasDraft || seek.echoTarget != null,
      scrubbing: seek.isAccelerating || _draggingSeek,
      enabled: value.isInitialized && !value.hasError,
      captureGeneration: _seekCaptureGeneration,
    );
  }

  void _seekPoint(double seconds) {
    _clearEdgeTap();
    final seek = _seekCoordinator;
    if (seek == null) return;
    if (_isTv) {
      // The timeline keeps focus when dragging hides the center row.
      _seekFocus = _timelineFocus;
      _timelineFocus.requestFocus();
    }
    _scrubbing = true;
    _controlsTimer?.cancel();
    seek.beginAbsolute(seconds);
    _seekChanged();
  }

  void _seekDrag(double seconds) {
    if (!_scrubbing || !(_seekCoordinator?.isHeld ?? false)) return;
    _draggingSeek = true;
    _seekCoordinator?.dragAbsolute(seconds);
    _seekChanged();
  }

  void _seekRelease() {
    if (!_scrubbing || !(_seekCoordinator?.isHeld ?? false)) return;
    _scrubbing = false;
    _draggingSeek = false;
    _seekCoordinator?.releaseAbsolute(reducedMotion: _seekReducedMotion);
    _seekChanged();
    _scheduleControlsHide();
  }

  void _seekRelative(Duration offset) {
    final player = _controller;
    final seek = _seekCoordinator;
    if (_popped || player == null || seek == null || offset == Duration.zero) return;
    seek
      ..begin(offset.isNegative ? -1 : 1)
      ..release(paused: !player.value.isPlaying);
    _seekChanged();
    _showControls();
  }

  void _seekRelativeFromControl(Duration offset) {
    _clearEdgeTap();
    _seekRelative(offset);
  }

  void _onPointerDown(PointerDownEvent event) {
    if (_isTv) {
      _showControls();
    } else {
      _scheduleControlsHide();
    }
  }

  void _rotateScreen() {
    _clearEdgeTap();
    final landscape = MediaQuery.orientationOf(context) == Orientation.landscape;
    unawaited(
      SystemChrome.setPreferredOrientations(
        landscape
            ? [DeviceOrientation.portraitUp]
            : [DeviceOrientation.landscapeLeft, DeviceOrientation.landscapeRight],
      ),
    );
    _showControls();
  }

  void _onVideoTap() {
    final value = _controller?.value;
    if (!_isTv && _controlsVisible && value != null && value.isPlaying && !value.isCompleted) {
      _controlsTimer?.cancel();
      setState(() => _controlsVisible = false);
      _focusNode.requestFocus();
    } else {
      _showControls();
    }
  }

  void _clearEdgeTap() {
    _edgeTapTimer?.cancel();
    _edgeTapTimer = null;
    _edgeTapAt = null;
    _edgeTapPosition = null;
    _edgeTapSide = null;
  }

  void _onVideoTapAt(TapUpDetails details, Rect frame) {
    if (frame.width <= 0 || _panelOpen || _popped) return;
    if (!frame.contains(details.localPosition)) {
      _clearEdgeTap();
      _onVideoTap();
      return;
    }
    final x = (details.localPosition.dx - frame.left) / frame.width;
    var side = 0;
    if (x < .4) {
      side = -1;
    } else if (x > .6) {
      side = 1;
    }
    if (side == 0) {
      _clearEdgeTap();
      _onVideoTap();
      return;
    }
    final instant = _seekNow();
    final lastAt = _edgeTapAt;
    final lastPosition = _edgeTapPosition;
    final matches =
        lastAt != null &&
        lastPosition != null &&
        _edgeTapSide == side &&
        instant - lastAt < const Duration(milliseconds: 320) &&
        (details.globalPosition - lastPosition).distance < 64;
    _edgeTapTimer?.cancel();
    final wasVisible = _controlsVisible;
    if (matches) {
      _seekRelative(Duration(seconds: side * 10));
    } else if (!_controlsVisible) {
      _showControls();
    }
    final deferHide = !matches && wasVisible && _controller?.value.isPlaying == true;
    _edgeTapAt = instant;
    _edgeTapPosition = details.globalPosition;
    _edgeTapSide = side;
    _edgeTapTimer = Timer(const Duration(milliseconds: 320), () {
      _clearEdgeTap();
      if (deferHide && mounted && !_popped && !_panelOpen) _onVideoTap();
    });
  }

  void _showControls() {
    if (!_controlsVisible) {
      setState(() => _controlsVisible = true);
    }
    _scheduleControlsHide();
  }

  void _togglePlayback() {
    _clearEdgeTap();
    final controller = _controller;
    if (controller == null) {
      return;
    }

    _setPlaying(!controller.value.isPlaying);
  }

  void _setPlaying(bool playing) {
    if (_popped) return;
    final intent = ++_playIntent;
    _desiredPlaying = playing;
    _interruptSeek();
    if (!_appResumed) {
      _lifecycleResumePlaying = playing;
      if (playing) {
        return;
      }
    }
    final current = _controller;
    if (current != null && current.value.isPlaying == playing && (!playing || !current.value.isCompleted)) return;
    if (playing) {
      _logger.debugFor<PlayerScreen>('Resuming playback');
      final generation = _initializationId;
      final queue = _seekQueue;
      unawaited(
        _runPlayerCommand((player) async {
          Future<void> playCurrent() async {
            if (!_isCurrent(generation) || !identical(_controller, player) || !_appResumed || intent != _playIntent)
              return;
            // video_player restarts completed media itself; serialize its seek with our queue.
            await player.play();
            if (_isCurrent(generation) && identical(_controller, player) && intent != _playIntent && !_desiredPlaying) {
              await player.pause();
            }
          }

          if (queue == null) {
            await playCurrent();
          } else {
            await queue.runExclusive(playCurrent);
          }
        }),
      );
      _scheduleControlsHide();
    } else {
      _logger.debugFor<PlayerScreen>('Pausing playback');
      unawaited(_runPlayerCommand((player) => player.pause()));
      _controlsTimer?.cancel();
      if (!_controlsVisible) {
        setState(() => _controlsVisible = true);
      }
    }
  }

  bool _isCurrent(int initializationId) =>
      !_disposed &&
      !_popped &&
      initializationId == _initializationId &&
      ref.read(playbackOriginProvider) == _origin &&
      ref.read(authControllerProvider).value?.profileContextGeneration == _accessGeneration;

  Future<void> _runPlayerCommand(Future<void> Function(VideoPlayerController) command) async {
    final player = _controller;
    if (_popped || player == null || !player.value.isInitialized || player.value.hasError) {
      return;
    }
    try {
      await command(player);
    } on Object {
      if (!_disposed && identical(player, _controller)) {
        // A failed native command follows the same bounded recovery as a
        // stream error instead of escaping an unawaited UI callback.
        player.value = player.value.copyWith(errorDescription: 'Не удалось выполнить команду видеоплеера.');
      }
    }
  }

  void _updateScreenAwake() {
    final value = _controller?.value;
    final enabled =
        !_disposed &&
        _routeActive &&
        _appResumed &&
        value != null &&
        value.isInitialized &&
        value.isPlaying &&
        !value.isBuffering &&
        !value.isCompleted &&
        !value.hasError;
    unawaited(_screenAwake.setEnabled(enabled));
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final media = MediaQuery.of(context);
    _seekReducedMotion = media.disableAnimations || media.accessibleNavigation;
    _isTv = AppLayoutScope.isTvOf(context);
    final route = ModalRoute.of(context);
    final observer = Navigator.of(context).widget.observers.whereType<PlayerRouteObserver>().firstOrNull;
    if (route is PageRoute<Object?> && (!identical(_route, route) || !identical(_routeObserver, observer))) {
      _routeObserver?.unsubscribe(this);
      _route = route;
      _routeObserver = observer;
      _routeActive = route.isCurrent;
      observer?.subscribe(this, route);
      _updateScreenAwake();
    }
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (_popped) return;
    final resumed = state == AppLifecycleState.resumed;
    if (_appResumed && !resumed) {
      _clearEdgeTap();
      _lifecycleResumePlaying = _controller?.value.isPlaying ?? _resumePlaying;
      _appResumed = false;
      _scrubbing = false;
      _cancelSeekGesture();
      _seekCoordinator?.cancelPending();
      _controlsTimer?.cancel();
      _updateScreenAwake();
      unawaited(_runPlayerCommand((player) => player.pause()));
    } else if (!_appResumed && resumed) {
      _appResumed = true;
      if (_lifecycleResumePlaying) {
        _lifecycleResumePlaying = false;
        _setPlaying(true);
      }
      _updateScreenAwake();
    }
  }

  @override
  void didPushNext() {
    _clearEdgeTap();
    _routeActive = false;
    _cancelSeekGesture();
    _controlsTimer?.cancel();
    _updateScreenAwake();
  }

  @override
  void didPopNext() {
    _routeActive = true;
    _updateScreenAwake();
  }

  @override
  void didPop() {
    _clearEdgeTap();
    _popped = true;
    _seekCoordinator?.cancelPending();
    _initializationId++;
    _routeActive = false;
    _cancelSeekGesture();
    _controlsTimer?.cancel();
    _updateScreenAwake();
  }

  @override
  void didUpdateWidget(covariant PlayerScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.animeId != widget.animeId ||
        oldWidget.episodeNumber != widget.episodeNumber ||
        oldWidget.episodeKey != widget.episodeKey) {
      if (oldWidget.animeId != widget.animeId) {
        _markedEpisodes.clear();
      }
      _episodeNumber = widget.episodeNumber ?? 0;
      _legacyNumber = widget.episodeNumber;
      _episodeKey = widget.episodeKey;
      _lastReturn = null;
      _quality = PlaybackQuality.high;
      _restart(resetBudget: true, preservePosition: false);
    }
  }

  @override
  void dispose() {
    _logger.debugFor<PlayerScreen>('Disposing player');
    _disposed = true;
    _clearEdgeTap();
    _cancelSeekGesture();
    _seekCoordinator?.cancelPending();
    _seekQueue?.reset();
    _seekTimer?.cancel();
    _seekTicker.dispose();
    _seekVisual.dispose();
    HardwareKeyboard.instance.removeHandler(_observeKey);
    FocusManager.instance.removeListener(_onFocusChanged);
    _updateScreenAwake();
    WidgetsBinding.instance.removeObserver(this);
    _routeObserver?.unsubscribe(this);
    _initializationId++;
    _controlsTimer?.cancel();
    final controller = _controller;
    _controller = null;
    controller?.removeListener(_onPlayerChanged);
    if (controller != null) {
      unawaited(controller.dispose());
    }
    _focusNode.dispose();
    _controlsFocus.dispose();
    _backFocus.dispose();
    _playFocus.dispose();
    _episodesFocus.dispose();
    _qualityFocus.dispose();
    _timelineFocus.dispose();
    if (_isTv) {
      unawaited(SystemChrome.setEnabledSystemUIMode(SystemUiMode.manual, overlays: []));
    } else {
      unawaited(SystemChrome.setPreferredOrientations([]));
      unawaited(SystemChrome.setEnabledSystemUIMode(SystemUiMode.edgeToEdge));
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => PopScope<PlayerReturn>(
    canPop: false,
    onPopInvokedWithResult: (didPop, _) {
      if (!didPop && !_panelOpen) _backToEpisodes();
    },
    child: Scaffold(
      backgroundColor: AppPalette.playerBackground,
      body: Listener(
        onPointerDown: _onPointerDown,
        child: Focus(
          autofocus: true,
          focusNode: _focusNode,
          onKeyEvent: _handleKey,
          child: FutureBuilder<_PlayerData>(future: _future, builder: _buildFuture),
        ),
      ),
    ),
  );
}

final class _SourceUnavailable implements Exception {
  final Failure failure;
  const _SourceUnavailable(this.failure);
}

final class _PlayerData {
  final VideoPlayerController controller;
  final PlaybackSession session;

  const _PlayerData({required this.controller, required this.session});
}

final class _PlaybackInitializationCancelled implements Exception {
  const _PlaybackInitializationCancelled();
}
