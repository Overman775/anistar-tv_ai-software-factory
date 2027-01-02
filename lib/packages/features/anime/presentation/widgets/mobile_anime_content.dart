import 'dart:async';

import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../domain/models/anime_episode.dart';
import '../../domain/models/anime_screen_data.dart';
import 'anime_card_actions.dart';
import 'anime_hero.dart';
import 'episode_card.dart';
import 'episode_grid.dart';

/// Touch composition shares route disclosure and selection with the TV profile.
class MobileAnimeContent extends StatelessWidget {
  const MobileAnimeContent({
    required this.data,
    required this.watched,
    required this.onEpisodeTap,
    required this.onRefresh,
    required this.controller,
    required this.expanded,
    required this.onToggleDetails,
    required this.disclosure,
    this.selectedEpisode,
    this.favoriteAction,
    this.variants = const {},
    this.orderAction,
    this.revealRevision = 0,
    super.key,
  });

  final AnimeScreenData data;
  List<AnimeEpisode> get episodes => data.episodes;
  final Set<String> watched;
  final bool expanded;
  final VoidCallback onToggleDetails;
  final String? selectedEpisode;
  final AnimeDisclosure disclosure;
  Widget? get filterActions => expanded ? disclosure.child.metadata : null;
  final Widget? favoriteAction;
  final Map<String, int> variants;
  final Widget? orderAction;
  final int revealRevision;
  final ValueChanged<AnimeEpisode> onEpisodeTap;
  final Future<void> Function() onRefresh;
  final ScrollController controller;

  @override
  Widget build(BuildContext context) => RefreshIndicator(
    key: const ValueKey('mobile-anime-refresh'),
    onRefresh: onRefresh,
    child: CustomScrollView(
      controller: controller,
      physics: const AlwaysScrollableScrollPhysics(),
      slivers: [
        SliverPadding(
          padding: EdgeInsets.fromLTRB(
            AppLayoutScope.horizontalPaddingOf(context),
            12,
            AppLayoutScope.horizontalPaddingOf(context),
            0,
          ),
          sliver: SliverToBoxAdapter(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Semantics(header: true, child: Text(data.details.title, style: AppTypography.detailTitleOf(context))),
                const SizedBox(height: AppSpacing.lg),
                AnimeCardActions(
                  showFavorite: favoriteAction != null,
                  showDetails: episodes.isNotEmpty,
                  expanded: expanded,
                  onToggleDetails: onToggleDetails,
                  favoriteAction: favoriteAction,
                ),
                disclosure,
                const SizedBox(height: AppSpacing.xl),
                if (episodes.isEmpty)
                  const Text('Список серий недоступен')
                else
                  AppSectionHeader(
                    title: 'Серии',
                    titleStyle: AppTypography.sectionTitleOf(context),
                    trailing: orderAction,
                  ),
                const SizedBox(height: AppSpacing.md),
              ],
            ),
          ),
        ),
        SliverPadding(
          padding: EdgeInsets.fromLTRB(
            AppLayoutScope.horizontalPaddingOf(context),
            0,
            AppLayoutScope.horizontalPaddingOf(context),
            32 + MediaQuery.paddingOf(context).bottom,
          ),
          sliver: _MobileEpisodeGrid(
            episodes: episodes,
            selectedEpisode: selectedEpisode,
            watched: watched,
            variants: variants,
            onEpisodeTap: onEpisodeTap,
            controller: controller,
            revealRevision: revealRevision,
          ),
        ),
      ],
    ),
  );
}

class _MobileEpisodeGrid extends StatefulWidget {
  const _MobileEpisodeGrid({
    required this.episodes,
    required this.selectedEpisode,
    required this.watched,
    required this.variants,
    required this.onEpisodeTap,
    required this.controller,
    required this.revealRevision,
  });
  final List<AnimeEpisode> episodes;
  final String? selectedEpisode;
  final Set<String> watched;
  final Map<String, int> variants;
  final ValueChanged<AnimeEpisode> onEpisodeTap;
  final ScrollController controller;
  final int revealRevision;
  @override
  State<_MobileEpisodeGrid> createState() => _MobileEpisodeGridState();
}

class _MobileEpisodeGridState extends State<_MobileEpisodeGrid> {
  final _gridKey = GlobalKey();
  EpisodeGrid? _geometry;
  double? _width;
  int _revealGeneration = 0;

  @override
  void didUpdateWidget(covariant _MobileEpisodeGrid oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.revealRevision != widget.revealRevision) _scheduleReveal();
  }

  void _scheduleReveal() {
    final generation = ++_revealGeneration;
    WidgetsBinding.instance.addPostFrameCallback((_) => unawaited(_reveal(generation)));
  }

  Future<void> _reveal(int generation) async {
    final gridContext = _gridKey.currentContext;
    if (!mounted ||
        generation != _revealGeneration ||
        widget.selectedEpisode == null ||
        gridContext == null ||
        !widget.controller.hasClients ||
        ModalRoute.isCurrentOf(context) == false)
      return;
    await Scrollable.ensureVisible(gridContext, alignment: 0);
    if (!mounted || generation != _revealGeneration || !widget.controller.hasClients) return;
    final index = widget.episodes.indexWhere((episode) => episode.key == widget.selectedEpisode);
    final geometry = _geometry;
    if (index < 0 || geometry == null) return;
    final position = widget.controller.position;
    widget.controller.jumpTo(
      (position.pixels + geometry.rowOffset(index)).clamp(position.minScrollExtent, position.maxScrollExtent),
    );
  }

  @override
  Widget build(BuildContext context) => SliverLayoutBuilder(
    builder: (context, constraints) {
      final width = constraints.crossAxisExtent;
      if (_width != null && _width != width) _scheduleReveal();
      _width = width;
      final geometry = EpisodeGrid.measure(context, width, widget.episodes, tv: false, variants: widget.variants);
      _geometry = geometry;
      return SliverGrid.builder(
        key: _gridKey,
        gridDelegate: SliverGridDelegateWithFixedCrossAxisCount(
          crossAxisCount: geometry.columns,
          mainAxisSpacing: geometry.rowGap,
          crossAxisSpacing: geometry.columnGap,
          mainAxisExtent: geometry.tileHeight,
        ),
        itemCount: widget.episodes.length,
        findChildIndexCallback: (key) {
          if (key is! ValueKey<String>) return null;
          final index = widget.episodes.indexWhere(
            (episode) => 'mobile-episode-${episode.key ?? episode.sourceIndex}' == key.value,
          );
          return index < 0 ? null : index;
        },
        itemBuilder: (context, index) {
          final episode = widget.episodes[index];
          return EpisodeCard(
            key: ValueKey('mobile-episode-${episode.key ?? episode.sourceIndex}'),
            episode: episode,
            episodeHeight: geometry.tileHeight,
            selected: widget.selectedEpisode != null && widget.selectedEpisode == episode.key,
            isWatched: widget.watched.contains(episode.key),
            variant: widget.variants[episode.key],
            onTap: () => widget.onEpisodeTap(episode),
          );
        },
      );
    },
  );
}
