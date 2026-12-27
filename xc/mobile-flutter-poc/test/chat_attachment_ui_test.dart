import 'dart:async';
import 'dart:typed_data';
import 'package:file_selector/file_selector.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart' show MethodCall, MethodChannel, StandardMethodCodec;
import 'package:shared_preferences/shared_preferences.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_api.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_models.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_session_store.dart';
import 'package:xcagi_flutter_poc/src/data/ai_employee_profile.dart';
import 'package:xcagi_flutter_poc/src/data/mobile_repository.dart';
import 'package:xcagi_flutter_poc/src/data/offline/mobile_offline_store.dart';
import 'package:xcagi_flutter_poc/src/features/chat/chat_screen.dart';
import 'package:xcagi_flutter_poc/src/models/conversation.dart';
import 'package:xcagi_flutter_poc/src/theme/app_theme.dart';

class _Api extends MobileApiClient {
  _Api()
      : super(
            sessionStore: MemoryMobileSessionStore(
                const MobileSessionData(accessToken: 'user')));
  final updates = StreamController<String>();
  @override
  Stream<String> assistantProgress(String room, String turn, int generation) => updates.stream;
  int attempts = 0;
  bool failResolve = false;
  @override
  Future<String> resolveSessionBaseUrl() {
    if (failResolve) {
      throw const MobileApiException(
          statusCode: 503, message: '连接暂时不可用', body: {});
    }
    return super.resolveSessionBaseUrl();
  }

  @override
  Future<MobileChatAttachment> uploadChatAttachment(
      {required String name,
      required List<int> bytes,
      required String conversationId,
      int? expectedAuthGeneration,
      String? expectedBaseUrl}) async {
    if (++attempts == 1) {
      throw const MobileApiException(
          statusCode: 503, message: '上传失败', body: {});
    }
    return MobileChatAttachment(
        uploadId: 'owned',
        name: name,
        baseUrl: 'https://example.test/',
        authGeneration: 0,
        conversationId: conversationId);
  }
}

class _Repository extends MobileRepository {
  _Repository(_Api api) : super(client: api);

  // These widget tests exercise tool admission, not the native SQLite
  // executor. Avoid opening a platform isolate in the fake-async zone.
  // Persistent draft and account/backend namespaces have their own tests.
  @override
  Future<MobileOfflineStore?> openOfflineStore({String? expectedScope}) async =>
      null;

  @override
  Future<MobileMeData> loadMe() async => MobileMeData.adminFallback();

  final turnKeys = <String>[];
  final sentBodies = <String>[];
  final plainBodies = <String>[];
  Completer<String>? streamed;
  bool watchRun = false;
  int? initialReadStatus;
  @override
  Future<String> streamMessage({
    ({String mode, int generation, String base, String sessionId})? approval,
    String idempotencyKey = '',
    bool resumeOnly = false,
    required ConversationItem conversation,
    required String body,
    int userId = 0,
    List<ChatMessage> recentMessages = const [],
    bool cacheUserMessage = true,
    void Function(String)? onProgress, void Function(String)? onToken,
    void Function(RelayTaskProgress)? onStatus,
    bool Function()? isCancelled,
  }) async {
    plainBodies.add(body);
    if (resumeOnly) {
      turnKeys.add(idempotencyKey);
      expect(body, isEmpty);
      if (turnKeys.length == 2) {
        throw const MobileApiException(statusCode: 409, errorCode: 'CHAT_RECEIPT_PENDING',
            message: '读取中', body: {'execution_state': 'unknown'});
      }
      return '原附件处理完成';
    }
    if (streamed != null) {
      onProgress?.call('正在执行');
      onToken?.call('片段');
      return streamed!.future;
    }
    return '已收到';
  }

