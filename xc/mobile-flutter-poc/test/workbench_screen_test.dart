import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:skeletonizer/skeletonizer.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_api.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_models.dart';
import 'package:xcagi_flutter_poc/src/api/mobile_session_store.dart';
import 'package:xcagi_flutter_poc/src/data/mobile_repository.dart';
import 'package:xcagi_flutter_poc/src/data/ai_employee_profile.dart';
import 'package:xcagi_flutter_poc/src/features/chat/chat_screen.dart';
import 'package:xcagi_flutter_poc/src/features/circle/ai_circle_screen.dart';
import 'package:xcagi_flutter_poc/src/features/discover/discover_screen.dart';
import 'package:xcagi_flutter_poc/src/features/discover/platform_panel.dart';
import 'package:xcagi_flutter_poc/src/features/market/module_workspace.dart';
import 'package:xcagi_flutter_poc/src/features/market/market_list_screen.dart';
import 'package:xcagi_flutter_poc/src/features/approval/native_approval_workspace.dart';
import 'package:xcagi_flutter_poc/src/features/tasks/task_list_screen.dart';
import 'package:xcagi_flutter_poc/src/features/webview/desktop_tool_webview_screen.dart';
import 'package:xcagi_flutter_poc/src/features/workspace/employee_workspace_screen.dart';
import 'package:xcagi_flutter_poc/src/models/conversation.dart';
import 'package:xcagi_flutter_poc/src/theme/app_theme.dart';

import 'employee_workspace_fixture.dart' as workspace;

MobileNavMenuItem _nav(String key, String name, String group,
        {bool desktop = false, String? path}) =>
    MobileNavMenuItem(
        key: key,
        name: name,
        icon: '',
        path: path ?? '/$key',
        source: 'core',
        modId: null,
        mobileGroup: group,
        requiresDesktop: desktop);

Future<void> _show(
  WidgetTester tester,
  _Repository repository, {
  bool reduceMotion = false,
  double textScale = 1,
  ThemeData? theme,
  Size size = const Size(430, 1400),
}) async {
  tester.view.devicePixelRatio = 1;
  tester.view.physicalSize = size;
  addTearDown(tester.view.resetDevicePixelRatio);
  addTearDown(tester.view.resetPhysicalSize);
  addTearDown(() async {
    await repository.dispose();
    repository.client.dispose();
  });
  await tester.pumpWidget(MaterialApp(
      theme: theme,
      builder: (context, child) => MediaQuery(
            data: MediaQuery.of(context).copyWith(
                disableAnimations: reduceMotion,
                textScaler: TextScaler.linear(textScale)),
            child: child!,
          ),
      home: Scaffold(body: DiscoverScreen(repository: repository))));
  await tester.pump();
}

