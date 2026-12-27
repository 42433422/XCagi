import 'dart:async';
import 'dart:collection';
import 'dart:io';

import 'package:audioplayers/audioplayers.dart';
import 'package:flutter/material.dart' show StringCharacters;
import 'package:flutter/services.dart';
import 'package:path_provider/path_provider.dart';

import '../api/mobile_api.dart';

/// Keep the desktop online TTS contract in frontend/src/utils/tts.ts.
class SpeechOutput {
  SpeechOutput(this.fetch, {this.play = _playClip});
  final Future<SpeechClip> Function(String, Future<void>) fetch;
  final Future<void> Function(SpeechClip, Future<void>) play;

  Completer<void>? _cancel;
  Future<void> _closed = Future.value();

  Future<void> stop() {
    final cancel = _cancel;
    if (cancel != null && !cancel.isCompleted) cancel.complete();
    return _closed;
  }

  static Iterable<String> chunks(String text) sync* {
    final prose = text
        .replaceAll(RegExp(r'```[\s\S]*?```'), '代码请查看屏幕。')
        .replaceAllMapped(RegExp(r'!?\[([^\]]+)\]\([^)]+\)'), (m) => m[1]!)
        .replaceAll(RegExp(r'https?://[^\s，。；！？]+'), '')
        .replaceAll(RegExp(r'^\s{0,3}#{1,6}\s+', multiLine: true), '')
        .replaceAll('**', '')
        .replaceAll(RegExp(r'<[^>]*>|&nbsp;'), ' ')
        .replaceAll(
            RegExp(r'''[，。！？；：、"'（）【】《》「」『』·•○●※◆■□…—,.!:;?~\s-]+'''), ' ')
        .trim();
    var remaining = prose.characters;
    var size = 14;
    while (remaining.isNotEmpty) {
      final part = remaining.take(size).toString().trim();
      remaining = remaining.skip(size);
      if (part.isNotEmpty) yield part;
      size = 64;
    }
  }

  Future<void> read(
      String text, bool Function() playing, Future<void> interrupt,
      {void Function()? onStart}) async {
    await stop();
    if (!playing()) return;
    final cancel = _cancel = Completer<void>();
    final closed = Completer<void>();
    _closed = closed.future;
    void abort() {
      if (!cancel.isCompleted) cancel.complete();
    }

    interrupt.then((_) => abort());
    bool active() => !cancel.isCompleted && playing();
    final queue = Queue<Future<SpeechClip>>();
    final parts = chunks(text).iterator;
    void prefetch() {
      while (active() && queue.length < 2 && parts.moveNext()) {
        final pending = fetch(parts.current, cancel.future);
        pending
            .ignore(); // Observe errors in playback order, even if a later clip fails first.
        queue.add(pending);
      }
    }

    try {
      prefetch();
      while (active() && queue.isNotEmpty) {
        final clip = await Future.any<SpeechClip?>([
          queue.removeFirst(),
          cancel.future.then((_) => null),
        ]);
        if (!active() || clip == null) return;
        prefetch();
        onStart?.call();
        onStart = null;
        await play(clip, cancel.future);
      }
    } finally {
      abort();
      if (identical(_cancel, cancel)) _cancel = null;
      closed.complete();
    }
  }

  static Future<void> _playClip(SpeechClip clip, Future<void> cancel) async {
    const harmony = MethodChannel('xcagi/speech_audio');
    final ohos = Platform.operatingSystem == 'ohos';
    final player = ohos ? null : (AudioPlayer()..positionUpdater = null);
    Directory? temp;
    var stopped = false;
    cancel.then((_) => stopped = true);

    Future<void>? write;

    Future<void> start() async {
      if (Platform.isAndroid) {
        if (stopped) return;
        await player!.play(BytesSource(clip.bytes, mimeType: clip.mime));
      } else {
        // Own file lifetime on platforms that require file-backed media.
        late final File file;
        write = () async {
          temp = await (await getTemporaryDirectory()).createTemp('xc-speech-');
          final ext = clip.mime.contains('wav') ? 'wav' : 'mp3';
          file =
              await File('${temp!.path}/reply.$ext').writeAsBytes(clip.bytes);
        }();
        await write;
        if (stopped) return;
        if (ohos) {
          await harmony.invokeMethod<void>('play', {'path': file.path});
          return;
        }
        await player!.play(DeviceFileSource(file.path, mimeType: clip.mime));
      }
    }

    final finished = Completer<void>();
    final subscription = player?.onPlayerComplete.listen((_) {
      if (!finished.isCompleted) finished.complete();
    }, onError: (Object error) {
      if (!finished.isCompleted) finished.completeError(error);
    });
    try {
      final playback = Future.wait<void>([start(), if (!ohos) finished.future],
          eagerError: true);
      await Future.any<void>([playback, cancel])
          .timeout(const Duration(seconds: 90));
    } finally {
      stopped = true;
      await subscription?.cancel();
      try {
        if (ohos) {
          await harmony
              .invokeMethod<void>('stop')
              .timeout(const Duration(seconds: 2));
        } else {
          await player!.dispose().timeout(const Duration(seconds: 2));
        }
      } finally {
        try {
          await write;
        } finally {
          await temp?.delete(recursive: true);
        }
      }
    }
  }
}
