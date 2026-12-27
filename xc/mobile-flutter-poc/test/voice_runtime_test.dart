import 'dart:async';
import 'dart:convert';

import 'fixtures/speech_probe.dart';

import 'package:flutter/foundation.dart' show defaultTargetPlatform;
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:speech_to_text/speech_recognition_result.dart';
import 'package:speech_to_text/speech_to_text.dart';
import 'package:waveform_flutter/waveform_flutter.dart';
import 'package:xcagi_flutter_poc/src/data/mobile_repository.dart';
import 'package:xcagi_flutter_poc/src/features/call/voice_call_screen.dart';
import 'package:xcagi_flutter_poc/src/features/voice/voice_input_sheet.dart';
import 'package:xcagi_flutter_poc/src/models/conversation.dart';
import 'package:xcagi_flutter_poc/src/platform/speech_recognition_support.dart';
import 'package:xcagi_flutter_poc/src/theme/app_theme.dart';

const _conversation = ConversationItem(
  id: 'voice-test',
  type: ConversationType.pinnedAssistant,
  title: '小C',
  subtitle: '',
  timestampText: '',
);

class _CallRepository extends MobileRepository {
  final speech = SpeechProbe();
  @override
  SpeechOutput createSpeechOutput() => speech.output();

  final pending = Completer<String>();
  final requests = <String>[];
  @override
  Future<String> streamMessage({
    required ConversationItem conversation,
    required String body,
    int userId = 0,
    ({String mode, int generation, String base, String sessionId})? approval,
    String idempotencyKey = '',
    bool resumeOnly = false,
    List<ChatMessage> recentMessages = const [],
    bool cacheUserMessage = true,
    void Function(String)? onProgress,
    void Function(String)? onToken,
    void Function(RelayTaskProgress)? onStatus,
    bool Function()? isCancelled,
  }) {
    requests.add(body);
    return pending.future;
  }
}

class _VoiceChannels {
  static const speech = MethodChannel('plugin.csdcorp.com/speech_to_text');
  final messenger =
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
  final speechCalls = <String>[];
  String? failSpeechMethod;
  bool ready = true;
  final locales = <String>[];
  Future<void> words(String text, {bool partial = false}) => emit(
      'textRecognition',
      jsonEncode(SpeechRecognitionResult.init(
              [SpeechRecognitionWords(text, null, 1)],
              partial ? ResultType.partial : ResultType.finalResult)
          .toJson()));
  Completer<bool>? delayedInitialization;

  void install() {
    messenger.setMockMethodCallHandler(speech, (call) async {
      speechCalls.add(call.method);
      if (call.method == 'listen') {
        locales.add(call.arguments['localeId'] as String);
      }
      if (call.method == failSpeechMethod) throw MissingPluginException();
      if (call.method == 'initialize') {
        return delayedInitialization?.future ?? ready;
      }
      return call.method == 'listen' ? true : null;
    });
  }

  Future<void> emit(String method, Object value) async {
    await messenger.handlePlatformMessage(
      speech.name,
      const StandardMethodCodec().encodeMethodCall(MethodCall(method, value)),
      (_) {},
    );
  }

