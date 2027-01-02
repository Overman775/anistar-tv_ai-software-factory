import 'package:video_player/video_player.dart';

String formatPlayerTime(Duration value, {Duration? duration}) {
  final hours = (duration ?? value).inHours > 0;
  final minuteValue = hours ? value.inMinutes.remainder(60) : value.inMinutes;
  final minutes = hours ? minuteValue.toString().padLeft(2, '0') : minuteValue.toString();
  final seconds = value.inSeconds.remainder(60).toString().padLeft(2, '0');

  return hours ? '${value.inHours}:$minutes:$seconds' : '$minutes:$seconds';
}

String formatSeekOffset(Duration target, Duration origin, Duration duration) {
  final delta = target.inSeconds - origin.inSeconds;
  if (delta == 0) {
    if (target == Duration.zero) return 'Начало';
    if (target == duration) return 'Конец';
    return '0\u00a0с';
  }
  final magnitude = delta.abs();
  final text = magnitude < 60 ? '$magnitude\u00a0с' : formatPlayerTime(Duration(seconds: magnitude));
  return '${delta < 0 ? '−' : '+'}$text';
}

/// Buffered end for the range containing the actual native position.
Duration playerBufferedAt(Iterable<DurationRange> ranges, Duration position, Duration duration) {
  for (final range in ranges) {
    if (range.start <= position && position <= range.end) {
      return Duration(microseconds: range.end.inMicroseconds.clamp(0, duration.inMicroseconds));
    }
  }
  return Duration.zero;
}
