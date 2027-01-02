import 'package:anistar_tv/packages/features/player/presentation/player_seek_coordinator.dart';
import 'package:anistar_tv/packages/features/player/presentation/player_seek_queue.dart';
import 'package:anistar_tv/packages/features/player/presentation/player_seek_state.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('measured hold follows the approved curve independent of sampling', () {
    const cases = <(double, double, double)>[
      (90, 29.51807, 55.657),
      (1440, 73.34512, 283.20232),
      (3600, 73.46, 417.77614),
      (7200, 73.58764, 567.30260),
    ];
    for (final (duration, atThree, atFive) in cases) {
      final state = PlayerSeekState.start(duration: duration, position: 0, direction: 1, now: Duration.zero);
      expect(state.targetAt(const Duration(seconds: 3)), closeTo(atThree, .001));
      expect(state.targetAt(const Duration(seconds: 5)), closeTo(atFive, .001));
      expect(state.isShortAt(const Duration(milliseconds: 309)), isTrue);
      expect(state.isShortAt(const Duration(milliseconds: 310)), isFalse);
    }
  });

  test('30, 60 and 120 Hz frame samples and release preserve the measured curve', () {
    const cases = <(double, double, double)>[
      (90, 29.51807, 55.657),
      (1440, 73.34512, 283.20232),
      (3600, 73.46, 417.77614),
      (7200, 73.58764, 567.30260),
    ];
    for (final rate in [30, 60, 120]) {
      for (final (duration, atThree, atFive) in cases) {
        var clock = Duration.zero;
        final commands = <double>[];
        final queue = PlayerSeekQueue(
          seek: (value) async => commands.add(value),
          onError: (error, stack) => fail('Unexpected seek failure: $error'),
        );
        final coordinator = PlayerSeekCoordinator(queue: queue, now: () => clock, duration: duration, confirmed: 0)
          ..begin(1);
        for (var frame = 1; frame <= rate * 5; frame++) {
          clock = Duration(microseconds: (frame * Duration.microsecondsPerSecond / rate).round());
          expect(coordinator.target, inInclusiveRange(0, duration));
          if (frame == rate * 3) {
            expect(coordinator.target, closeTo(atThree, .001));
            expect(coordinator.shown(reducedMotion: true), closeTo(atThree, .001));
          }
        }
        expect(coordinator.target, closeTo(atFive, .001));
        coordinator.release(paused: false);
        expect(commands.single, closeTo(atFive, .001));
      }
    }
  });

  test('frame demand stops after cancellation and static point movement', () {
    var clock = Duration.zero;
    final queue = PlayerSeekQueue(
      seek: (_) async => fail('Unexpected native seek'),
      onError: (error, stack) => fail('$error'),
    );
    final coordinator = PlayerSeekCoordinator(queue: queue, now: () => clock, duration: 90, confirmed: 0)..begin(1);
    expect(coordinator.needsFrames(reducedMotion: true), isTrue);
    coordinator.cancel();
    expect(coordinator.needsFrames(reducedMotion: false), isFalse);
    coordinator.beginAbsolute(30);
    expect(coordinator.needsFrames(reducedMotion: true), isFalse);
    expect(coordinator.needsFrames(reducedMotion: false), isTrue);
    clock = const Duration(milliseconds: 165);
    expect(coordinator.needsFrames(reducedMotion: false), isFalse);
    coordinator.dragAbsolute(35);
    expect(coordinator.needsFrames(reducedMotion: false), isFalse);
  });

  test('reversal advances old direction before its immediate opposite step', () {
    final state = PlayerSeekState.start(duration: 3600, position: 1800, direction: 1, now: Duration.zero);
    final reversed = state.reverse(const Duration(seconds: 3));
    expect(reversed.targetAt(const Duration(seconds: 3)), closeTo(1863.46, .001));
    expect(reversed.targetAt(const Duration(milliseconds: 3500)), closeTo(1860.406419, .001));
    expect(PlayerSeekState.start(duration: 8, position: 0, direction: 1, now: Duration.zero).step, 8);
  });
  test('three steps commit at 160ms and echo expires at 570ms', () {
    var clock = Duration.zero;
    final seeks = <double>[];
    final queue = PlayerSeekQueue(
      seek: (value) async {
        seeks.add(value);
      },
      onError: (error, stack) => fail('Unexpected seek failure: $error'),
    );
    final coordinator = PlayerSeekCoordinator(queue: queue, now: () => clock, duration: 90, confirmed: 45);
    for (var i = 0; i < 3; i++) {
      coordinator
        ..begin(1)
        ..release(paused: false);
    }
    clock = const Duration(milliseconds: 159);
    coordinator.advance();
    expect(seeks, isEmpty);
    clock = const Duration(milliseconds: 160);
    coordinator.advance();
    expect(seeks, [75]);
    clock = const Duration(milliseconds: 569);
    coordinator.advance();
    expect(coordinator.echoTarget, 75);
    clock = const Duration(milliseconds: 570);
    coordinator.advance();
    expect(coordinator.echoTarget, isNull);
  });

  test('opposite steps cancel even when playback advances', () {
    var clock = Duration.zero;
    final seeks = <double>[];
    final queue = PlayerSeekQueue(
      seek: (value) async {
        seeks.add(value);
      },
      onError: (error, stack) => fail('Unexpected seek failure: $error'),
    );
    final coordinator = PlayerSeekCoordinator(queue: queue, now: () => clock, duration: 90, confirmed: 45)
      ..begin(1)
      ..release(paused: false)
      ..confirmed = 47
      ..begin(-1)
      ..release(paused: false);
    clock = const Duration(milliseconds: 160);
    coordinator.advance();
    expect(seeks, isEmpty);
  });

  test('cancel clears held state before and after the hold threshold', () {
    var clock = Duration.zero;
    final seeks = <double>[];
    final queue = PlayerSeekQueue(
      seek: (value) async {
        seeks.add(value);
      },
      onError: (error, stack) => fail('Unexpected seek failure: $error'),
    );
    final coordinator = PlayerSeekCoordinator(queue: queue, now: () => clock, duration: 90, confirmed: 0)
      ..begin(1)
      ..cancel();
    expect(coordinator.isHeld, isFalse);
    coordinator
      ..release(paused: false)
      ..begin(1);
    clock = const Duration(milliseconds: 400);
    coordinator
      ..cancel()
      ..release(paused: false);
    expect(coordinator.isHeld, isFalse);
    expect(seeks, isEmpty);
  });

  test('repeated held direction keeps original time', () {
    var clock = Duration.zero;
    final queue = PlayerSeekQueue(
      seek: (_) async => fail('Unexpected native seek'),
      onError: (error, stack) => fail('$error'),
    );
    final coordinator = PlayerSeekCoordinator(queue: queue, now: () => clock, duration: 90, confirmed: 0)..begin(1);
    clock = const Duration(seconds: 3);
    final before = coordinator.target;
    coordinator.begin(1);
    expect(coordinator.target, before);
  });

  test('new step starts from released visual without extrapolating a hold', () {
    var clock = Duration.zero;
    final queue = PlayerSeekQueue(
      seek: (_) async => fail('Unexpected native seek'),
      onError: (error, stack) => fail('$error'),
    );
    final coordinator = PlayerSeekCoordinator(queue: queue, now: () => clock, duration: 90, confirmed: 0)..begin(1);
    clock = const Duration(milliseconds: 300);
    coordinator.release(paused: false);
    clock = const Duration(milliseconds: 400);
    final before = coordinator.shown();
    coordinator.begin(1);
    expect(coordinator.shown(), closeTo(before, .000001));
    expect(coordinator.target, 20);
  });

  test('point waits for animation while drag commits exact clamped target', () {
    var clock = Duration.zero;
    final seeks = <double>[];
    final queue = PlayerSeekQueue(
      seek: (value) async {
        seeks.add(value);
      },
      onError: (error, stack) => fail('$error'),
    );
    final coordinator = PlayerSeekCoordinator(queue: queue, now: () => clock, duration: 90, confirmed: 0)
      ..beginAbsolute(40.25);
    expect(coordinator.origin, 0);
    coordinator.releaseAbsolute(reducedMotion: false);
    expect(coordinator.nextDeadline, const Duration(milliseconds: 165));
    clock = const Duration(milliseconds: 164);
    coordinator.advance();
    expect(seeks, isEmpty);
    clock = const Duration(milliseconds: 165);
    coordinator.advance();
    expect(seeks, [40.25]);
    expect(coordinator.echoIsRelative, isFalse);
    coordinator
      ..beginAbsolute(20)
      ..dragAbsolute(100)
      ..releaseAbsolute(reducedMotion: false);
    expect(queue.queued, 90);
    coordinator.releaseAbsolute(reducedMotion: false);
    expect(queue.queued, 90);
  });
}
