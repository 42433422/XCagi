import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_api.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_session_store.dart';
import 'package:xcagi_flutter_poc/src/data/mobile_repository.dart';
import 'package:xcagi_flutter_poc/src/features/market/module_workspace.dart';

class _ModuleApi extends MobileApiClient {
  _ModuleApi({this.total = 21, this.cursor = false, this.legacy = false})
      : super(sessionStore: MemoryMobileSessionStore(
            MobileSessionData.empty.copyWith(
                accountKind: 'enterprise', accessToken: 'test')));

  final int total;
  final bool cursor;
  final bool legacy;
  final calls = <(String, Map<String, String>)>[];

  @override
  Future<Map<String, Object?>> workspaceRequest(String path,
      {String method = 'GET',
      Map<String, String> query = const {},
      Map<String, Object?>? body,
      required int expectedGeneration,
      required String expectedBase,
      String activeModId = ''}) async {
    expect(method, 'GET');
    if (path == 'api/mods/xcagi-oa') {
      expect(activeModId, '');
      return {
        'success': true,
        'data': {
          'id': 'xcagi-oa',
          'ai_tools': [
            {
              'tool_id': 'mod__xcagi-oa',
              'actions': [
                for (final name in ['requests', 'flows'])
                  {'action': 'query_$name', 'read_only': true}
              ]
            }
          ]
        }
      };
    }
    expect(activeModId, 'xcagi-oa');
    calls.add((path, Map.of(query)));
    if (path.endsWith('/flows')) return {'success': true, 'data': []};
    expect(path, 'api/mod/xcagi-oa/requests');
    final page = query['page'] == '2' || query['after'] == 'second' ? 2 : 1;
    final count = page == 1 ? total.clamp(0, 20).toInt() : total - 20;
    return {
      'success': true,
      'data': [
        for (var i = 0; i < count; i++)
          {'title': '申请${(page - 1) * 20 + i + 1}'}
      ],
      if (cursor) ...{
        if (page == 1 && total > 20) 'next_after': 'second'
      } else if (legacy) ...{
        'total': total
      } else ...{
        'pagination': {'total': total, 'page': page, 'page_size': 20}
      }
    };
  }
}

Future<void> _show(WidgetTester tester, _ModuleApi api) async {
  final repo = MobileRepository(client: api);
  tester.view.devicePixelRatio = 1;
  tester.view.physicalSize = const Size(600, 2400);
  addTearDown(tester.view.resetDevicePixelRatio);
  addTearDown(tester.view.resetPhysicalSize);
  addTearDown(() async {
    await repo.dispose();
    api.dispose();
  });
  await tester.pumpWidget(MaterialApp(
      home: ModuleWorkspace(repo, const MarketCapability(
          id: 'xcagi-oa', title: '办公审批', subtitle: '',
          payload: {'is_installed': true}))));
  await tester.pumpAndSettle();
}

Future<void> _tapPage(WidgetTester tester, String label) async {
  final button = find.widgetWithText(TextButton, label);
  await tester.ensureVisible(button);
  await tester.tap(button);
  await tester.pumpAndSettle();
}

void main() {
  testWidgets('OA nested pagination shows total and navigates both directions',
      (tester) async {
    final api = _ModuleApi();
    await _show(tester, api);
    expect(find.text('共 21 条'), findsOneWidget);
    await _tapPage(tester, '下一页');
    expect(api.calls.last.$2, {'page': '2'});
    expect(find.text('申请21'), findsOneWidget);
    expect(tester.widget<TextButton>(
        find.widgetWithText(TextButton, '下一页')).onPressed, isNull);
    await _tapPage(tester, '上一页');
    expect(api.calls.last.$2, isEmpty);
    await _tapPage(tester, '下一页');
    await tester.tap(find.widgetWithText(ChoiceChip, '审批流程'));
    await tester.pumpAndSettle();
    expect(api.calls.last.$1, 'api/mod/xcagi-oa/flows');
    expect(api.calls.last.$2, isEmpty);
    await tester.tap(find.widgetWithText(ChoiceChip, '我的申请'));
    await tester.pumpAndSettle();
    expect(api.calls.last.$2, isEmpty);
    expect(find.text('共 21 条'), findsOneWidget);
  });

  for (final total in [0, 20]) {
    testWidgets('OA total $total does not offer a nonexistent next page',
        (tester) async {
      await _show(tester, _ModuleApi(total: total));
      expect(find.text('共 $total 条'), findsOneWidget);
      expect(find.text('下一页'), findsNothing);
    });
  }

  testWidgets('legacy top-level total still supports page navigation',
      (tester) async {
    final api = _ModuleApi(legacy: true);
    await _show(tester, api);
    await _tapPage(tester, '下一页');
    expect(api.calls.last.$2, {'page': '2'});
  });

  testWidgets('cursor navigation still sends and removes the original cursor',
      (tester) async {
    final api = _ModuleApi(cursor: true);
    await _show(tester, api);
    await _tapPage(tester, '下一页');
    expect(api.calls.last.$2, {'after': 'second'});
    await _tapPage(tester, '上一页');
    expect(api.calls.last.$2, isEmpty);
  });
}
