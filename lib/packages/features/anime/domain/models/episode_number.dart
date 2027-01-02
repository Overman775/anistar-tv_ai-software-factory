import 'package:meta/meta.dart';

@immutable
/// An exact positive episode number, without floating-point conversion.
final class EpisodeNumber implements Comparable<EpisodeNumber> {
  const EpisodeNumber._(this.whole, this.fraction);

  final String whole;
  final String fraction;

  static EpisodeNumber? parse(String label) {
    final text = label.trim();
    final match = RegExp(
      r'^(?:(?:серия|эпизод|спешл)\s+([0-9]+(?:[.,][0-9]+)?)|([0-9]+(?:[.,][0-9]+)?)(?:\s+(?:серия|эпизод|спешл))?)(?:\s+END)?$',
      caseSensitive: false,
    ).firstMatch(text);
    if (match == null) return null;
    final numeric = match.group(1) ?? match.group(2);
    if (numeric == null) return null;
    final parts = numeric.replaceAll(',', '.').split('.');
    final whole = parts.first.replaceFirst(RegExp(r'^0+(?=\d)'), '');
    final fraction = parts.length == 2 ? parts.last.replaceFirst(RegExp(r'0+$'), '') : '';
    if (whole == '0' && fraction.isEmpty) return null;
    return EpisodeNumber._(whole, fraction);
  }

  @override
  int compareTo(EpisodeNumber other) {
    final width = whole.length.compareTo(other.whole.length);
    if (width != 0) return width;
    final integral = whole.compareTo(other.whole);
    if (integral != 0) return integral;
    final length = fraction.length > other.fraction.length ? fraction.length : other.fraction.length;
    return fraction.padRight(length, '0').compareTo(other.fraction.padRight(length, '0'));
  }

  @override
  bool operator ==(Object other) => other is EpisodeNumber && whole == other.whole && fraction == other.fraction;

  @override
  int get hashCode => Object.hash(whole, fraction);

  @override
  String toString() => fraction.isEmpty ? whole : '$whole.$fraction';
}
