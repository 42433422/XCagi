import 'dart:async';

import 'package:flutter/foundation.dart' show defaultTargetPlatform;
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:speech_to_text/speech_to_text.dart';
import 'package:waveform_flutter/waveform_flutter.dart';

import '../../theme/app_theme.dart';
import '../../platform/android_record_audio_permission.dart';
import '../../platform/speech_recognition_support.dart';

class VoiceInputBar extends StatefulWidget {
  const VoiceInputBar(
      {super.key,
      this.speech,
      this.beforeListening,
      this.review = false,
      this.onDraft,
      required this.onKeyboard,
      required this.onResult});
  final Future<void> Function()? beforeListening;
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
  final _levels = _SpeechLevels();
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
    _levels.dispose();
    super.dispose();
  }

  void _clear() {
    _deadline?.cancel();
    _levels.clear();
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
      await widget.beforeListening?.call();
      if (_session != token) return;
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
        if (_session != token) return;
        if (status != SpeechToText.listeningStatus) _levels.clear();
        if (status == SpeechToText.doneStatus && _words.isEmpty) {
          _incomplete('没听清，请再试一次');
        }
      };
      _ready = true;
      await speech
          .listen(
            listenOptions: mandarinDictation(),
            onSoundLevelChange: (level) {
              if (_session == token &&
                  !_released &&
                  !_cancel &&
                  _words.isEmpty) {
                _levels.sample(level);
              }
            },
            onResult: (result) {
              if (_session != token || _words.isNotEmpty) return;
              final text = result.recognizedWords.trim();
              if (text.isEmpty) return;
              if (result.finalResult) _levels.clear();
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
    _levels.clear();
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
            if (active && _ready && !_released && !_cancel && _words.isEmpty)
              _VoiceWaveform(levels: _levels),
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
                    if (cancel) _levels.clear();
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

// Only retain a short envelope of the native recognizer's input, never audio.
class _SpeechLevels extends ValueNotifier<List<double>> {
  _SpeechLevels() : super(const []);
  Timer? _clock;
  double _peak = 0;

  void sample(double raw) {
    if (!raw.isFinite) return;
    // Apple reports dBFS; Android sends RecognitionListener RMS levels.
    final apple = defaultTargetPlatform == TargetPlatform.iOS ||
        defaultTargetPlatform == TargetPlatform.macOS;
    final strength = (apple ? (raw + 55) / 38 : raw / 10).clamp(0.0, 1.0);
    if (strength > _peak) _peak = strength;
    if (_clock != null || _peak < .04) return;
    _tick();
    _clock = Timer.periodic(const Duration(milliseconds: 80), (_) => _tick());
  }

  void _tick() {
    // Let the trail die down even if a recognizer stops sending silence.
    final next = [_peak, for (final old in value.take(12)) old * .82];
    _peak = 0;
    if (next.every((level) => level < .04)) {
      clear();
    } else {
      value = next;
    }
  }

  void clear() {
    _clock?.cancel();
    _clock = null;
    _peak = 0;
    value = const [];
  }
}

class _VoiceWaveform extends StatelessWidget {
  const _VoiceWaveform({required this.levels});
  final _SpeechLevels levels;

  @override
  Widget build(BuildContext context) {
    final color = Theme.of(context).colorScheme.primary;
    final reduced = MediaQuery.disableAnimationsOf(context);
    return RepaintBoundary(
      child: ExcludeSemantics(
        child: SizedBox(
          key: const ValueKey('voice-input-level'),
          height: 44,
          child: Center(
            child: FittedBox(
              fit: BoxFit.scaleDown,
              child: ValueListenableBuilder<List<double>>(
                valueListenable: levels,
                builder: (context, samples, _) => Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    for (var i = -12; i <= 12; i++)
                      _bar(color, samples, i.abs(), reduced),
                  ],
                ),
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _bar(Color color, List<double> samples, int offset, bool reduced) {
    final level = offset < samples.length ? samples[offset] : 0.0;
    // Interpolate the level so the bar retains rounded ends at every height.
    return TweenAnimationBuilder<double>(
      tween: Tween(end: level),
      duration: reduced ? Duration.zero : const Duration(milliseconds: 76),
      curve: Curves.easeOut,
      builder: (_, strength, __) => WaveFormBar(
        // The plugin scales inversely to magnitude. Map 0…1 to 4…32 dp.
        amplitude: Amplitude(current: -160 / (1 + 7 * strength), max: 0),
        maxHeight: 4,
        color:
            color.withValues(alpha: (.47 + .53 * strength) * (1 - offset / 18)),
      ),
    );
  }
}
