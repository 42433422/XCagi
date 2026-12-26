import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter_tts/flutter_tts.dart';
import 'package:speech_to_text/speech_recognition_error.dart';
import 'package:speech_to_text/speech_to_text.dart';

import '../../data/mobile_repository.dart';
import '../../models/conversation.dart';
import '../../platform/speech_recognition_support.dart';
import '../../policy/avatar_policy.dart';
import '../../policy/mobile_error_policy.dart';
import '../../theme/app_theme.dart';
import '../../widgets/app_avatar.dart';

/// 通话方式选择。
Future<void> showCallOptionsSheet(
  BuildContext context, {
  required VoidCallback onVoice,
}) {
  final colors = AppTheme.colors(context);
  final textTheme = Theme.of(context).textTheme;
  return showModalBottomSheet<void>(
    context: context,
    backgroundColor: colors.surface,
    shape: const RoundedRectangleBorder(
      borderRadius: BorderRadius.vertical(top: Radius.circular(20)),
    ),
    builder: (sheetContext) => SafeArea(
      top: false,
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          ListTile(
            key: const ValueKey('call_option_voice'),
            leading: Icon(
              Icons.call,
              color: colors.brand,
            ),
            title: Text(
              '语音通话',
              style: textTheme.bodyLarge?.copyWith(color: colors.textPrimary),
            ),
            onTap: () {
              Navigator.of(sheetContext).pop();
              onVoice();
            },
          ),
          ListTile(
            key: const ValueKey('call_option_video'),
            enabled: false,
            leading: Icon(
              Icons.videocam_off_outlined,
              color: colors.textTertiary.withValues(alpha: 0.6),
            ),
            title: Text('视频通话',
                style:
                    textTheme.bodyLarge?.copyWith(color: colors.textTertiary)),
            trailing: Text('暂未接入',
                style:
                    textTheme.labelSmall?.copyWith(color: colors.textTertiary)),
            onTap: null,
          ),
          const SizedBox(height: 8),
        ],
      ),
    ),
  );
}

enum _CallStage { connecting, listening, thinking, speaking, muted, ended }

/// AI 语音通话：说话 → 识别 → 对话回复 → 朗读，循环往复。
///
/// 交互取自成熟语音代理的「半双工轮次」做法（Pipecat 的
/// transport → VAD → STT → LLM → TTS 管线），在本机简化实现：
/// 系统语音识别出完整一句话后提交现有对话接口，再把回复交给系统 TTS 朗读。
class VoiceCallScreen extends StatefulWidget {
  const VoiceCallScreen({
    super.key,
    required this.conversation,
    required this.repository,
    required this.title,
    this.avatarUrl,
    this.speech,
  });

  final ConversationItem conversation;
  final MobileRepository repository;
  final String title;
  final String? avatarUrl;
  @visibleForTesting
  final SpeechToText? speech;

  @override
  State<VoiceCallScreen> createState() => _VoiceCallScreenState();
}