  @override
  Future<String> streamAttachedMessage({
    ({String mode, int generation, String base, String sessionId})? approval,
    bool resumeOnly = false,
    required ConversationItem conversation,
    required String body,
    required List<MobileChatAttachment> attachments,
    required String idempotencyKey,
    List<ChatMessage> recentMessages = const [],
    void Function(String)? onProgress, void Function(String)? onToken,
  }) async {
    turnKeys.add(idempotencyKey);
    sentBodies.add(body);
    if (watchRun && turnKeys.length == 1) {
      onToken?.call('已读取图片');
      throw const MobileApiException(statusCode: 409, errorCode: 'CHAT_RECEIPT_PENDING',
          message: '任务已受理，正在等待后台执行。', body: {'agent_run_id': 'run', 'execution_state': 'queued'});
    }
    if (turnKeys.length == 1) {
      throw const MobileApiException(
          statusCode: 409, errorCode: 'CHAT_RECEIPT_PENDING', message: '结果待核对', body: {});
    }
    return '已处理附件';
  }

  @override
  Future<void> removeQueuedMessage(String conversationId, String body, {String idempotencyKey = ''}) async {}
  @override
  Future<List<ChatMessage>> loadInitialMessages(
      ConversationItem conversation) async {
    final status = initialReadStatus;
    if (status != null) {
      throw MobileApiException(statusCode: status, message: 'test denial', body: {});
    }
    return [];
  }
  @override
  Future<List<AiEmployeeProfile>> loadAiEmployees() async => [];
}