  void dispose() {
    messenger.setMockMethodCallHandler(speech, null);
  }
}

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();
  late _VoiceChannels channels;
  setUp(() {
    channels = _VoiceChannels()..install();
  });
  tearDown(() {
    channels.dispose();
  });

  Future<void> openCall(WidgetTester tester,
      [_CallRepository? supplied]) async {
    final repository = supplied ?? MobileRepository();
    addTearDown(repository.dispose);
    await tester.pumpWidget(MaterialApp(
      theme: AppTheme.light(),
      home: Scaffold(
        body: Builder(builder: (context) {
          return TextButton(
            onPressed: () => Navigator.of(context).push(MaterialPageRoute<void>(
              builder: (_) => VoiceCallScreen(
                conversation: _conversation,
                repository: repository,
                title: '小C',
                speech: SpeechToText.withMethodChannel(),
              ),
            )),
            child: const Text('文字聊天'),
          );
        }),
      ),
    ));
    await tester.tap(find.text('文字聊天'));
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 400));
  }

  Future<TestGesture> hold(WidgetTester tester, List<String> sent,
      [List<String>? drafts]) async {
    await tester.pumpWidget(MaterialApp(
        home: Scaffold(
            body: VoiceInputBar(
      onKeyboard: () {},
      onResult: sent.add,
      onDraft: drafts?.add,
      speech: SpeechToText.withMethodChannel(),
    ))));
    final finger =
        await tester.startGesture(tester.getCenter(find.text('按住说话')));
    await tester.pump(const Duration(milliseconds: 600));
    await tester.pump();
    return finger;
  }

  final meter = find.byKey(const ValueKey('voice-input-level'));
  final bars = find.descendant(of: meter, matching: find.byType(WaveFormBar));

  testWidgets('hold meter follows native levels, settles and clears on release',
      (tester) async {
    final sent = <String>[];
    final finger = await hold(tester, sent);
    final ios = defaultTargetPlatform == TargetPlatform.iOS;
    final button = find.text('松开发送 · 上滑取消');
    final position = tester.getCenter(button);
    expect(tester.getBottomLeft(meter).dy, lessThan(position.dy));
    double centerHeight() => tester.getSize(bars.at(12)).height;
    final silent = centerHeight();
    await channels.emit('notifyStatus', 'listening');
    await channels.emit('soundLevelChange', ios ? -65.0 : -2.0);
    await tester.pump();
    expect(centerHeight(), silent);
    await channels.emit('soundLevelChange', ios ? -37.0 : 4.0);
    await tester.pump();
    await tester.pump(const Duration(milliseconds: 76));
    final medium = centerHeight();
    expect(medium, greaterThan(silent));
    await channels.emit('soundLevelChange', ios ? -15.0 : 11.0);
    await tester.pump(const Duration(milliseconds: 4));
    await tester.pump(const Duration(milliseconds: 76));
    expect(centerHeight(), greaterThan(medium));
    expect(tester.getSize(bars.at(11)).height, greaterThan(silent));
    expect(tester.getCenter(button), position);
    await tester.pump(const Duration(seconds: 2));
    await tester.pumpAndSettle();
    expect(bars.evaluate().every((e) => e.size!.height == silent), isTrue);
    await channels.words('订单', partial: true);
    await tester.pump();
    expect(find.text('订单'), findsOneWidget);
    await finger.up();
    await tester.pump();
    expect(meter, findsNothing);
    await channels.emit('soundLevelChange', 8.0);
    await channels.words('订单');
    await tester.pumpAndSettle();
    expect(meter, findsNothing);
    expect(sent, ['订单']);
  },
      variant: const TargetPlatformVariant(
          {TargetPlatform.android, TargetPlatform.iOS}));

  testWidgets('dragging to cancel or leaving the app clears voice levels',
      (tester) async {
    final sent = <String>[];
    final finger = await hold(tester, sent);
    await channels.emit('notifyStatus', 'listening');
    await channels.emit('soundLevelChange', 9.0);
    await tester.pump();
    await finger.moveBy(const Offset(0, -90));
    await tester.pump();
    expect(meter, findsNothing);
    await finger.moveBy(const Offset(0, 90));
    await tester.pump();
    expect(tester.getSize(bars.at(12)).height, 4);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
    await tester.pump();
    expect(meter, findsNothing);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    await finger.up();
    await tester.pumpAndSettle();
    expect(sent, isEmpty);
  });

  testWidgets('partial transcription stays a draft without a native final',
      (tester) async {
    final sent = <String>[], drafts = <String>[];
    final finger = await hold(tester, sent, drafts);
    await channels.words('查看订单', partial: true);
    await tester.pump();
    expect(find.text('查看订单'), findsOneWidget);
    await finger.up();
    await tester.pump(const Duration(seconds: 5));
    await channels.words('迟到的结果');
    expect(drafts, ['查看订单']);
    expect(sent, isEmpty);
  });

  testWidgets('Android silence and done rearm once, mute cancels pending retry',
      (tester) async {
    await openCall(tester);
    Future<void> silence() async {
      await channels.emit('notifyError',
          jsonEncode({'errorMsg': 'error_speech_timeout', 'permanent': true}));
      await channels.emit('notifyStatus', 'doneNoResult');
    }

    await silence();
    await tester.pump(const Duration(seconds: 1));
    expect(channels.speechCalls.where((c) => c == 'listen'), hasLength(2));
    await silence();
    await tester.tap(find.byKey(const ValueKey('call_mute_button')));
    await tester.pump(const Duration(seconds: 2));
    expect(channels.speechCalls.where((c) => c == 'listen'), hasLength(2));
    await tester.tap(find.byKey(const ValueKey('call_hangup_button')));
    await tester.pumpAndSettle();
  });

  testWidgets('late final or reply cannot speak or send after mute',
      (tester) async {
    final repo = _CallRepository();
    await openCall(tester, repo);
    await channels.words('查询订单');
    await tester.pump();
    await tester.tap(find.text('静音'));
    await channels.words('不能执行');
    repo.pending.complete('迟到的回复');
    await tester.pump();
    expect(repo.requests, ['查询订单']);
    expect(repo.speech.played, isEmpty);
    expect(find.text('已静音'), findsOneWidget);
    await tester.tap(find.text('挂断'));
    await tester.pumpAndSettle();
  });

  test('stopping during synthesis cancels both prefetched clips without playback', () async {
    final requests = <String>[];
    final cancelled = <String>[];
    final ready = Completer<void>();
    final pending = Completer<Never>();
    final speech = SpeechOutput((text, cancel) {
      requests.add(text);
      cancel.then((_) => cancelled.add(text));
      if (requests.length == 2) ready.complete();
      return pending.future;
    }, play: (_, __) async => fail('cancelled speech must not play'));
    final read = speech.read('中文' * 100, () => true, Completer<void>().future);
    await ready.future;
    await speech.stop();
    await read;
    expect(requests.map((s) => s.length), [14, 64]);
    expect(cancelled, requests);
    pending.completeError(StateError('late synthesis failure'));
  });

  testWidgets('long Mandarin replies speak once per chunk and resume listening',
      (tester) async {
    final repo = _CallRepository();
    await openCall(tester, repo);
    await channels.words('介绍一下', partial: true);
    expect(repo.requests, isEmpty);
    await channels.words('介绍一下产品');
    await tester.pump();
    repo.pending.complete('**示例**。' * 105);
    await tester.pump();
    expect(channels.locales, ['zh_CN', 'zh_CN']);
    expect(repo.speech.played.length, greaterThan(1));
    expect(repo.speech.played.first.length, lessThanOrEqualTo(14));
    expect(repo.speech.played.every((part) => part.length <= 64), isTrue);
    expect(repo.speech.played.join().replaceAll(' ', ''), '示例' * 105);
    expect(channels.speechCalls.where((c) => c == 'listen'), hasLength(2));
    expect(repo.requests, ['介绍一下产品']);
    await tester.tap(find.text('挂断'));
    await tester.pumpAndSettle();
  });

  testWidgets('background stops playback and requires explicit unmute',
      (tester) async {
    final repo = _CallRepository();
    repo.speech.gate = Completer<void>();
    await openCall(tester, repo);
    await channels.words('朗读');
    repo.pending.complete('内容' * 180);
    await tester.pump();
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
    tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
    repo.speech.gate!.complete();
    expect(repo.speech.requested, hasLength(3));
    await tester.pump();
    expect(repo.speech.played, hasLength(1));
    expect(find.text('已静音'), findsOneWidget);
    expect(channels.speechCalls.where((c) => c == 'listen'), hasLength(1));
    await tester.tap(find.text('挂断'));
    await tester.pumpAndSettle();
  });

  testWidgets('100 voice turns submit only final words once and resume',
      (tester) async {
    final repo = _CallRepository()..pending.complete('收到');
    await openCall(tester, repo);
    for (var n = 1; n <= 100; n++) {
      await channels.words('测试', partial: true);
      await channels.words('测试第$n轮');
      await tester.pump();
      expect(repo.requests.last, '测试第$n轮');
      expect(repo.requests, hasLength(n));
      expect(repo.speech.played, hasLength(n));
      expect(channels.locales, hasLength(n + 1));
    }
    await tester.tap(find.text('挂断'));
    await tester.pumpAndSettle();
  });

  testWidgets('voice option starts a call on demand', (tester) async {
    var started = false;
    await tester.pumpWidget(
        MaterialApp(home: Scaffold(body: Builder(builder: (context) {
      return TextButton(
          onPressed: () =>
              showCallOptionsSheet(context, onVoice: () => started = true),
          child: const Text('通话'));
    }))));
    await tester.tap(find.text('通话'));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('call_option_voice')));
    expect(started, isTrue);
    expect(channels.speechCalls, isEmpty);
  });

  for (final failure in ['initialize', 'unavailable', 'listen']) {
    testWidgets('$failure ends the call with a usable exit', (tester) async {
      channels.failSpeechMethod = failure;
      channels.ready = failure != 'unavailable';
      await openCall(tester);
      expect(tester.takeException(), isNull);
      expect(find.text('正在接通…'), findsNothing);
      expect(find.text(speechRecognitionUnavailableMessage), findsOneWidget);
      await tester.tap(find.text('返回文字聊天'));
      await tester.pumpAndSettle();
      expect(find.byType(VoiceCallScreen), findsNothing);
      expect(find.text('文字聊天'), findsOneWidget);
      expect(tester.takeException(), isNull);
    });
  }

  testWidgets('native call uses the registered recognizer', (tester) async {
    await openCall(tester);
    expect(channels.speechCalls, containsAllInOrder(['initialize', 'listen']));
    expect(find.text('正在聆听…'), findsOneWidget);
    expect(find.text('返回文字聊天'), findsNothing);
    await tester.tap(find.byKey(const ValueKey('call_hangup_button')));
    await tester.pumpAndSettle();
    expect(find.byType(VoiceCallScreen), findsNothing);
    expect(tester.takeException(), isNull);
  });

  for (final mode in ['release', 'cancel', 'late', 'interrupt']) {
    testWidgets('hold to speak: $mode', (tester) async {
      final sent = <String>[];
      final finger = await hold(tester, sent);
      expect(find.text('松开发送 · 上滑取消'), findsOneWidget);
      final words = SpeechRecognitionResult.init(
        [const SpeechRecognitionWords('请查看今日订单', null, 1.0)],
        ResultType.finalResult,
      );
      Future<void> result() =>
          channels.emit('textRecognition', jsonEncode(words.toJson()));
      if (mode != 'late') await result();
      expect(sent, isEmpty);
      if (mode == 'cancel') {
        await finger.moveBy(const Offset(0, -90));
        await tester.pump();
        expect(find.text('松开取消'), findsOneWidget);
      }
      if (mode == 'interrupt') {
        await finger.cancel();
      } else {
        await finger.up();
      }
      await tester.pump();
      if (mode == 'late') await result();
      await tester.pumpAndSettle();
      expect(sent,
          mode == 'cancel' || mode == 'interrupt' ? isEmpty : ['请查看今日订单']);
      expect(find.text('按住说话'), findsOneWidget);
    });
  }

  testWidgets('recognition completing after hangup never starts listening',
      (tester) async {
    final initialized = channels.delayedInitialization = Completer<bool>();
    await openCall(tester);
    await tester.tap(find.byKey(const ValueKey('call_hangup_button')));
    await tester.pumpAndSettle();
    initialized.complete(true);
    await tester.pump();
    expect(channels.speechCalls, isNot(contains('listen')));
    expect(tester.takeException(), isNull);
  });

  testWidgets('permanent recognition errors stop instead of restarting forever',
      (tester) async {
    await openCall(tester);
    final listenCount = channels.speechCalls.where((c) => c == 'listen').length;
    await channels.emit('notifyError',
        jsonEncode({'errorMsg': 'error_permission', 'permanent': true}));
    await tester.pump();
    expect(find.text(speechRecognitionUnavailableMessage), findsOneWidget);
    expect(
        channels.speechCalls.where((c) => c == 'listen').length, listenCount);
    await tester.tap(find.text('返回文字聊天'));
    await tester.pumpAndSettle();
    expect(tester.takeException(), isNull);
  });
}
