import 'dart:async';
import 'dart:convert';

import 'package:xcagi_flutter_poc/src/platform/speech_output.dart';

export 'package:xcagi_flutter_poc/src/platform/speech_output.dart';

class SpeechProbe {
  final requested = <String>[];
  final played = <String>[];
  Completer<void>? gate;
  int ended = 0;

  SpeechOutput output() => SpeechOutput((text, cancel) async {
    requested.add(text);
    return (bytes: utf8.encode(text), mime: 'audio/wav');
  }, play: (clip, cancel) async {
    played.add(utf8.decode(clip.bytes));
    try {
      if (gate != null) await Future.any<void>([cancel, gate!.future]);
    } finally {
      ended++;
    }
  });
}