void main() {
  for (final muted in [false, true]) {
    testWidgets('reply readout on a narrow phone, muted=$muted', (tester) async {
      await tester.binding.setSurfaceSize(const Size(320, 740));
      addTearDown(() => tester.binding.setSurfaceSize(null));
      const key = 'chat.auto_read_replies';
      SharedPreferences.setMockInitialValues({if (muted) key: false});
      final spoken = <String>[];
      var stops = 0;
      String? voice;
      final playing = Completer<int>();
      const channel = MethodChannel('flutter_tts');
      final messenger = tester.binding.defaultBinaryMessenger;
      messenger.setMockMethodCallHandler(channel, (call) async {
        if (call.method == 'getVoices') {
          return [
            {'locale': 'zh-CN', 'name': 'online', 'network_required': '1'},
            {'locale': 'zh-CN', 'name': 'local', 'network_required': '0'},
          ];
        }
        if (call.method == 'setVoice') voice = call.arguments['name'];
        if (call.method == 'stop') stops++;
        if (call.method == 'speak') {
          spoken.add(call.arguments as String);
          return playing.future;
        }
        return 1;
      });
      addTearDown(() => messenger.setMockMethodCallHandler(channel, null));

      final repo = _Repository(_Api())..streamed = Completer<String>();
      await tester.pumpWidget(MaterialApp(
        theme: AppTheme.light(),
        home: ChatScreen(
          conversation: const ConversationItem(
              id: 'pinned:assistant', type: ConversationType.pinnedAssistant,
              title: '小X', subtitle: '', timestampText: ''),
          initialMessages: const [],
          repository: repo,
        ),
      ));
      await tester.pumpAndSettle();
      expect(find.byTooltip(muted ? '开启自动朗读' : '关闭自动朗读'), findsOneWidget);
      await tester.enterText(find.byType(TextField), '测试');
      await tester.pump();
      await tester.tap(find.byTooltip('发送'));
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 350));
      expect(repo.plainBodies, ['测试']);
      expect(spoken, isEmpty);
      repo.streamed!.complete('**完成**[来源](https://example.test)');
      await tester.pumpAndSettle();
      if (muted) {
        expect(spoken, isEmpty);
        await tester.tap(find.byTooltip('朗读回复'));
        await tester.pumpAndSettle();
      }
      expect(spoken, ['完成来源']);
      expect(voice, 'local');
      expect(find.byTooltip('停止朗读'), findsOneWidget);
      await tester.tap(find.byTooltip(muted ? '停止朗读' : '关闭自动朗读'));
      await tester.pumpAndSettle();
      expect(stops, 1);
      expect(find.byTooltip('开启自动朗读'), findsOneWidget);
      expect((await SharedPreferences.getInstance()).getBool(key), isFalse);
      await tester.tap(find.byTooltip('朗读回复'));
      await tester.pumpAndSettle();
      expect(spoken, ['完成来源', '完成来源']);
      if (muted) {
        await messenger.handlePlatformMessage(
          channel.name,
          const StandardMethodCodec().encodeMethodCall(
            const MethodCall('speak.onError', 'Error from TextToSpeech (speak) - -7')),
          (_) {},
        );
        await tester.pump();
        expect(find.text('无法朗读，请检查系统中文语音设置'), findsOneWidget);
      } else {
        tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.inactive);
      }
      await tester.pump();
      expect(stops, 2);
      playing.complete(1);
      tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await tester.pumpAndSettle();
      expect(spoken.length, 2);
      expect(find.byTooltip('停止朗读'), findsNothing);
    });
  }

  for (final status in [401, 403]) {
    testWidgets('chat denial $status has truthful reason and a safe exit',
        (tester) async {
      final api = _Api();
      final repo = _Repository(api)..initialReadStatus = status;
      await tester.pumpWidget(MaterialApp(
        theme: AppTheme.light(),
        home: Builder(builder: (context) => Scaffold(
          body: TextButton(
            onPressed: () => Navigator.of(context).push(MaterialPageRoute<void>(
              builder: (_) => ChatScreen(
                conversation: const ConversationItem(
                  id: 'employee:ppt-generate-employee',
                  type: ConversationType.aiTask,
                  title: 'PPT 生成员',
                  subtitle: '',
                  timestampText: '',
                ),
                initialMessages: const [],
                repository: repo,
              ),
            )),
            child: const Text('打开员工'),
          ),
        )),
      ));
      await tester.tap(find.text('打开员工'));
      await tester.pumpAndSettle();
      expect(find.text(status == 401
          ? '登录凭据已失效，请返回并重新登录。'
          : '当前账号无权访问此会话，请返回并核对员工授权。'),
          findsOneWidget);
      expect(find.byType(TextField), findsNothing);
      expect(repo.plainBodies, isEmpty);
      await tester.tap(find.text('返回会话列表'));
      await tester.pumpAndSettle();
      expect(find.text('打开员工'), findsOneWidget);
      await tester.pumpWidget(const SizedBox.shrink());
      await tester.runAsync(() async {
        await repo.dispose();
        api.dispose();
      });
    });
  }

  for (final change in ['account', 'backend', 'tenant', 'error', 'unchanged']) {
    testWidgets('tool selection revalidates $change before executing',
        (tester) async {
      final api = _Api();
      final repo = _Repository(api);
      await tester.pumpWidget(MaterialApp(
        theme: AppTheme.light(),
        home: ChatScreen(
          conversation: const ConversationItem(
              id: 'pinned:assistant',
              type: ConversationType.pinnedAssistant,
              title: '小C',
              subtitle: '',
              timestampText: ''),
          initialMessages: const [],
          repository: repo,
        ),
      ));
      await tester.pumpAndSettle();
      await tester.enterText(find.byType(TextField), '继续旧任务');
      await tester.tap(find.byTooltip('更多工具'));
      await tester.pumpAndSettle();
      switch (change) {
        case 'account':
          await api.persistPairingSession({
            'access_token': 'other-account',
            'user': {'id': 2, 'username': 'other'},
          });
        case 'backend':
          await api.saveSession((await api.loadSession()).copyWith(
              serverMode: 'lan',
              fhdHost: '10.0.0.8:5000',
              localBaseUrl: 'http://10.0.0.8:5000/'));
        case 'tenant':
          await api.saveSession((await api.loadSession())
              .copyWith(relayTenantId: 'other-tenant'));
        case 'error':
          api.failResolve = true;
      }
      await tester.tap(find.text(change == 'backend' ? '验收回访' : '任务派工'));
      await tester.pumpAndSettle();
      expect(find.text('聊天工具'), findsNothing);
      if (change == 'unchanged') {
        expect(repo.plainBodies, ['帮我安排并完成这个任务：继续旧任务']);
      } else {
        expect(repo.plainBodies, isEmpty);
        if (change == 'account' || change == 'backend' || change == 'tenant') {
          // A previous execution scope's draft must not remain visible or executable.
          expect(find.text('继续旧任务'), findsNothing);
          expect(find.byType(TextField), findsNothing);
          expect(find.text('账号或连接已变更，请返回会话列表重新打开。'),
              findsOneWidget);
          expect(find.text('返回会话列表'), findsOneWidget);
        } else {
          expect(find.text('继续旧任务'), findsOneWidget);
        }
        expect(
            find.text(change == 'error'
                ? '工具暂时不可用：服务器暂时不可用，请稍后重试'
                : '账号或连接已切换，请重新打开工具'),
            findsOneWidget);
      }
      api.failResolve = false;
      await tester.pumpWidget(const SizedBox.shrink());
      await tester.runAsync(() async {
        await repo.dispose();
        api.dispose();
      });
    });
  }

  testWidgets('tool sheet cancellation keeps draft and honors reduced motion',
      (tester) async {
    final api = _Api();
    final repo = _Repository(api);
    var selections = 0;
    await tester.pumpWidget(MaterialApp(
      theme: AppTheme.light(),
      builder: (context, child) => MediaQuery(
        data: MediaQuery.of(context).copyWith(disableAnimations: true),
        child: child!,
      ),
      home: ChatScreen(
        conversation: const ConversationItem(
            id: 'pinned:assistant',
            type: ConversationType.pinnedAssistant,
            title: '小C',
            subtitle: '',
            timestampText: ''),
        initialMessages: const [],
        repository: repo,
        attachmentPicker: () async {
          selections++;
          return [];
        },
      ),
    ));
    await tester.pumpAndSettle();
    await tester.enterText(find.byType(TextField), '保留这份草稿');
    await tester.tap(find.byTooltip('更多工具'));
    await tester.pumpAndSettle();
    final route = ModalRoute.of(
        tester.element(find.byKey(const ValueKey('chat_tool_card_panel'))))!;
    expect(route.transitionDuration, Duration.zero);
    expect(find.text('聊天工具'), findsOneWidget);
    await tester.tap(find.byTooltip('关闭工具'));
    await tester.pumpAndSettle();
    expect(find.text('聊天工具'), findsNothing);
    expect(find.text('保留这份草稿'), findsOneWidget);
    expect(selections, 0);
    expect(api.attempts, 0);
    await tester.pumpWidget(const SizedBox.shrink());
    await tester.runAsync(() async {
      await repo.dispose();
      api.dispose();
    });
  });

  for (final observe in [false, true]) {
  testWidgets(
      'attachment recovery reads only its turn and a new send uses a fresh key (watching $observe)',
      (tester) async {
    final api = _Api()..attempts = 1;
    final repo = _Repository(api)..watchRun = observe;
    await tester.pumpWidget(MaterialApp(
        theme: AppTheme.light(),
        home: ChatScreen(
          conversation: const ConversationItem(
              id: 'pinned:assistant',
              type: ConversationType.pinnedAssistant,
              title: '小C',
              subtitle: '',
              timestampText: ''),
          initialMessages: const [],
          repository: repo,
          attachmentPicker: () async => [
            XFile.fromData(Uint8List.fromList([1]),
                name: 'report.csv', path: 'report.csv')
          ],
        )));
    await tester.pumpAndSettle();
    Future<void> attachAndSend() async {
      await tester.tap(find.byTooltip('更多工具'));
      await tester.pumpAndSettle();
      await tester.tap(find.text('添加文件'));
      await tester.pumpAndSettle();
      if (repo.turnKeys.isNotEmpty) await tester.enterText(find.byType(TextField), '处理这份文件');
      await tester.pumpAndSettle();
      await tester.tap(find.byTooltip('发送'));
      await tester.pumpAndSettle();
    }

    await attachAndSend();
    expect(repo.turnKeys, hasLength(1));
    expect(repo.turnKeys.single, isNotEmpty);
    expect(repo.sentBodies, ['请概述附件内容。']);
    expect(find.byTooltip('移除 report.csv'), findsNothing);
    expect(tester.widget<TextField>(find.byType(TextField)).controller!.text, isEmpty);
    final failed = tester
        .widgetList<MessageBubble>(find.byType(MessageBubble))
        .singleWhere(
            (bubble) => bubble.message.status == ChatDeliveryStatus.pending);
    expect(failed.onResend, isNull);
    expect(find.textContaining('核对'), findsNothing);
    if (observe) {
      expect(failed.message.body, '已读取图片');
      expect(api.updates.hasListener, isTrue);
      api.updates.add('已读取图片与视频');
      await tester.pumpAndSettle();
      expect(find.textContaining('等待后台执行'), findsNothing);
      expect(tester.widgetList<MessageBubble>(find.byType(MessageBubble))
          .singleWhere((b) => b.message.status == ChatDeliveryStatus.pending).message.body, '已读取图片与视频');
    }
    // Leave the stream open without its final event.
    final interval = Duration(seconds: observe ? 8 : 2);
    await tester.pump(interval);
    await tester.pump(interval);
    await tester.pumpAndSettle();
    expect(api.updates.hasListener, isFalse);
    expect(repo.turnKeys, hasLength(3));
    expect(repo.turnKeys.toSet(), hasLength(1));
    expect(repo.sentBodies, hasLength(1));
    expect(find.text('原附件处理完成'), findsOneWidget);
    await attachAndSend();
    expect(repo.turnKeys, hasLength(4));
    expect(repo.turnKeys.last, isNot(repo.turnKeys[0]));
    await tester.pumpWidget(const SizedBox.shrink());
    await tester.runAsync(() async {
      await repo.dispose();
      api.dispose();
    });
  });

  }

  testWidgets('failed upload can retry, then remove the ready attachment',
      (tester) async {
    final api = _Api();
    final repo = _Repository(api);
    await tester.pumpWidget(MaterialApp(
        theme: AppTheme.light(),
        home: ChatScreen(
          conversation: const ConversationItem(
              id: 'pinned:assistant',
              type: ConversationType.pinnedAssistant,
              title: '小C',
              subtitle: '',
              timestampText: ''),
          initialMessages: const [],
          repository: repo,
          attachmentPicker: () async => [
            XFile.fromData(Uint8List.fromList([1, 2]),
                name: 'report.csv', path: 'report.csv')
          ],
        )));
    await tester.pumpAndSettle();
    await tester.tap(find.byTooltip('更多工具'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('添加文件'));
    await tester.pumpAndSettle();
    expect(api.attempts, 1);
    expect(find.text('2 B · 上传失败'), findsOneWidget);
    await tester.tap(find.text('重试'));
    await tester.pumpAndSettle();
    expect(api.attempts, 2);
    expect(find.text('report.csv'), findsOneWidget);
    expect(find.text('2 B · 已就绪'), findsOneWidget);
    await tester.tap(find.byTooltip('移除 report.csv'));
    await tester.pumpAndSettle();
    expect(find.byTooltip('移除 report.csv'), findsNothing);
    await tester.pump(const Duration(seconds: 5));
    await tester.pumpAndSettle();
    await tester.tap(find.byTooltip('更多工具'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('添加文件'));
    await tester.pumpAndSettle();
    expect(find.byTooltip('移除 report.csv'), findsOneWidget);
    await api.clearActiveAuth();
    await tester.pumpAndSettle();
    expect(find.byTooltip('移除 report.csv'), findsNothing);
    await tester.pumpWidget(const SizedBox.shrink());
  });

  testWidgets(
      'employee attachment action explicitly hands off before selecting files',
      (tester) async {
    var pickerCalls = 0;
    final api = _Api();
    await tester.pumpWidget(MaterialApp(
        theme: AppTheme.light(),
        home: ChatScreen(
          conversation: const ConversationItem(
              id: 'employee:mod:worker',
              type: ConversationType.aiTask,
              title: '员工',
              subtitle: '',
              timestampText: ''),
          initialMessages: const [],
          repository: _Repository(api),
          attachmentPicker: () async {
            pickerCalls++;
            return [];
          },
        )));
    await tester.pumpAndSettle();
    await tester.tap(find.byTooltip('更多工具'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('文件交给小C'));
    await tester.pumpAndSettle();
    expect(pickerCalls, 0);
    expect(api.attempts, 0);
    final visible = tester.widget<ChatScreen>(find.byType(ChatScreen).last);
    expect(visible.conversation.type, ConversationType.pinnedAssistant);
    await tester.pumpWidget(const SizedBox.shrink());
  });
}