void main() {
  for (final kind in ['admin', 'admin_portal', 'enterprise', 'personal']) {
    test('legacy nav with industry seeds is filtered for $kind', () async {
      final api = _NavApi(kind);
      final repo = MobileRepository(client: api);
      addTearDown(repo.dispose);
      addTearDown(api.dispose);
      final result = await repo.loadWorkbench();
      expect(result.items.map((m) => m.key), ['settings']);
      expect(result.nativeModules!.map((m) => m['id']), kind == 'enterprise' ? ['signed'] : isEmpty);
      expect(api.catalogCalls, kind == 'enterprise' ? 1 : 0);
    });
  }
  test('verified empty list remains authoritative after uninstall', () async {
    final api = _NavApi('enterprise', verified: true);
    final repo = MobileRepository(client: api);
    addTearDown(repo.dispose);
    addTearDown(api.dispose);
    expect((await repo.loadWorkbench()).nativeModules, isEmpty);
    expect(api.catalogCalls, 0);
  });

  for (final scenario in ['verified', 'empty', 'offline', 'admin', 'personal']) {
    testWidgets('market opens only native workbench modules: $scenario', (tester) async {
      final repo = _Repository()
        ..kind = scenario == 'admin' || scenario == 'personal' ? scenario : 'enterprise'
        ..navError = scenario == 'offline'
        ..nativeModuleIds = scenario == 'empty' ? <String>{} : {'xcagi-oa'}
        ..modules = const [
          MarketCapability(id: 'xcagi-module-maker', title: '模块制作', subtitle: '', payload: {'is_installed': true}),
          MarketCapability(id: 'xcagi-employee-maker', title: '员工制作', subtitle: '', payload: {'is_installed': true}),
          MarketCapability(id: 'xcagi-oa', title: '原生审批', subtitle: '', payload: {'is_installed': true}),
        ];
      tester.view.devicePixelRatio = 1;
      tester.view.physicalSize = const Size(430, 1000);
      addTearDown(tester.view.resetDevicePixelRatio);
      addTearDown(tester.view.resetPhysicalSize);
      addTearDown(() async {
        await repo.dispose();
        repo.client.dispose();
      });
      await tester.pumpWidget(MaterialApp(home: MarketListScreen(repository: repo)));
      await tester.pumpAndSettle();
      expect(find.text('打开'), scenario == 'verified' ? findsOneWidget : findsNothing);
      for (final title in ['模块制作', '员工制作']) {
        await tester.tap(find.text(title));
        await tester.pumpAndSettle();
        expect(find.text('确认卸载'), findsOneWidget);
        expect(find.byType(ModuleWorkspace), findsNothing);
        Navigator.of(tester.element(find.text('确认卸载'))).pop();
        await tester.pumpAndSettle();
      }
    });
  }

  test('admin pages match the desktop navigation catalog in order', () {
    final catalog = jsonDecode(File('../config/core_navigation.json').readAsStringSync());
    expect([for (final p in platformPages) [p.key, p.title, p.group, p.path]],
        [for (final p in catalog['admin_pages']) [p['key'], p['name'], p['mobile_group'], p['path']]]);
  });

  testWidgets('admin workbench and search never list business or industry apps', (tester) async {
    final repo = _Repository()..kind = 'admin'
      ..menu = [_nav('admin-entitlements','用户管理','business'), _nav('industry','行业工作区','business')]
      ..modules = [const MarketCapability(id:'xcagi-qms',title:'质量管理',subtitle:'',payload:{'is_installed':true})];
    await _show(tester, repo);
    await tester.pumpAndSettle();
    expect(find.text('经营'), findsOneWidget);
    expect(find.text('市场总览'), findsOneWidget);
    for (final label in ['已安装模块','行业工作区','质量管理','我的电脑','业务应用']) {
      expect(find.text(label), findsNothing);
    }
    await tester.tap(find.byTooltip('搜索工作台'));
    await tester.pumpAndSettle();
    for (final label in ['用户管理', 'AI 市场', '专属客服', '自治审批中心', '客户交付中心', '知识库', '服务器后台总览']) {
      await tester.enterText(find.byType(TextField), label);
      await tester.pumpAndSettle();
      expect(find.text(label), findsNWidgets(2));
    }
    await tester.enterText(find.byType(TextField), '质量');
    await tester.pumpAndSettle();
    expect(find.text('质量管理'), findsNothing);
  });

  testWidgets('platform management opens native Flutter panels only', (tester) async {
    final repo = _Repository(api: _NavApi('admin'))..kind = 'admin'
      ..menu = [_nav('admin-entitlements', '用户管理', 'business')];
    await _show(tester, repo);
    await tester.pumpAndSettle();
    for (final page in platformPages.where((p) => platformReads.containsKey(p.key))) {
      final entry = find.byKey(ValueKey('workbench-${page.key}'));
      await tester.scrollUntilVisible(entry, 310, scrollable: find.byType(Scrollable).first);
      await tester.ensureVisible(entry);
      await tester.pumpAndSettle();
      await tester.tap(entry);
      await tester.pumpAndSettle();
      expect(find.byType(DesktopToolWebViewScreen), findsNothing);
      expect(tester.widget<PlatformPanel>(find.byType(PlatformPanel)).page, page.key);
      await tester.pageBack();
      await tester.pumpAndSettle();
    }
  });

  testWidgets('product review validates the note and confirms before a single write', (tester) async {
    final api = _NavApi('admin');
    final repo = _Repository(api: api)..kind = 'admin'
      ..menu = [_nav('admin-entitlements','用户管理','business')];
    await _show(tester,repo);
    await tester.pumpAndSettle();
    await tester.tap(find.text('市场总览'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('商品甲'));
    await tester.pumpAndSettle();
    for (final note in ['', '测试下架原因']) {
      await tester.tap(find.text('下架'));
      await tester.pumpAndSettle();
      await tester.enterText(find.descendant(of: find.byType(AlertDialog), matching: find.byType(TextField)), note);
      await tester.tap(find.widgetWithText(FilledButton,'下架'));
      await tester.pumpAndSettle();
      if (note.isEmpty) expect(api.decisions,isEmpty);
    }
    expect(api.decisions, ['7:delist:测试下架原因']);
    expect(productActions({'compliance_status':'under_review'}).keys, ['approve','delist']);
    expect(productActions({'compliance_status':'delisted'}).keys, ['restore']);
    expect(productActions({'compliance_status':'restricted','is_public':true})['approve'], '解除限制');
  });

  testWidgets('grant edits read the selected user back and support cancel', (tester) async {
    final api = _NavApi('admin');
    final repo = _Repository(api: api)..kind = 'admin'
      ..menu = [_nav('admin-entitlements','用户管理','business')];
    await _show(tester,repo);
    await tester.pumpAndSettle();
    final entry = find.byKey(const ValueKey('workbench-admin-entitlements'));
    await tester.scrollUntilVisible(entry, 310, scrollable: find.byType(Scrollable).first);
    await tester.ensureVisible(entry);
    await tester.pumpAndSettle();
    await tester.tap(entry);
    await tester.pumpAndSettle();
    await tester.tap(find.text('测试用户'));
    await tester.pumpAndSettle();
    for (final confirm in ['取消','确认','确认']) {
      await tester.tap(find.text('测试模块'));
      await tester.pumpAndSettle();
      await tester.tap(find.text(confirm));
      await tester.pumpAndSettle();
      if (confirm == '取消') expect(api.decisions,isEmpty);
    }
    expect(api.decisions, ['9:mods:test-mod:true','9:mods:test-mod:false']);
    expect(api.grantReads,3);
    await tester.tap(find.text('平台管理员'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('确认'));
    await tester.pumpAndSettle();
    expect(api.decisions.last, '9:admin:null:true');
  });

  testWidgets('owner decisions require permission and explicit confirmation', (tester) async {
    final api = _NavApi('admin');
    final repo = _Repository(api: api)..kind = 'admin'
      ..menu = [_nav('admin-entitlements', '用户管理', 'business')];
    await _show(tester, repo);
    await tester.pumpAndSettle();
    final entry = find.byKey(const ValueKey('workbench-approval-hub'));
    await tester.ensureVisible(entry);
    await tester.tap(entry);
    await tester.pumpAndSettle();
    await tester.tap(find.text('WO-1'));
    await tester.pumpAndSettle();
    expect(find.text('通过'), findsNothing);
    await tester.tap(find.text('WO-2'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('通过'));
    await tester.pumpAndSettle();
    await tester.tap(find.text('取消'));
    await tester.pumpAndSettle();
    expect(api.decisions, isEmpty);
    await tester.tap(find.text('通过'));
    await tester.pumpAndSettle();
    await tester.tap(find.widgetWithText(FilledButton, '通过'));
    await tester.pumpAndSettle();
    expect(api.decisions, ['WO-2:approved']);
  });

  test('admin read fails closed on enterprise sessions and invalid payloads', () async {
    final api = _NavApi('enterprise');
    addTearDown(api.dispose);
    await expectLater(api.adminWorkspaceRead('api/xcmax/ops/founder-autonomy',
        expectedGeneration: api.authGeneration, expectedBase: await api.resolveSessionBaseUrl()),
        throwsStateError);
    expect(() => platformRows('market-overview', {'success': false, 'items': []}), throwsStateError);
    expect(() => platformRows('market-overview', {'data': {}}), throwsStateError);
    expect(platformRows('market-overview', {'data': {'items': [{'title': '测试'}]}}).single['title'], '测试');
  });

  test('business permissions restrict purchase selectors and BI drilldown', () {
    for (final key in ['suppliers', 'warehouses']) {
      expect(moduleTabVisible('xcagi-scm', key, {}), isFalse);
      expect(moduleTabVisible('xcagi-scm', key, {'can_create': true}), isTrue);
    }
    expect(moduleTabVisible('xcagi-wms', 'warehouses', {}), isTrue);
    expect(moduleTabVisible('xcagi-bi', 'orders', {'can_drilldown': false}), isFalse);
  });
  test('only expose registered read actions for the installed module', () {
    expect(moduleQueries({'ai_tools': [
      {'tool_id': 'mod__other', 'actions': [{'action': 'query_other', 'read_only': true}]},
      {'tool_id': 'mod__fresh', 'actions': [
        for (final name in ['query_orders', 'query_orders', 'query_../invalid', 'write'])
          {'action': name, 'read_only': true},
        {'action': 'query_wrong', 'read_only': false},
      ]},
    ]}, 'fresh'), ['orders']);
  });

  testWidgets('a new installation appears and disappears on refresh without a nav row', (tester) async {
    final repo = _Repository();
    await _show(tester, repo);
    await tester.pumpAndSettle();
    for (final installed in [true, false]) {
      repo.modules = [MarketCapability(id: 'new-mod', title: '新装模块', subtitle: '',
          payload: {'is_installed': installed})];
      await tester.tap(find.byTooltip('刷新工作台'));
      await tester.pumpAndSettle();
      expect(find.text('新装模块'), installed ? findsOneWidget : findsNothing);
    }
  });

  for (final brightness in Brightness.values) {
    testWidgets('workbench keeps distinct shortcuts and themed list icons in $brightness',
        (tester) async {
      final repository = _Repository()
        ..menu = [
          _nav('desktop-job', '电脑任务', 'computer', desktop: true),
          _nav('print', '打印管理', 'business'),
        ];
      await _show(tester, repository,
          theme: brightness == Brightness.light
              ? AppTheme.light()
              : AppTheme.dark());
      final fills = <Color>{};
      for (final title in [
        'AI交流圈', '任务', '审批', '打印管理', '拍照与文件',
        '扫码绑定电脑', '电脑任务',
      ]) {
        final icon = find.byKey(ValueKey('we_cell_icon_$title'));
        final box = find.byKey(ValueKey('we_cell_icon_box_$title'));
        expect(icon, findsOneWidget);
        final colors = AppTheme.colors(tester.element(icon));
        final decoration = tester.widget<Container>(box).decoration;
        if (const {'AI交流圈', '任务', '审批', '拍照与文件'}.contains(title)) {
          expect(tester.widget<Icon>(icon).color, Colors.white);
          final tile = decoration as ShapeDecoration;
          expect(tile.shape, isA<RoundedSuperellipseBorder>());
          fills.add(tile.gradient!.colors.last);
        } else {
          expect(tester.widget<Icon>(icon).color, colors.brand);
          expect((decoration as BoxDecoration).color, colors.brandContainer);
        }
      }
      expect(fills, hasLength(4));
      expect(find.byKey(const ValueKey('we_top_bar_divider_工作台')), findsNothing);
      expect(tester.takeException(), isNull);
    });
  }

  testWidgets(
      'pending menu retains useful task and data entries without fake device status',
      (tester) async {
    final repository = _Repository()
      ..pendingNav = Completer<List<MobileNavMenuItem>>()
      ..pendingDevices = Completer<List<MobileDesktopDevice>>();
    await _show(tester, repository);
    for (final title in [
      '工作台',
      '问小C',
      'AI交流圈',
      '开启对话',
      '业务应用',
      '我的电脑',
      '任务',
      '审批',
      '拍照与文件'
    ]) {
      expect(find.text(title), findsOneWidget);
    }
    expect(find.text('正在读取电脑状态…'), findsOneWidget);
    expect(find.byKey(const ValueKey('workbench-devices-skeleton')),
        findsOneWidget);
    expect(find.text('尚未绑定电脑'), findsNothing);
    expect(find.text('员工工作台'), findsNothing);
    expect(find.text('数据对接中心'), findsNothing);
    expect(find.text('通知与公告'), findsNothing);
    expect(find.text('扫码绑定电脑'), findsOneWidget);
  });

  testWidgets(
      'loading skeletons respect reduced motion and vanish on empty results',
      (tester) async {
    final repository = _Repository()
      ..pendingNav = Completer<List<MobileNavMenuItem>>()
      ..pendingDevices = Completer<List<MobileDesktopDevice>>();
    await _show(tester, repository, reduceMotion: true);
    final skeletons = tester.widgetList<Skeletonizer>(
        find.byWidgetPredicate((widget) => widget is Skeletonizer));
    expect(skeletons, hasLength(2));
    for (final skeleton in skeletons) {
      expect(skeleton.effect, isA<SolidColorEffect>());
      expect(skeleton.enableSwitchAnimation, isFalse);
      expect(skeleton.ignorePointers, isTrue);
    }
    expect(find.text('在线'), findsNothing);
    expect(find.text('离线'), findsNothing);
    await tester.pumpAndSettle();
    repository.pendingNav!.complete([]);
    repository.pendingDevices!.complete([]);
    await tester.pumpAndSettle();
    expect(find.byWidgetPredicate((widget) => widget is Skeletonizer),
        findsNothing);
    expect(find.text('暂无可用业务应用'), findsOneWidget);
    expect(find.text('尚未绑定电脑'), findsOneWidget);
  });

  testWidgets('failed requests show errors without loading skeletons',
      (tester) async {
    await _show(
        tester,
        _Repository()
          ..navError = true
          ..deviceError = true);
    expect(find.text('应用加载失败'), findsOneWidget);
    expect(find.text('无法确认电脑状态'), findsOneWidget);
    expect(find.byWidgetPredicate((widget) => widget is Skeletonizer),
        findsNothing);
    expect(find.text('在线'), findsNothing);
  });

  testWidgets(
      'device identity and status fit large text without inventing actions',
      (tester) async {
    final repository = _Repository()
      ..devices = [
        const MobileDesktopDevice(
          deviceId: 'office',
          label: '办公室用于处理业务的共享电脑',
          platform: 'Windows',
          online: false,
          lastSeenAt: '',
        )
      ];
    await _show(tester, repository,
        reduceMotion: true, textScale: 1.6, size: const Size(320, 2200));
    final card = find.byKey(const ValueKey('workbench-device-office'));
    expect(card, findsOneWidget);
    expect(find.text('办公室用于处理业务的共享电脑'), findsOneWidget);
    expect(find.text('离线'), findsOneWidget);
    expect(find.text('最近在线：暂无记录'), findsOneWidget);
    expect(find.descendant(of: card, matching: find.byType(InkWell)),
        findsNothing);
    expect(tester.takeException(), isNull);
  });

  testWidgets(
      'shared groups deduplicate entries and AI ecosystem opens its actual web page',
      (tester) async {
    final repository = _Repository()
      ..menu = [
        _nav('approval-hub', '审批中心', 'tasks'),
        _nav('business-docking', '数据对接中心', 'data'),
        _nav('ai-ecosystem', 'AI生态', 'business'),
        _nav('settings', '系统设置', 'business'),
        _nav('admin-entitlements', '授权管理', 'business'),
      ];
    await _show(tester, repository);
    expect(
        find.byKey(const ValueKey('workbench-approval-hub')), findsOneWidget);
    expect(find.text('数据对接中心'), findsOneWidget);
    expect(find.text('系统设置'), findsOneWidget);
    expect(find.text('授权管理'), findsNothing);
    expect(find.text('AI 市场'), findsOneWidget);
    await tester.tap(find.text('AI生态'));
    await tester.pumpAndSettle();
    final web = tester.widget<DesktopToolWebViewScreen>(
        find.byType(DesktopToolWebViewScreen));
    expect(web.path, '/ai-ecosystem');
    expect(web.api, same(repository.client));
  });

  testWidgets(
      'opens the host employee graph by tapping through the authorized workbench',
      (tester) async {
    const graphPath = '/workflow-employee-space/stitch-full';
    final repository = _Repository(api: workspace.Api())
      ..menu = [
        MobileNavMenuItem.fromJson({
          'key': 'employee-workflow',
          'name': '编制工作台',
          'mobile_group': 'tasks',
          'path': '/employee-workbench',
          'employee_graph_path': graphPath,
        }),
      ];
    await _show(tester, repository);
    await tester.tap(find.text('编制工作台'));
    await tester.pumpAndSettle();
    final screen = tester.widget<EmployeeWorkspaceScreen>(
        find.byType(EmployeeWorkspaceScreen));
    expect(screen.graphPath, graphPath);
    expect(find.text('员工与任务'), findsOneWidget);
    await tester.ensureVisible(find.text('员工图谱'));
    await tester.tap(find.text('员工图谱'));
    await tester.pumpAndSettle();
    final graph = tester.widget<DesktopToolWebViewScreen>(
        find.byType(DesktopToolWebViewScreen));
    expect(graph.path, graphPath);
    expect(graph.api, same(repository.client));
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets('a workbench without a granted graph path has no graph shortcut',
      (tester) async {
    final repository = _Repository(api: workspace.Api())
      ..menu = [_nav('employee-workflow', '编制工作台', 'tasks')];
    await _show(tester, repository);
    await tester.tap(find.text('编制工作台'));
    await tester.pumpAndSettle();
    expect(find.byType(EmployeeWorkspaceScreen), findsOneWidget);
    expect(find.text('员工与任务'), findsOneWidget);
    expect(find.text('员工图谱'), findsNothing);
    await tester.pumpWidget(const SizedBox());
  });

  testWidgets(
      'empty authorized menu never exposes desktop application fallbacks',
      (tester) async {
    await _show(tester, _Repository());
    expect(find.byKey(const ValueKey('workbench-settings')), findsNothing);
    expect(
        find.byKey(const ValueKey('workbench-business-docking')), findsNothing);
    expect(find.byKey(const ValueKey('workbench-employee-workflow')),
        findsNothing);
    expect(
        find.byKey(const ValueKey('workbench-approval-hub')), findsOneWidget);
  });
  testWidgets('host settings use the authorized path and the current session',
      (tester) async {
    const settingsPath = '/settings?section=model-payment';
    final repository = _Repository()
      ..menu = [_nav('settings', '系统设置', 'business', path: settingsPath)];
    await _show(tester, repository);
    await tester.tap(find.byKey(const ValueKey('workbench-settings')));
    await tester.pumpAndSettle();
    final page = tester.widget<DesktopToolWebViewScreen>(
        find.byType(DesktopToolWebViewScreen));
    expect(page.path, settingsPath);
    expect(page.api, same(repository.client));
  });

  for (final key in ['business-docking', 'ai-ecosystem', 'approval-hub']) {
    testWidgets('authorized $key preserves its Mod scoped route',
        (tester) async {
      final path = '/mod/authorized/$key?view=mobile';
      final repository = _Repository()
        ..menu = [_nav(key, '授权应用', 'business', path: path)];
      await _show(tester, repository);
      await tester.tap(find.byKey(ValueKey('workbench-$key')));
      await tester.pumpAndSettle();
      if (key == 'approval-hub') {
        final native = tester.widget<NativeApprovalWorkspace>(
            find.byType(NativeApprovalWorkspace));
        expect(native.apiBase, 'api/mod/authorized');
        expect(native.repository, same(repository));
        expect(find.byType(DesktopToolWebViewScreen), findsNothing);
      } else {
        final web = tester.widget<DesktopToolWebViewScreen>(
            find.byType(DesktopToolWebViewScreen));
        expect(web.path, path);
        expect(web.api, same(repository.client));
      }
    });
  }

  for (final change in ['account', 'backend']) {
    testWidgets(
        'first $change change clears completed data after cached session load',
        (tester) async {
      final api = MobileApiClient(
          sessionStore: MemoryMobileSessionStore(const MobileSessionData(
        accessToken: 'account-a',
        userId: 1,
        serverMode: 'lan',
        fhdHost: '10.0.0.9:5011',
        localBaseUrl: 'http://10.0.0.9:5011/',
      )));
      await api.loadSession();
      final repository = _Repository(api: api)
        ..menu = [_nav('old-app', '原账号应用', 'business')]
        ..devices = [
          const MobileDesktopDevice(
              deviceId: 'old-device',
              label: '原账号电脑',
              platform: 'Windows',
              online: true,
              lastSeenAt: '')
        ];
      await _show(tester, repository);
      expect(find.text('原账号应用'), findsOneWidget);
      expect(find.text('原账号电脑'), findsOneWidget);
      repository.pendingNav = Completer<List<MobileNavMenuItem>>();
      repository.pendingDevices = Completer<List<MobileDesktopDevice>>();
      if (change == 'account') {
        await api.clearActiveAuth();
      } else {
        await api.saveLocalSettings(serverMode: 'cloud');
      }
      await tester.pump();
      expect(find.text('原账号应用'), findsNothing);
      expect(find.text('原账号电脑'), findsNothing);
      expect(find.text('正在读取电脑状态…'), findsOneWidget);
      repository.pendingNav!.complete([_nav('new-app', '当前应用', 'business')]);
      repository.pendingDevices!.complete([]);
      await tester.pumpAndSettle();
      expect(find.text('当前应用'), findsOneWidget);
      expect(find.text('尚未绑定电脑'), findsOneWidget);
    });
  }

  testWidgets(
      'device errors retry into actual status and only required actions show computer hint',
      (tester) async {
    final repository = _Repository()
      ..deviceError = true
      ..menu = [
        _nav('print', '打印管理', 'business'),
        _nav('desktop-job', '电脑任务', 'computer', desktop: true),
      ];
    await _show(tester, repository);
    expect(find.text('无法确认电脑状态'), findsOneWidget);
    expect(find.text('离线'), findsNothing);
    expect(find.text('需要电脑执行 · 电脑状态待确认'), findsOneWidget);
    repository.deviceError = false;
    repository.devices = [
      const MobileDesktopDevice(
          deviceId: 'paired-a',
          label: '办公室电脑',
          platform: 'Windows',
          online: true,
          lastSeenAt: '2026-11-17T08:30:00Z')
    ];
    await tester.tap(find.widgetWithText(TextButton, '重试'));
    await tester.pumpAndSettle();
    expect(find.text('办公室电脑'), findsOneWidget);
    expect(find.text('在线'), findsOneWidget);
    expect(find.textContaining('最近在线：2026-11-17'), findsOneWidget);
    expect(find.text('需要电脑执行 · 有电脑在线'), findsOneWidget);
    expect(find.text('扫码绑定电脑'), findsOneWidget);
    expect(repository.deviceCalls, 2);
  });

  testWidgets(
      'tasks and AI circle keep native navigation with the selected repository',
      (tester) async {
    final repository = _Repository();
    await _show(tester, repository);
    await tester.tap(find.byKey(const ValueKey('workbench-tasks')));
    await tester.pumpAndSettle();
    expect(
        tester.widget<TaskListScreen>(find.byType(TaskListScreen)).repository,
        same(repository));
    Navigator.of(tester.element(find.byType(TaskListScreen))).pop();
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(const ValueKey('workbench-ai-circle')));
    await tester.pumpAndSettle();
    expect(
        tester.widget<AiCircleScreen>(find.byType(AiCircleScreen)).repository,
        same(repository));
  });

  testWidgets('workbench search uses current entries and restores the assistant', (tester) async {
    final repository = _Repository()..menu = [
      _nav('inventory', '仓库库存', 'business'), _nav('admin-entitlements', '授权库存', 'business'),
    ];
    await _show(tester, repository);
    await tester.pumpAndSettle();
    await tester.tap(find.byTooltip('搜索工作台'));
    await tester.pumpAndSettle();
    await tester.enterText(find.byType(TextField), '库存');
    await tester.pumpAndSettle();
    expect(find.text('仓库库存'), findsOneWidget);
    expect(find.text('授权库存'), findsNothing);
    expect(find.text('审批'), findsNothing);
    await tester.tap(find.byTooltip('关闭搜索'));
    await tester.pumpAndSettle();
    expect(find.text('问小C'), findsOneWidget);
    expect(find.text('审批'), findsOneWidget);
  });

  testWidgets('photo and file entry opens native assistant attachments',
      (tester) async {
    final repository = _Repository();
    await _show(tester, repository);
    await tester.tap(find.byKey(const ValueKey('workbench-photo-files')));
    await tester.pumpAndSettle();
    final chat = tester.widget<ChatScreen>(find.byType(ChatScreen));
    expect(chat.repository, same(repository));
    expect(chat.conversation.type, ConversationType.pinnedAssistant);
  });
}

class _Repository extends MobileRepository {
  _Repository({MobileApiClient? api})
      : super(
            client: api ??
                MobileApiClient(sessionStore: MemoryMobileSessionStore()));
  String kind = 'enterprise';
  List<MarketCapability> modules = [];
  Set<String>? nativeModuleIds;
  @override
  Future<List<MarketCapability>> loadMarketCapabilities({required bool employees}) async => modules;
  List<MobileNavMenuItem> menu = [];
  List<MobileDesktopDevice> devices = [];
  Completer<List<MobileNavMenuItem>>? pendingNav;
  Completer<List<MobileDesktopDevice>>? pendingDevices;
  bool deviceError = false;
  bool navError = false;
  int deviceCalls = 0;
  @override
  Future<MobileNavMenuData> loadWorkbench() async {
    if (navError) throw StateError('offline');
    return MobileNavMenuData(items: pendingNav == null ? menu : await pendingNav!.future,
      accountKind: kind, nativeModules: [
        for (final m in modules)
          if (m.payload['is_installed'] == true && (nativeModuleIds?.contains(m.id) ?? true))
            {'id':m.id,'name':m.title}
      ]);
  }

  @override
  Future<List<MobileDesktopDevice>> loadDesktopDevices() async {
    deviceCalls++;
    if (deviceError) throw StateError('offline');
    return pendingDevices == null ? devices : await pendingDevices!.future;
  }

  @override
  Future<List<MobileTaskSummary>> loadTasks({int limit = 50}) async => [];
  @override
  Future<List<ChatMessage>> loadInitialMessages(
          ConversationItem conversation) async =>
      [];
  @override
  Future<MobileMeData> loadMe() async => MobileMeData.adminFallback();
  @override
  Future<List<AiEmployeeProfile>> loadAiEmployees() async => [];
  @override
  Future<List<AiCirclePost>> loadAiCirclePosts() async => [];
}

class _NavApi extends MobileApiClient {
  _NavApi(this.kind, {this.verified = false}) : super(sessionStore: MemoryMobileSessionStore(
      MobileSessionData.empty.copyWith(accountKind: kind, accessToken: 'test')));
  @override
  Future<Map<String, Object?>> adminWorkspaceRead(String path, {
    required int expectedGeneration, required String expectedBase, Map<String, String> query = const {},
  }) async {
    if (kind != 'admin') { return super.adminWorkspaceRead(path,
        expectedGeneration: expectedGeneration, expectedBase: expectedBase); }
    if (path.endsWith('/market/users')) return {'users':[{'id':9,'username':'测试用户','is_admin':false}]};
    if (path.endsWith('/users/9/mods')) {
      grantReads++;
      return {'mod_ids':[if (granted) 'test-mod'], 'user_id':9,'is_enterprise':true};
    }
    if (path.endsWith('/assignable-mods')) return {'mods':[{'id':'test-mod','name':'测试模块'}]};
    if (path.endsWith('/admin/catalog')) return {'items':[{'id':7,'name':'商品甲','is_public':true}]};
    if (path == 'api/ops/autonomy/work-orders') {
      return {'items': [{'wo_id':'WO-1','can_decide':false}, {'wo_id':'WO-2','can_decide':true}]};
    }
    final spec = platformReads.values.firstWhere((spec) => 'api/${spec.$1}' == path);
    return {spec.$2: []};
  }
  int grantReads = 0;
  bool granted = false;
  @override
  Future<void> setPlatformPermission(int id,String field,bool enable,int generation,String base,{String? module}) async {
    decisions.add('$id:$field:$module:$enable');
    if (module != null) granted = enable;
  }
  @override
  Future<void> reviewProduct(int id,String action,String note,int generation,String base) async {
    decisions.add('$id:$action:$note');
  }
  final decisions = <String>[];
  @override
  Future<void> decidePlatformOrder(String id, String decision, String note, {
    required int expectedGeneration, required String expectedBase,
  }) async {
    decisions.add('$id:$decision');
  }

  final String kind;
  final bool verified;
  int catalogCalls = 0;

  @override
  Future<Map<String, Object?>> getJson(String path, {Map<String,String> query = const {}}) async {
    if (path == XcagiMobileEndpoints.navMenu) {
      return {'success': true, 'data': {'account_kind': 'enterprise',
        if (verified) 'native_modules': [],
        'items': [
          {'source': 'core', 'key': 'settings'},
          if (!verified) for (var i=0;i<62;i++) {'source':'mod','key':'seed-$i','mod_id':'seed-$i'}
        ]}};
    }
    expect(path, XcagiMobileEndpoints.marketCatalog);
    catalogCalls++;
    return {'success': true, 'data': {'items': [
      {'id':'signed','is_installed':true},
      {'id':'seed','is_installed':false}
    ]}};
  }
}
