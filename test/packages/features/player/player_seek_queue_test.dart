import 'dart:async';

import 'package:anistar_tv/packages/features/player/presentation/player_seek_queue.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('a slow seek keeps only the latest pending target', () async {
    final commands = <double>[];
    final pending = <Completer<void>>[];
    final queue =
        PlayerSeekQueue(
            seek: (value) {
              commands.add(value);
              final completer = Completer<void>();
              pending.add(completer);
              return completer.future;
            },
            onError: (error, stack) => fail('Unexpected seek failure: $error'),
          )
          ..submit(10, confirmed: 0)
          ..submit(20, confirmed: 0)
          ..submit(30, confirmed: 0);
    expect(commands, [10]);
    pending.first.complete();
    await Future<void>.delayed(Duration.zero);
    expect(commands, [10, 30]);
    pending.last.complete();
    await Future<void>.delayed(Duration.zero);
    expect(queue.pending, isNull);
  });

  test('reset discards a late completion and its queued target', () async {
    final pending = Completer<void>();
    final commands = <double>[];
    final queue =
        PlayerSeekQueue(
            seek: (value) {
              commands.add(value);
              return pending.future;
            },
            onError: (error, stack) => fail('Unexpected seek failure: $error'),
          )
          ..submit(10, confirmed: 0)
          ..submit(20, confirmed: 0)
          ..reset();
    pending.complete();
    await Future<void>.delayed(Duration.zero);
    expect(commands, [10]);
    expect(queue.pending, isNull);
  });

  test('cancelling queued intent keeps the active command serialized', () async {
    final commands = <double>[];
    final pending = <Completer<void>>[];
    PlayerSeekQueue(
        seek: (value) {
          commands.add(value);
          final completer = Completer<void>();
          pending.add(completer);
          return completer.future;
        },
        onError: (error, stack) => fail('Unexpected seek failure: $error'),
      )
      ..submit(10, confirmed: 0)
      ..submit(20, confirmed: 0)
      ..cancelQueued()
      ..submit(30, confirmed: 0);
    expect(commands, [10]);
    pending.first.complete();
    await Future<void>.delayed(Duration.zero);
    expect(commands, [10, 30]);
    pending.last.complete();
  });

  test('completed replay waits for an active seek and serializes later seeks', () async {
    final commands = <double>[];
    final first = Completer<void>();
    final replay = Completer<void>();
    var replayStarted = false;
    final queue = PlayerSeekQueue(
      seek: (value) {
        commands.add(value);
        return value == 10 ? first.future : Future<void>.value();
      },
      onError: (error, stack) => fail('Unexpected seek failure: $error'),
    )..submit(10, confirmed: 0);
    final completion = queue.runExclusive(() {
      replayStarted = true;
      return replay.future;
    });
    queue.submit(30, confirmed: 0);
    expect(replayStarted, isFalse);
    expect(commands, [10]);
    first.complete();
    await Future<void>.delayed(Duration.zero);
    expect(replayStarted, isTrue);
    expect(commands, [10]);
    replay.complete();
    await completion;
    expect(commands, [10, 30]);
  });
}
