import 'dart:convert';
import 'dart:io';
import 'dart:typed_data';
import 'package:flutter_test/flutter_test.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_api.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_session_store.dart';

void main() {
  late HttpServer server;
  late HttpClient http;
  late MobileApiClient api;
  late String base;
  setUp(() async {
    server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    http = HttpClient();
    base = 'http://127.0.0.1:${server.port}/';
    api = MobileApiClient(
        config: const MobileApiConfig(baseUrl: 'http://unused.invalid/'),
        httpClient: http,
        sessionStore: MemoryMobileSessionStore(MobileSessionData(
            accessToken: 'owned-token',
            userId: 7,
            serverMode: 'lan',
            localBaseUrl: base)));
  });
  tearDown(() async {
    http.close(force: true);
    await server.close(force: true);
  });

  test('upload and chat use same selected backend, actor and conversation',
      () async {
    final requests = <String>[];
    server.listen((request) async {
      expect(request.headers.value('authorization'), 'Bearer owned-token');
      requests.add(request.uri.path);
      final raw = await utf8.decodeStream(request);
      if (request.uri.path.endsWith('upload')) {
        expect(request.headers.contentType!.mimeType, 'multipart/form-data');
        expect(raw, contains('name="file"; filename="report.csv"'));
        expect(raw, contains('a,b\n1,2'));
        request.response.headers.contentType = ContentType.json;
        request.response.write(jsonEncode({
          'success': true,
          'data': {'upload_id': 'owned-123'}
        }));
      } else {
        final body = jsonDecode(raw) as Map;
        expect(body['session_id'], 'pinned:assistant');
        expect(body['context']['attachment_upload_ids'], ['owned-123']);
        expect(body['context']['idempotency_key'], 'turn-test');
        request.response.headers.contentType =
            ContentType('text', 'event-stream', charset: 'utf-8');
        request.response
            .write('data: {"type":"done","result":{"response":"已读取"}}\n\n');
      }
      await request.response.close();
    });
    final attachment = await api.uploadChatAttachment(
        name: 'report.csv',
        bytes: utf8.encode('a,b\n1,2'),
        conversationId: 'pinned:assistant');
    expect(
        await api.streamAttachmentChat('分析附件',
            conversationId: 'pinned:assistant',
            idempotencyKey: 'turn-test',
            attachments: [attachment]),
        '已读取');
    expect(requests,
        ['/api/platform-shell/chat-office-file-upload', '/api/ai/chat/stream']);
  });

  test('photo and video share one visual turn, not an office upload', () async {
    final photo = [137,80,78,71,13,10,26,10], video = [0,0,0,24,...ascii.encode('ftypisom')];
    final files = [
      await api.uploadChatAttachment(name: 'a.png', bytes: photo, conversationId: 'c'),
      await api.uploadChatAttachment(name: 'b.mp4', bytes: video, conversationId: 'c'),
    ];
    final paths = <String>[], tokens = <String>[];
    server.listen((request) async {
      paths.add(request.uri.path);
      final ctx = jsonDecode(await utf8.decodeStream(request))['context'] as Map;
      expect(ctx['turn_id'], 't');
      expect(ctx.keys, isNot(contains('recent_messages')));
      expect(ctx.keys, isNot(contains('idempotency_key')));
      expect(ctx.keys, isNot(contains('attachment_upload_ids')));
      final media = ctx['multimodal_attachments'] as List;
      expect(media.map((m) => m['kind']), ['image', 'video']);
      expect(media.map((m) => m['data_url']), [
        'data:image/png;base64,${base64Encode(photo)}', 'data:video/mp4;base64,${base64Encode(video)}']);
      request.response.headers.contentType = ContentType('text','event-stream',charset:'utf-8');
      request.response.write('data: {"type":"token","text":"图"}\n\ndata: {"type":"token","text":"视频"}\n\n'
          'data: {"type":"done","result":{"response":"图视频"}}\n\n');
      await request.response.close();
    });
    expect(await api.streamAttachmentChat('分析', conversationId:'c', idempotencyKey:'t',
        recentMessages: const [{'role':'user','content':'prior'}], attachments: files, onToken: tokens.add), '图视频');
    expect(tokens, ['图','视频']);
    expect(paths, ['/api/ai/chat/stream']);
    final doc = MobileChatAttachment(uploadId:'doc', name:'d.csv', baseUrl:base,
        authGeneration:api.authGeneration, conversationId:'c');
    await expectLater(api.streamAttachmentChat('分析', conversationId:'c', idempotencyKey:'u',
        attachments:[...files,doc]), throwsA(isA<MobileApiException>().having((e) => e.statusCode, 'code', 422)));
    await expectLater(api.streamAttachmentChat('分析', conversationId:'other', idempotencyKey:'u',
        attachments:files), throwsA(isA<MobileApiException>().having((e) => e.statusCode, 'code', 409)));
    expect(paths, hasLength(1));
  });

  test('oversized video fails before encoding or uploading', () async {
    await expectLater(api.uploadChatAttachment(name:'big.mp4', bytes:Uint8List(12*1024*1024+1),
        conversationId:'c'), throwsA(isA<MobileApiException>().having((e) => e.statusCode, 'code', 413)));
  });

  test('interrupted attachment stream is not reported as completed', () async {
    server.listen((request) async {
      await request.drain<void>();
      request.response.headers.contentType =
          ContentType('text', 'event-stream', charset: 'utf-8');
      request.response.write('data: {"type":"token","text":"partial"}\n\n');
      await request.response.close();
    });
    final receipt = MobileChatAttachment(
        uploadId: 'owned',
        name: 'a.csv',
        baseUrl: base,
        authGeneration: api.authGeneration,
        conversationId: 'c');
    await expectLater(
        api.streamAttachmentChat('分析',
            conversationId: 'c',
            idempotencyKey: 'turn-test',
            attachments: [receipt]),
        throwsA(isA<MobileApiException>()
            .having((e) => e.errorCode, 'code', 'CHAT_RECEIPT_PENDING')));
  });

  test('untrusted upload without owned receipt is not accepted', () async {
    server.listen((request) async {
      await request.drain<void>();
      request.response.headers.contentType = ContentType.json;
      request.response.write(
          '{"success":true,"data":{"file_path":"uploads/a.xls","attachment_warning":"请另存为 XLSX"}}');
      await request.response.close();
    });
    await expectLater(
        api.uploadChatAttachment(
            name: 'a.xls', bytes: [1], conversationId: 'c'),
        throwsA(isA<MobileApiException>()
            .having((e) => e.message, 'message', '请另存为 XLSX')));
  });

  test(
      'expired session and mismatched conversation reject attachment before network',
      () async {
    final receipt = MobileChatAttachment(
        uploadId: 'owned',
        name: 'a.csv',
        baseUrl: base,
        authGeneration: api.authGeneration,
        conversationId: 'c');
    await expectLater(
        api.streamAttachmentChat('分析',
            conversationId: 'other',
            idempotencyKey: 'turn-test',
            attachments: [receipt]),
        throwsA(isA<MobileApiException>()));
    await api.clearActiveAuth();
    await expectLater(
        api.streamAttachmentChat('分析',
            conversationId: 'c',
            idempotencyKey: 'turn-test',
            attachments: [receipt]),
        throwsA(isA<MobileApiException>()));
  });

  test('logout while upload is in flight never returns old-account receipt',
      () async {
    server.listen((request) async {
      await request.drain<void>();
      await api.clearActiveAuth();
      request.response.headers.contentType = ContentType.json;
      request.response
          .write('{"success":true,"data":{"upload_id":"old-owner"}}');
      await request.response.close();
    });
    await expectLater(
        api.uploadChatAttachment(
            name: 'a.csv', bytes: [1], conversationId: 'c'),
        throwsA(isA<MobileApiException>()
            .having((e) => e.statusCode, 'status', 409)));
  });

  test('oversize file and too many references are rejected locally', () async {
    await expectLater(
        api.uploadChatAttachment(
            name: 'a.csv',
            bytes: List.filled(16 * 1024 * 1024 + 1, 0),
            conversationId: 'c'),
        throwsA(isA<MobileApiException>()
            .having((e) => e.statusCode, 'status', 413)));
    final receipt = MobileChatAttachment(
        uploadId: 'owned',
        name: 'a.csv',
        baseUrl: base,
        authGeneration: api.authGeneration,
        conversationId: 'c');
    await expectLater(
        api.streamAttachmentChat('分析',
            conversationId: 'c',
            idempotencyKey: 'turn-test',
            attachments: List.filled(5, receipt)),
        throwsA(isA<MobileApiException>()));
  });
}