class _VoiceCallScreenState extends State<VoiceCallScreen>
    with WidgetsBindingObserver {
  late final _speech = widget.speech ?? SpeechToText();
  final _tts = FlutterTts();
  late final _generation = widget.repository.client.authGeneration;
  late final StreamSubscription<Object?> _account;
  Timer? _ticker, _restart, _watchdog;
  int _seconds = 0, _round = 0, _errors = 0;
  bool _muted = false,
      _speakerOn = true,
      _ready = false,
      _speakingReady = false;
  _CallStage _stage = _CallStage.connecting;
  String _heardText = '', _replyText = '', _errorText = '', _progress = '';
  Completer<void>? _interrupt;
  Future<void> _stopping = Future.value();

  bool get _active =>
      mounted &&
      _stage != _CallStage.ended &&
      widget.repository.client.authGeneration == _generation;
  bool _current(int round) => _active && !_muted && _round == round;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    final generation = _generation;
    _account = widget.repository.client.sessionChanges.listen((_) {
      if (generation != widget.repository.client.authGeneration) {
        _endWithError('账号已切换，通话已结束');
      }
    });
    _ticker = Timer.periodic(const Duration(seconds: 1), (_) {
      if (_active) setState(() => _seconds++);
    });
    unawaited(_prepare());
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (!_active || _muted || state == AppLifecycleState.resumed) return;
    // A system permission dialog may temporarily take focus before initialization.
    if (_ready || state != AppLifecycleState.inactive) _toggleMute();
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _account.cancel();
    _ticker?.cancel();
    if (_stage != _CallStage.ended) _stopAudio();
    super.dispose();
  }

  Future<void> _prepare() async {
    try {
      if (!await prepareSpeech(_speech)) {
        return _endWithError(speechRecognitionUnavailableMessage);
      }
      if (!_active) return;
      _ready = true;
      await _startListening();
    } catch (_) {
      _endWithError(speechRecognitionUnavailableMessage);
    }
  }

  void _endWithError(String message) {
    if (!mounted || _stage == _CallStage.ended) return;
    _ticker?.cancel();
    setState(() {
      _errorText = message;
      _heardText = _replyText = '';
      _stage = _CallStage.ended;
    });
    _stopAudio();
  }

  Future<void> _quiet(Future<dynamic> Function() stop) async {
    try {
      await stop().timeout(const Duration(seconds: 2));
    } catch (_) {
      // Missing system services must not trap the user on the call screen.
    }
  }

  void _stopAudio() {
    _round++;
    _watchdog?.cancel();
    _restart?.cancel();
    _interrupt?.complete();
    _interrupt = null;
    if (!_ready) return;
    _speech.statusListener = null;
    _speech.errorListener = null;
    _stopping =
        Future.wait([_quiet(_speech.cancel), _quiet(_tts.stop)]).then((_) {});
  }

  Future<void> _startListening() async {
    if (!_active || _muted || !_ready) return;
    final round = ++_round;
    await _stopping;
    if (!_current(round)) return;
    _restart?.cancel();
    _watchdog?.cancel();
    setState(() => _stage = _CallStage.listening);
    bool listening() => _current(round) && _stage == _CallStage.listening;
    void retry([SpeechRecognitionError? error]) {
      if (!listening()) return;
      final code = error?.errorMsg ?? 'error_no_speech';
      final silence = speechSilence.contains(code);
      if (!silence) {
        const transient = {
          'error_busy',
          'error_network',
          'error_network_timeout',
          'error_server_disconnected'
        };
        if ((!transient.contains(code) && error!.permanent) || ++_errors > 3) {
          return _endWithError(speechFailure(code));
        }
        setState(() => _errorText = speechFailure(code));
      }
      _watchdog?.cancel();
      _restart?.cancel();
      _restart = Timer(Duration(milliseconds: silence ? 450 : 500 * _errors),
          () async {
        if (!listening()) return;
        ++_round;
        await _quiet(_speech.cancel);
        if (_current(round + 1)) await _startListening();
      });
    }

    _speech.errorListener = retry;
    _speech.statusListener = (status) {
      if (status == SpeechToText.doneStatus && _restart?.isActive != true) {
        retry();
      }
    };
    try {
      await _speech
          .listen(
            listenOptions: mandarinDictation(),
            onResult: (result) {
              if (!listening()) return;
              final text = result.recognizedWords.trim();
              if (text.isEmpty) return;
              _errors = 0;
              _restart?.cancel();
              setState(() {
                _heardText = text;
                _replyText = _errorText = '';
              });
              if (result.finalResult) unawaited(_handleUtterance(text, round));
            },
          )
          .timeout(const Duration(seconds: 5));
      if (listening()) _watchdog = Timer(const Duration(seconds: 60), retry);
    } catch (_) {
      if (listening()) _endWithError(speechRecognitionUnavailableMessage);
    }
  }

  Future<void> _handleUtterance(String text, int round) async {
    _watchdog?.cancel();
    setState(() {
      _stage = _CallStage.thinking;
      _progress = '正在思考…';
    });
    try {
      await _speech.stop().timeout(const Duration(seconds: 3));
      if (!_current(round)) return;
      final reply = await widget.repository.streamMessage(
        conversation: widget.conversation,
        body: text,
        isCancelled: () => !_current(round),
        onProgress: (label) {
          if (_current(round)) setState(() => _progress = label);
        },
        onToken: (token) {
          if (_current(round)) setState(() => _replyText += token);
        },
      );
      if (!_current(round)) return;
      setState(() => _replyText = reply.trim());
      if (_replyText.isNotEmpty && _speakerOn) await _speak(_replyText, round);
    } catch (error) {
      if (_current(round)) {
        setState(
            () => _errorText = mobileErrorText(error, fallback: '通话暂时不可用'));
      }
    } finally {
      if (_current(round)) await _startListening();
    }
  }

  Future<void> _speak(String text, int round) async {
    final interrupt = _interrupt = Completer<void>();
    bool playing() => _current(round) && _speakerOn && !interrupt.isCompleted;
    try {
      if (!_speakingReady) {
        final language =
            await _tts.setLanguage('zh-CN').timeout(const Duration(seconds: 4));
        if (language == 0 || language == false) {
          throw StateError('zh-CN unavailable');
        }
        if (!playing()) return;
        await _tts.setSpeechRate(0.5).timeout(const Duration(seconds: 3));
        await _tts
            .awaitSpeakCompletion(true)
            .timeout(const Duration(seconds: 3));
        _speakingReady = true;
      }
      if (!playing()) return;
      setState(() => _stage = _CallStage.speaking);
      // Keep each native utterance bounded and leave full Markdown in the captions.
      final prose = text
          .replaceAll(RegExp(r'```[\s\S]*?```'), '代码请查看字幕。')
          .replaceAllMapped(RegExp(r'!?\[([^\]]+)\]\([^)]+\)'), (m) => m[1]!)
          .replaceAll('**', '')
          .trim();
      var remaining = prose.characters;
      while (playing() && remaining.isNotEmpty) {
        var chunk = remaining.take(200).toString();
        if (chunk.length < remaining.string.length) {
          final end = chunk.lastIndexOf(RegExp(r'[。！？；\n]'));
          if (end > 0) chunk = chunk.substring(0, end + 1);
        }
        remaining = remaining.skip(chunk.characters.length);
        final result = await Future.any<dynamic>(
                [_tts.speak(chunk, focus: true), interrupt.future])
            .timeout(const Duration(seconds: 90));
        if (result == 0 || result == false) throw StateError('speech failed');
      }
    } catch (_) {
      if (playing()) {
        _speakingReady = false;
        setState(() => _errorText = '系统朗读不可用，请查看字幕并检查中文语音设置');
        await _quiet(_tts.stop);
      }
    } finally {
      if (identical(_interrupt, interrupt)) _interrupt = null;
    }
  }

  void _toggleMute() {
    if (!_active) return;
    setState(() {
      _muted = !_muted;
      _stage = _muted ? _CallStage.muted : _CallStage.connecting;
    });
    if (_muted) {
      _stopAudio();
    } else {
      unawaited(_startListening());
    }
  }

  void _toggleSpeaker() {
    setState(() => _speakerOn = !_speakerOn);
    if (!_speakerOn && _interrupt != null) {
      _stopping = _quiet(_tts.stop);
      _interrupt!.complete();
      _interrupt = null;
    }
  }

  void _hangUp() {
    _endWithError('');
    Navigator.of(context).maybePop();
  }

  String get _statusText {
    switch (_stage) {
      case _CallStage.connecting:
        return '正在接通…';
      case _CallStage.listening:
        return '正在聆听…';
      case _CallStage.thinking:
        return _progress;
      case _CallStage.speaking:
        return '正在说话…';
      case _CallStage.muted:
        return '已静音';
      case _CallStage.ended:
        return _errorText.isEmpty ? '通话已结束' : _errorText;
    }
  }

  String get _durationText {
    final minutes = (_seconds ~/ 60).toString().padLeft(2, '0');
    final seconds = (_seconds % 60).toString().padLeft(2, '0');
    return '$minutes:$seconds';
  }

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final textTheme = Theme.of(context).textTheme;
    return Scaffold(
      backgroundColor: const Color(0xFF121317),
      body: SafeArea(
        child: Column(
          children: [
            Padding(
              padding: const EdgeInsets.fromLTRB(20, 16, 20, 0),
              child: Row(
                children: [
                  IconButton(
                    onPressed: _hangUp,
                    icon: const Icon(Icons.keyboard_arrow_down, size: 28),
                    color: Colors.white70,
                    tooltip: '结束通话',
                  ),
                  const Spacer(),
                  Text(
                    '语音通话',
                    style:
                        textTheme.titleSmall?.copyWith(color: Colors.white70),
                  ),
                  const Spacer(),
                  const SizedBox(width: 48),
                ],
              ),
            ),
            const Spacer(),
            Semantics(
              label: '${widget.title} 头像',
              child: AppAvatar(
                imageSource: widget.avatarUrl,
                fallback: AppAvatarFallback.aiEmployee,
                size: 108,
                borderRadius: BorderRadius.circular(54),
                contentDescription: widget.title,
              ),
            ),
            const SizedBox(height: 18),
            Text(
              widget.title,
              style: textTheme.headlineSmall?.copyWith(
                color: Colors.white,
                fontWeight: FontWeight.w600,
              ),
            ),
            const SizedBox(height: 6),
            Text(
              _durationText,
              style: textTheme.bodySmall?.copyWith(color: Colors.white54),
            ),
            const SizedBox(height: 14),
            Row(
              mainAxisAlignment: MainAxisAlignment.center,
              children: [
                if (_stage == _CallStage.thinking ||
                    _stage == _CallStage.speaking ||
                    _stage == _CallStage.listening)
                  SizedBox.square(
                    dimension: 14,
                    child: CircularProgressIndicator(
                      strokeWidth: 2,
                      color: colors.brand,
                    ),
                  ),
                if (_stage == _CallStage.thinking ||
                    _stage == _CallStage.speaking ||
                    _stage == _CallStage.listening)
                  const SizedBox(width: 8),
                Flexible(
                  child: Text(
                    _statusText,
                    textAlign: TextAlign.center,
                    style:
                        textTheme.bodyMedium?.copyWith(color: Colors.white70),
                  ),
                ),
              ],
            ),
            const SizedBox(height: 22),
            Expanded(
              flex: 2,
              child: SingleChildScrollView(
                padding: const EdgeInsets.symmetric(horizontal: 28),
                child: Column(
                  children: [
                    if (_heardText.isNotEmpty)
                      _CaptionRow(
                        label: '你',
                        text: _heardText,
                        color: Colors.white60,
                      ),
                    if (_replyText.isNotEmpty) ...[
                      const SizedBox(height: 12),
                      _CaptionRow(
                        label: widget.title,
                        text: _replyText,
                        color: Colors.white,
                      ),
                    ],
                    if (_errorText.isNotEmpty && _stage != _CallStage.ended)
                      Padding(
                        padding: const EdgeInsets.only(top: 12),
                        child: Text(
                          _errorText,
                          textAlign: TextAlign.center,
                          style: textTheme.bodySmall?.copyWith(
                            color: colors.warning,
                          ),
                        ),
                      ),
                  ],
                ),
              ),
            ),
            Padding(
              padding: const EdgeInsets.fromLTRB(32, 8, 32, 28),
              child: _stage == _CallStage.ended
                  ? FilledButton.icon(
                      onPressed: _hangUp,
                      icon: const Icon(Icons.keyboard),
                      label: const Text('返回文字聊天'),
                    )
                  : Row(
                      mainAxisAlignment: MainAxisAlignment.spaceBetween,
                      children: [
                        _CallControl(
                          key: const ValueKey('call_mute_button'),
                          icon: _muted ? Icons.mic_off : Icons.mic,
                          label: _muted ? '取消静音' : '静音',
                          active: _muted,
                          onTap: _toggleMute,
                        ),
                        _CallControl(
                          key: const ValueKey('call_hangup_button'),
                          icon: Icons.call_end,
                          label: '挂断',
                          danger: true,
                          onTap: _hangUp,
                        ),
                        _CallControl(
                          key: const ValueKey('call_speaker_button'),
                          icon:
                              _speakerOn ? Icons.volume_up : Icons.volume_down,
                          label: _speakerOn ? '关闭朗读' : '开启朗读',
                          active: _speakerOn,
                          onTap: _toggleSpeaker,
                        ),
                      ],
                    ),
            ),
          ],
        ),
      ),
    );
  }
}

