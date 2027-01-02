import 'episode_number.dart';

/// The canonical sequence is independent of the displayed direction.
final class EpisodeOrder<T> {
  final List<T> sequence;
  final String? Function(T) keyOf;
  final bool Function(T) available;

  EpisodeOrder(
    Iterable<T> episodes, {
    required EpisodeNumber? Function(T) numberOf,
    required int Function(T) sourceIndexOf,
    required this.keyOf,
    required this.available,
  }) : sequence = _ordered(episodes, numberOf, sourceIndexOf);

  static List<T> _ordered<T>(Iterable<T> episodes, EpisodeNumber? Function(T) numberOf, int Function(T) sourceIndexOf) {
    final values = episodes.toList();
    final allNumbered = values.every((episode) => numberOf(episode) != null);
    values.sort((left, right) {
      final leftNumber = numberOf(left);
      final rightNumber = numberOf(right);
      final numeric = allNumbered && leftNumber != null && rightNumber != null ? leftNumber.compareTo(rightNumber) : 0;
      return numeric != 0 ? numeric : sourceIndexOf(left).compareTo(sourceIndexOf(right));
    });
    return List.unmodifiable(values);
  }

  List<T> displayed({required bool reversed}) => List.unmodifiable(reversed ? sequence.reversed : sequence);

  T? neighbour(String key, {required bool next}) {
    final index = sequence.indexWhere((episode) => keyOf(episode) == key);
    if (index < 0) return null;
    for (var i = index + (next ? 1 : -1); i >= 0 && i < sequence.length; i += next ? 1 : -1) {
      if (available(sequence[i])) return sequence[i];
    }
    return null;
  }
}

/// Variant labels are assigned in source order and never become identity.
Map<String, int> episodeVariants<T>(
  Iterable<T> episodes, {
  required String? Function(T) keyOf,
  required String Function(T) labelOf,
  required int Function(T) sourceIndexOf,
}) {
  final groups = <String, List<T>>{};
  for (final episode in episodes) {
    if (keyOf(episode) == null) continue;
    final label = labelOf(episode).trim().toLowerCase().replaceAll(RegExp(r'\s+'), ' ');
    groups.putIfAbsent(label, () => []).add(episode);
  }
  final variants = <String, int>{};
  for (final group in groups.values) {
    if (group.map(keyOf).toSet().length < 2) continue;
    group.sort((left, right) => sourceIndexOf(left).compareTo(sourceIndexOf(right)));
    for (var index = 0; index < group.length; index++) {
      final key = keyOf(group[index]);
      if (key != null) variants[key] = index + 1;
    }
  }
  return Map.unmodifiable(variants);
}
