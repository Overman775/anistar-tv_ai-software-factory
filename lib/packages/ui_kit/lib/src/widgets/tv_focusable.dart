import 'dart:async';

import 'package:flutter/gestures.dart';
import 'package:flutter/services.dart';
import 'package:material_ui/material_ui.dart';

typedef TvFocusBuilder = Widget Function(BuildContext context, bool focused);
typedef TvFocusStateBuilder = Widget Function(BuildContext context, TvFocusState state);

/// A remote-friendly focus target that keeps activation and visual focus in sync.
class TvFocusable extends StatefulWidget {
  const TvFocusable({
    required this.onPressed,
    required this.stateBuilder,
    super.key,
    this.autofocus = false,
    this.enabled = true,
    this.busy = false,
    this.focusNode,
    this.onFocusChanged,
    this.onLongPressed,
    this.semanticLabel,
    this.selected,
  });

  final bool autofocus;
  final bool enabled;
  final bool busy;
  final FocusNode? focusNode;
  final TvFocusStateBuilder stateBuilder;
  final ValueChanged<bool>? onFocusChanged;
  final VoidCallback? onLongPressed;
  final VoidCallback onPressed;
  final String? semanticLabel;
  final bool? selected;

  @override
  State<TvFocusable> createState() => _TvFocusableState();
}

class _TvFocusableState extends State<TvFocusable> {
  final FocusNode _ownedFocusNode = FocusNode();
  FocusNode get _focusNode => widget.focusNode ?? _ownedFocusNode;
  bool _focused = false;
  bool _pressed = false;
  bool _hovered = false;
  bool get _canActivate => widget.enabled && !widget.busy;
  LogicalKeyboardKey? _heldKey;
  LogicalKeyboardKey? _consumedKey;
  Timer? _holdTimer;
  bool _pointerConsumed = false;
  int? _activePointer;

  @override
  void initState() {
    super.initState();
    _ownedFocusNode.debugLabel = widget.semanticLabel;
  }

  void _setPressed(bool pressed) {
    if (_pressed != pressed) {
      setState(() => _pressed = pressed);
    }
  }

  void _onFocusChange(bool focused) {
    if (_focused == focused) {
      return;
    }
    setState(() {
      _focused = focused;
      if (!focused) {
        _pressed = false;
      }
    });
    if (!focused) {
      _cancelHold();
    }
    widget.onFocusChanged?.call(focused);
  }

  KeyEventResult _onKeyEvent(FocusNode node, KeyEvent event) {
    final key = event.logicalKey;
    final activates =
        key == LogicalKeyboardKey.enter ||
        key == LogicalKeyboardKey.select ||
        key == LogicalKeyboardKey.space ||
        key == LogicalKeyboardKey.gameButtonA;
    if (!activates) {
      return KeyEventResult.ignored;
    }
    if (!_canActivate) {
      _cancelHold();

      return KeyEventResult.handled;
    }
    if (event is KeyUpEvent) {
      _setPressed(false);
    }
    if (event is KeyRepeatEvent) {
      return KeyEventResult.handled;
    }
    if (event is KeyDownEvent) {
      _setPressed(true);
      if (widget.onLongPressed == null) {
        widget.onPressed();
      } else {
        if (_heldKey == null) {
          _heldKey = key;
          _holdTimer = Timer(const Duration(milliseconds: 550), () {
            if (!mounted || _heldKey != key || !_canActivate) return;
            _heldKey = null;
            _setPressed(false);
            _consumedKey = key;
            FocusManager.instance.addEarlyKeyEventHandler(_consumeHold);
            widget.onLongPressed?.call();
          });
        }
      }

      return KeyEventResult.handled;
    }
    if (event is KeyUpEvent && key == _heldKey) {
      _cancelHold();
      widget.onPressed();

      return KeyEventResult.handled;
    }

    return KeyEventResult.ignored;
  }

