/// Neutral episode caption for visual surfaces and their accessibility labels.
class EpisodeCaption {
  const EpisodeCaption({
    required this.number,
    required this.title,
    this.numberText,
    this.named = false,
    this.titleIsNumber = false,
  });

  final int number;
  final String title;
  final String? numberText;
  final bool named;
  final bool titleIsNumber;

  String get numberLabel => named ? title : 'Серия ${numberText ?? number}';

  String? get descriptiveTitle {
    final normalized = title.trim().toLowerCase().replaceAll(RegExp(r'\s+'), ' ');

    return named ||
            titleIsNumber ||
            normalized.isEmpty ||
            normalized == numberLabel.toLowerCase() ||
            normalized == numberText?.toLowerCase()
        ? null
        : title;
  }

  String semanticLabel({required bool isWatched}) {
    final description = descriptiveTitle;

    return '$numberLabel${description == null ? '' : ', $description'}${isWatched ? ', просмотрена' : ''}';
  }
}
