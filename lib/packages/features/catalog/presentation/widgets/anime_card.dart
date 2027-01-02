import 'package:material_ui/material_ui.dart';
import 'package:ui_kit/ui_kit.dart';

import '../../../common/presentation/rating_presentation.dart';
import '../../domain/models/anime_summary.dart';
import '../poster_press_intent.dart';
import 'anime_rating_badge.dart';

class AnimeCard extends StatelessWidget {
  const AnimeCard({
    required this.anime,
    required this.onTap,
    super.key,
    this.autofocus = false,
    this.onFocusChanged,
    this.onLongPressed,
    this.isFavorite,
    this.showFavorite = true,
    this.focusNode,
    this.rail = false,
    this.selected = false,
  });

  final AnimeSummary anime;
  final bool autofocus;
  final bool? isFavorite;
  final bool showFavorite;
  final FocusNode? focusNode;
  final bool rail;
  final bool selected;
  final ValueChanged<bool>? onFocusChanged;
  final VoidCallback onTap;
  final VoidCallback? onLongPressed;

  @override
  Widget build(BuildContext context) {
    final longPressed = onLongPressed;
    if (longPressed == null) return _card(context, null);
    return PosterPressIntent(onLongPressed: longPressed, builder: _card);
  }

  Widget _card(BuildContext context, VoidCallback? guardedLongPress) => MediaCard(
    label: anime.title,
    caption: rail ? null : anime.year,
    titleStyle: rail ? AppTypography.railCardTitleOf(context) : null,
    imageUrl: anime.posterUri?.toString(),
    heroTag: rail ? null : 'anime-poster-${anime.id}',
    focusNode: focusNode,
    autofocus: autofocus,
    onFocusChanged: onFocusChanged,
    onPressed: onTap,
    onLongPressed: guardedLongPress,
    showBookmark: showFavorite && (isFavorite ?? anime.isFavorite) == true,
    badges: rail ? const [] : [AnimeRatingBadge(rating: anime.rating)],
    ratingLabel: rail ? RatingPresentation.from(anime.rating)?.label : null,
    selected: selected,
    scaleOnFocus: !rail,
  );
}
