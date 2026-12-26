import 'package:speech_to_text/speech_to_text.dart';

const speechRecognitionUnavailableMessage = '语音识别暂时不可用，请检查麦克风和语音识别权限，或使用文字输入';

// Never turn a provisional transcription into an outgoing business command.
Future<bool> prepareSpeech(SpeechToText speech) => speech
    .initialize(finalTimeout: Duration.zero)
    .timeout(const Duration(seconds: 20));

SpeechListenOptions mandarinDictation() => SpeechListenOptions(
    localeId: 'zh_CN',
    listenMode: ListenMode.dictation,
    partialResults: true,
    autoPunctuation: true);

const speechSilence = {
  'error_no_match',
  'error_no_speech',
  'error_speech_timeout'
};
String speechFailure(String code) => switch (code) {
      'error_busy' || 'error_audio_error' => '麦克风被占用，请稍后再试',
      'error_network' ||
      'error_network_timeout' ||
      'error_server_disconnected' =>
        '语音服务连接中断，请检查网络',
      'error_language_not_supported' ||
      'error_language_unavailable' =>
        '请在系统语音设置中安装普通话识别服务',
      _ => speechSilence.contains(code)
          ? '没听清，请再试一次'
          : speechRecognitionUnavailableMessage,
    };
