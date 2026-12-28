import 'dart:async';

import 'package:flutter/material.dart';
import 'package:shared_preferences/shared_preferences.dart';

import '../../data/mobile_repository.dart';
import '../../platform/speech_output.dart';

typedef SpokenReply = ({String id, String text});

/// Only the foreground page that submitted a turn may automatically read it.
mixin ReplyReadout<T extends StatefulWidget> on State<T> {
  static const _key = 'chat.auto_read_replies';
  static final _enabled = ValueNotifier(true);
  final _speaking = ValueNotifier<String?>(null);
  SpeechOutput? _voice;
  late final _settings = _restore();
  late final AppLifecycleListener _lifecycle;
  StreamSubscription<Object?>? _account;
  Completer<void>? _interrupt;
  Future<void> _silence = Future.value();
  String? _turn;
  bool _visible = false, _foreground = true, _authorized = true;
  bool get _available => mounted && _visible && _foreground && _authorized;

  void bindReadout(MobileRepository? repo) {
    _voice = repo?.createSpeechOutput();
    final generation = repo?.client.authGeneration;
    _account = repo?.client.sessionChanges.listen((_) {
      if (generation != repo.client.authGeneration) {
        _authorized = false;
        stopReading();
      }
    });
    final state = WidgetsBinding.instance.lifecycleState;
    _foreground = state == null || state == AppLifecycleState.resumed;
    _lifecycle = AppLifecycleListener(onStateChange: (state) {
      _foreground = state == AppLifecycleState.resumed;
      if (!_foreground) stopReading();
    });
    unawaited(_settings);
  }

  static Future<void> _restore() async {
    try {
      final prefs = await SharedPreferences.getInstance();
      _enabled.value = prefs.getBool(_key) ?? true;
    } catch (_) {
      // A shell without preference storage still has an in-memory switch.
    }
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    _visible = ModalRoute.isCurrentOf(context) != false &&
        TickerMode.valuesOf(context).enabled;
    if (!_visible) stopReading();
  }

  @override
  void dispose() {
    _authorized = false;
    _account?.cancel();
    _lifecycle.dispose();
    stopReading();
    _speaking.dispose();
    super.dispose();
  }

  Future<void> stopReading() {
    _turn = null;
    return _stopAudio();
  }

  Future<void> _stopAudio() {
    final interrupt = _interrupt;
    if (interrupt == null) return _silence;
    _interrupt = null;
    interrupt.complete();
    _speaking.value = null;
    return _silence =
        (_voice?.stop() ?? Future<void>.value()).catchError((Object _) {
      if (_available) _notice('未能停止播放，请重试');
    });
  }

  void beginReadout(String turn) {
    stopReading();
    if (_available) _turn = turn;
  }

  Future<void> readNew(String turn, Iterable<SpokenReply> replies) async {
    if (turn != _turn || !_available) return;
    final batch = replies.where((r) => r.text.trim().isNotEmpty).toList();
    await _settings;
    if (!_available || turn != _turn) return;
    _turn = null;
    if (_enabled.value && batch.isNotEmpty) await _play(batch);
  }

  Future<void> _play(List<SpokenReply> replies) async {
    if (!_available) return;
    final stopped = _stopAudio();
    final interrupt = _interrupt = Completer<void>();
    bool current() => _available && identical(_interrupt, interrupt);
    try {
      await stopped;
      for (final reply in replies) {
        if (!current()) return;
        _speaking.value = reply.id;
        final voice = _voice;
        if (voice == null) throw StateError('登录后才能朗读');
        await voice.read(reply.text, current, interrupt.future);
      }
    } catch (_) {
      if (current()) {
        _stopAudio();
        _notice('平台语音暂不可用，请稍后重试');
      }
    } finally {
      if (current()) {
        _interrupt = null;
        _speaking.value = null;
      }
    }
  }

  void _notice(String text) {
    ScaffoldMessenger.maybeOf(context)?.showSnackBar(
        SnackBar(content: Text(text), duration: const Duration(seconds: 2)));
  }

  Future<void> _toggle() async {
    await _settings;
    if (!_available) return;
    final enabled = _enabled.value = !_enabled.value;
    if (!enabled) stopReading();
    try {
      final prefs = await SharedPreferences.getInstance();
      if (!await prefs.setBool(_key, enabled)) throw StateError('save failed');
    } catch (_) {
      if (_available) _notice('朗读设置仅在本次使用时生效');
    }
  }

  Widget get readoutSwitch => ValueListenableBuilder<bool>(
      valueListenable: _enabled,
      builder: (context, enabled, _) => IconButton(
            tooltip: enabled ? '关闭自动朗读' : '开启自动朗读',
            onPressed: _toggle,
            icon: Icon(
                enabled ? Icons.volume_up_outlined : Icons.volume_off_outlined,
                size: 21,
                color: Theme.of(context).colorScheme.onSurface),
          ));

  Widget readoutButton(String id, String text) =>
      ValueListenableBuilder<String?>(
          valueListenable: _speaking,
          builder: (context, active, _) => IconButton(
                tooltip: active == id ? '停止朗读' : '朗读回复',
                onPressed: () =>
                    active == id ? _stopAudio() : _play([(id: id, text: text)]),
                icon: Icon(
                    active == id
                        ? Icons.stop_circle_outlined
                        : Icons.volume_up_outlined,
                    size: 20,
                    color: active == id
                        ? Theme.of(context).colorScheme.primary
                        : Theme.of(context).colorScheme.onSurfaceVariant),
              ));
}
