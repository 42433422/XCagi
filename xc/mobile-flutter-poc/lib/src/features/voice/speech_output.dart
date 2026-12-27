import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart' show StringCharacters;
import 'package:flutter_tts/flutter_tts.dart';

/// The native plugin uses a single platform channel for chat and calls.
class SpeechOutput {
  // Android emits speak.onError without completing awaitSpeakCompletion.
  static Completer<int>? _failure;
  static final engine = FlutterTts()
    ..setErrorHandler((_) {
      final failure = _failure;
      if (failure != null && !failure.isCompleted) failure.complete(0);
    });
  bool _ready = false;

  Future<void> stop() async {
    _ready = false;
    await engine.stop().timeout(const Duration(seconds: 2));
  }

  Future<void> read(
      String text, bool Function() playing, Future<void> interrupt,
      {void Function()? onStart}) async {
    if (!playing()) return;
    if (!_ready) {
      final language =
          await engine.setLanguage('zh-CN').timeout(const Duration(seconds: 4));
      if (language == 0 || language == false) {
        throw StateError('zh-CN unavailable');
      }
      if (!playing()) return;
      if (!kIsWeb && defaultTargetPlatform == TargetPlatform.android) {
        final voices =
            await engine.getVoices.timeout(const Duration(seconds: 3));
        if (!playing()) return;
        if (voices is List) {
          for (final voice in voices.whereType<Map>()) {
            final name = voice['name'];
            final locale = voice['locale'];
            if (name is String &&
                (locale == 'zh-CN' || locale == 'cmn-CN') &&
                voice['network_required'] == '0' &&
                !voice['features'].toString().contains('notInstalled')) {
              await engine
                  .setVoice({'name': name, 'locale': locale as String}).timeout(
                      const Duration(seconds: 3));
              break;
            }
          }
        }
      }
      if (!playing()) return;
      await engine.setSpeechRate(0.5).timeout(const Duration(seconds: 3));
      await engine
          .awaitSpeakCompletion(true)
          .timeout(const Duration(seconds: 3));
      _ready = true;
    }
    if (!playing()) return;
    onStart?.call();
    // Keep each native utterance bounded and leave full Markdown in the captions.
    final prose = text
        .replaceAll(RegExp(r'```[\s\S]*?```'), '代码请查看屏幕。')
        .replaceAllMapped(RegExp(r'!?\[([^\]]+)\]\([^)]+\)'), (m) => m[1]!)
        .replaceAll(RegExp(r'https?://[^\s，。；！？]+'), '')
        .replaceAll(RegExp(r'^\s{0,3}#{1,6}\s+', multiLine: true), '')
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
      final failure = _failure = Completer<int>();
      try {
        final result = await Future.any<dynamic>(
                [engine.speak(chunk, focus: true), interrupt, failure.future])
            .timeout(const Duration(seconds: 90));
        if (result == 0 || result == false) throw StateError('speech failed');
      } finally {
        if (identical(_failure, failure)) _failure = null;
      }
    }
  }
}
