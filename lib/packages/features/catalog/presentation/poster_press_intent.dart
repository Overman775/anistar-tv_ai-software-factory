import 'package:flutter/gestures.dart';
import 'package:material_ui/material_ui.dart';

/// Keeps the existing poster activation while rejecting a hold that became a drag.
class PosterPressIntent extends StatefulWidget {
  const PosterPressIntent({required this.onLongPressed, required this.builder, super.key});

  final VoidCallback onLongPressed;
  final Widget Function(BuildContext context, VoidCallback onLongPressed) builder;

  @override
  State<PosterPressIntent> createState() => _PosterPressIntentState();
}

class _PosterPressIntentState extends State<PosterPressIntent> {
  int? _pointer;
  Offset? _origin;
  bool _moved = false;

  void _longPressed() {
    if (_pointer != null && _moved) return;
    widget.onLongPressed();
  }

  @override
  Widget build(BuildContext context) => Listener(
    onPointerDown: (event) {
      if (_pointer != null || event.buttons != kPrimaryButton) return;
      _pointer = event.pointer;
      _origin = event.position;
      _moved = false;
    },
    onPointerMove: (event) {
      final origin = _origin;
      if (event.pointer == _pointer &&
          origin != null &&
          (event.position - origin).distanceSquared > kTouchSlop * kTouchSlop) {
        _moved = true;
      }
    },
    onPointerUp: (event) {
      if (event.pointer != _pointer) return;
      _pointer = null;
      _origin = null;
    },
    onPointerCancel: (event) {
      if (event.pointer != _pointer) return;
      _pointer = null;
      _origin = null;
    },
    child: widget.builder(context, _longPressed),
  );
}
