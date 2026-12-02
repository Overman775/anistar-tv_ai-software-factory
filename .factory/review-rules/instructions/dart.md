# Dart review instructions

Trace asynchronous state changes across awaits and disposal. Check cancellation,
error propagation, and the callers that consume an updated result or state.
When a Flutter widget changes, trace which states rebuild it and which widget,
integration, or golden tests cover the changed behavior.