  // The panel takes focus while OK is still held. Consume the rest of this
  // key sequence before it reaches the newly focused action.
  KeyEventResult _consumeHold(KeyEvent event) {
    if (event.logicalKey != _consumedKey) {
      return KeyEventResult.ignored;
    }
    if (event is KeyUpEvent) {
      _consumedKey = null;
      FocusManager.instance.removeEarlyKeyEventHandler(_consumeHold);
    }

    return KeyEventResult.handled;
  }

  void _cancelHold() {
    _holdTimer?.cancel();
    _holdTimer = null;
    _heldKey = null;
  }

  void _onPointerDown() {
    _cancelHold();
    _pointerConsumed = false;
    _setPressed(true);
    if (widget.onLongPressed != null) {
      _holdTimer = Timer(const Duration(milliseconds: 600), () {
        if (!mounted || !_canActivate) return;
        _pointerConsumed = true;
        _setPressed(false);
        _focusNode.requestFocus();
        widget.onLongPressed?.call();
      });
    }
  }

  void _onTap() {
    if (_pointerConsumed) {
      _pointerConsumed = false;
      return;
    }
    if (!_canActivate) {
      return;
    }
    _cancelHold();
    _setPressed(false);
    _focusNode.requestFocus();
    widget.onPressed();
  }

  void _setHovered(bool hovered) {
    if (_hovered != hovered) {
      setState(() => _hovered = hovered);
    }
  }

  @override
  void didUpdateWidget(TvFocusable oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (!_canActivate) {
      _cancelHold();
      _activePointer = null;
      _pointerConsumed = false;
      _pressed = false;
      _hovered = false;
    }
  }

  @override
  void dispose() {
    _cancelHold();
    FocusManager.instance.removeEarlyKeyEventHandler(_consumeHold);
    _ownedFocusNode.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => Focus(
    autofocus: widget.autofocus,
    canRequestFocus: widget.enabled,
    focusNode: _focusNode,
    onFocusChange: _onFocusChange,
    onKeyEvent: _onKeyEvent,
    child: Semantics(
      button: true,
      focused: _focused,
      selected: widget.selected,
      enabled: _canActivate,
      value: widget.busy ? 'Выполняется' : null,
      onTap: _canActivate ? _onTap : null,
      label: widget.semanticLabel,
      child: MouseRegion(
        cursor: _canActivate ? SystemMouseCursors.click : SystemMouseCursors.basic,
        onEnter: _canActivate ? (_) => _setHovered(true) : null,
        onExit: (_) => _setHovered(false),
        child: Listener(
          onPointerDown: _canActivate
              ? (event) {
                  if (_activePointer != null || event.buttons != kPrimaryButton) return;
                  _activePointer = event.pointer;
                  _onPointerDown();
                }
              : null,
          onPointerUp: (event) {
            if (event.pointer != _activePointer) return;
            _activePointer = null;
            _cancelHold();
            _setPressed(false);
          },
          onPointerCancel: (event) {
            if (event.pointer != _activePointer) return;
            _activePointer = null;
            _cancelHold();
            _setPressed(false);
          },
          child: GestureDetector(
            behavior: HitTestBehavior.opaque,
            excludeFromSemantics: true,
            onTapUp: _canActivate
                ? (_) {
                    _holdTimer?.cancel();
                    _setPressed(false);
                  }
                : null,
            onTapCancel: _canActivate
                ? () {
                    _cancelHold();
                    _setPressed(false);
                  }
                : null,
            onTap: _canActivate ? _onTap : null,
            child: widget.stateBuilder(
              context,
              TvFocusState(
                focused: _focused,
                hovered: _hovered,
                pressed: _pressed,
                enabled: widget.enabled,
                busy: widget.busy,
              ),
            ),
          ),
        ),
      ),
    ),
  );
}

/// Presentation state, independent of the caller's selected or watched status.
@immutable
final class TvFocusState {
  final bool focused;
  final bool hovered;
  final bool pressed;
  final bool enabled;
  final bool busy;

  const TvFocusState({
    required this.focused,
    required this.hovered,
    required this.pressed,
    required this.enabled,
    required this.busy,
  });
}
