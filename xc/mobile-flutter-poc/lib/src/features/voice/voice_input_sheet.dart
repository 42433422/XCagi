import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:speech_to_text/speech_to_text.dart';

import '../../theme/app_theme.dart';
import '../../platform/android_record_audio_permission.dart';
import '../../platform/speech_recognition_support.dart';

class VoiceInputBar extends StatefulWidget {
  const VoiceInputBar(
      {super.key,
      this.speech,
      this.review = false,
      this.onDraft,
      required this.onKeyboard,
      required this.onResult});
  final bool review;
  final SpeechToText? speech;
  final VoidCallback onKeyboard;
  final ValueChanged<String> onResult;
  final ValueChanged<String>? onDraft;

  @override
  State<VoiceInputBar> createState() => _VoiceInputBarState();
}

class _VoiceInputBarState extends State<VoiceInputBar>
    with WidgetsBindingObserver {
  Object? _session;
  late final speech = widget.speech ?? SpeechToText();
  Timer? _deadline;
  bool _cancel = false, _released = false, _ready = false;
  String _words = '', _preview = '';

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state != AppLifecycleState.resumed && _session != null) _reset();
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _clear();
    super.dispose();
  }

  void _clear() {
    _deadline?.cancel();
    _session = null;
    if (_ready) {
      speech.statusListener = null;
      speech.errorListener = null;
      unawaited(speech.cancel().catchError((_) {}));
    }
    _ready = _released = _cancel = false;
    _words = _preview = '';
  }

  void _reset([String? message]) {
    setState(_clear);
    if (message != null) {
      ScaffoldMessenger.of(context)
        ..hideCurrentSnackBar()
        ..showSnackBar(SnackBar(
            content: Text(message), duration: const Duration(seconds: 2)));
    }
  }

  Future<void> _start(LongPressStartDetails details) async {
    if (_session != null) return;
    final token = Object();
    setState(() => _session = token);
    try {
      final granted =
          await const AndroidRecordAudioPermission().ensureGranted();
      if (_session != token) return;
      if (!granted) return _reset('请允许麦克风权限后再按住说话');
      final available = await prepareSpeech(speech);
      if (_session != token) return;
      if (!available) return _reset(speechRecognitionUnavailableMessage);
      speech.errorListener = (error) {
        if (_session == token && _words.isEmpty) {
          _incomplete(speechFailure(error.errorMsg));
        }
      };
      speech.statusListener = (status) {
        if (_session == token &&
            status == SpeechToText.doneStatus &&
            _words.isEmpty) {
          _incomplete('没听清，请再试一次');
        }
      };
      _ready = true;
      await speech
          .listen(
            listenOptions: mandarinDictation(),
            onResult: (result) {
              if (_session != token || _words.isNotEmpty) return;
              final text = result.recognizedWords.trim();
              if (text.isEmpty) return;
              setState(() {
                _preview = text;
                if (result.finalResult) _words = text;
              });
              if (_released && result.finalResult) _finish();
            },
          )
          .timeout(const Duration(seconds: 5));
      if (_session == token && !_released) {
        setState(() {});
        HapticFeedback.lightImpact();
      }
    } catch (_) {
      if (_session == token) _incomplete(speechRecognitionUnavailableMessage);
    }
  }

  void _incomplete(String reason) {
    final draft = _preview;
    final keep = _released &&
        !_cancel &&
        draft.isNotEmpty &&
        widget.onDraft != null &&
        ModalRoute.isCurrentOf(context) == true;
    _reset(keep ? '识别未完成，已保留草稿，请核对后发送' : reason);
    if (keep) widget.onDraft!(draft);
  }

  void _finish() {
    final text = _words;
    if (text.isEmpty) return _reset('没听清，请再试一次');
    _reset();
    if (ModalRoute.isCurrentOf(context) == true) widget.onResult(text);
  }

  Future<void> _end(LongPressEndDetails details) async {
    final token = _session;
    if (token == null || _released) return;
    if (!_ready || _cancel || details.globalPosition.dy < _origin - 60) {
      return _reset();
    }
    setState(() => _released = true);
    if (_words.isNotEmpty) return _finish();
    _deadline =
        Timer(const Duration(seconds: 4), () => _incomplete('没听清，请再试一次'));
    try {
      await speech.stop();
    } catch (_) {
      if (_session == token) _incomplete(speechRecognitionUnavailableMessage);
    }
  }

  double _origin = 0;

  @override
  Widget build(BuildContext context) {
    final colors = Theme.of(context).colorScheme;
    final active = _session != null;
    final label = !active
        ? '按住说话'
        : _released
            ? '正在识别…'
            : _cancel
                ? '松开取消'
                : !_ready
                    ? '正在准备…'
                    : widget.review
                        ? '松开转文字 · 上滑取消'
                        : '松开发送 · 上滑取消';
    return SafeArea(
        top: false,
        child: Padding(
          padding: const EdgeInsets.fromLTRB(6, 8, 16, 8),
          child: Column(mainAxisSize: MainAxisSize.min, children: [
            if (active && !_cancel && _preview.isNotEmpty)
              Padding(
                  padding:
                      const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
                  child: Text(_preview,
                      maxLines: 3, overflow: TextOverflow.ellipsis)),
            Row(children: [
              IconButton(
                  tooltip: '键盘输入',
                  onPressed: active ? null : widget.onKeyboard,
                  icon: const Icon(Icons.keyboard_outlined)),
              Expanded(
                  child: GestureDetector(
                behavior: HitTestBehavior.opaque,
                onLongPressStart: (d) {
                  _origin = d.globalPosition.dy;
                  _start(d);
                },
                onLongPressMoveUpdate: (d) {
                  final cancel = d.offsetFromOrigin.dy < -60;
                  if (active && !_released && cancel != _cancel) {
                    HapticFeedback.selectionClick();
                    setState(() => _cancel = cancel);
                  }
                },
                onLongPressCancel: () {
                  if (_session != null && !_released) _reset();
                },
                onLongPressEnd: _end,
                child: AnimatedContainer(
                  duration: AppTheme.motionDuration(context),
                  height: 48,
                  alignment: Alignment.center,
                  decoration: BoxDecoration(
                      borderRadius: BorderRadius.circular(24),
                      color: _cancel
                          ? colors.error
                          : active
                              ? colors.primary
                              : colors.surfaceContainerHighest),
                  child: Text(label,
                      style: TextStyle(
                          fontSize: 16,
                          fontWeight: FontWeight.w600,
                          color: _cancel
                              ? colors.onError
                              : active
                                  ? colors.onPrimary
                                  : colors.onSurface)),
                ),
              )),
            ]),
          ]),
        ));
  }
}