class _CaptionRow extends StatelessWidget {
  const _CaptionRow({
    required this.label,
    required this.text,
    required this.color,
  });

  final String label;
  final String text;
  final Color color;

  @override
  Widget build(BuildContext context) {
    final textTheme = Theme.of(context).textTheme;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          label,
          style: textTheme.labelSmall?.copyWith(color: Colors.white38),
        ),
        const SizedBox(height: 4),
        Text(
          text,
          style: textTheme.bodyMedium?.copyWith(
            color: color,
            height: 1.45,
          ),
        ),
      ],
    );
  }
}

class _CallControl extends StatelessWidget {
  const _CallControl({
    super.key,
    required this.icon,
    required this.label,
    required this.onTap,
    this.active = false,
    this.danger = false,
  });

  final IconData icon;
  final String label;
  final VoidCallback onTap;
  final bool active;
  final bool danger;

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final background = danger
        ? colors.danger
        : active
            ? Colors.white.withValues(alpha: 0.22)
            : Colors.white.withValues(alpha: 0.10);
    return InkWell(
      borderRadius: BorderRadius.circular(24),
      onTap: onTap,
      child: Column(mainAxisSize: MainAxisSize.min, children: [
        CircleAvatar(
            backgroundColor: background,
            radius: 31,
            child: Icon(icon, color: Colors.white, size: 26)),
        const SizedBox(height: XcagiSpacing.sm),
        Text(label,
            style: Theme.of(context)
                .textTheme
                .labelSmall
                ?.copyWith(color: Colors.white70)),
      ]),
    );
  }
}
