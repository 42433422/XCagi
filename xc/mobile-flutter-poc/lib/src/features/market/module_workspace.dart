import 'package:flutter/material.dart';
import '../../data/mobile_repository.dart';
import '../../policy/mobile_error_policy.dart';
import '../../policy/mobile_runtime_policy.dart';
import '../../theme/app_theme.dart';
import '../workspace/native_workspace_session.dart';

bool installedModule(MarketCapability item) =>
    item.payload['is_installed'] == true && RegExp(r'^[a-zA-Z0-9_-]+$').hasMatch(item.id);
void openModule(BuildContext context, MobileRepository repo, MarketCapability item) {
  if (!installedModule(item) ||
      MobileConversationRuntimePolicy.isAdminAccountKind(repo.client.authenticatedAccountKind)) {
    return;
  }
  Navigator.push(context, MaterialPageRoute(builder: (_) => ModuleWorkspace(repo, item)));
}

const _labels = {
  'kpis': '销售指标',
  'trend': '每日趋势',
  'breakdown': '收款分布',
  'payment_state': '收款状态',
  'order_amount': '订单金额',
  'order_count': '订单数',
  'paid_amount': '已收金额',
  'date': '日期',
  'order_no': '订单号',
  'customer_name': '客户名称',
  'total_revenue': '总收入',
  'total_cost': '总成本',
  'gross_profit': '毛利润',
  'gross_margin_pct': '毛利率 (%)',
  'total_payable': '应付总额',
  'manual_receipt': '手工收款',
  'manual_payment': '手工付款',
  'manual_currency': '结算币种',
  'manual_by_currency': '分币种收支',
  'period': '统计区间',
  'start': '开始日期',
  'end': '结束日期',
  'open_opportunities': '跟进中商机',
  'won_opportunities': '已成交商机',
  'due_followups': '待跟进',
  'departed': '已离职',
  'month': '月份',
  'target': '月度目标',
  'forecast': '预测金额',
  'gap': '目标差额',
  'months': '目标与预测',
  'code': '编号',
  'manager': '负责人',
  'stage': '阶段',
  'due_on': '截止日',
  'employee_name': '员工姓名',
  'department': '部门',
  'position': '岗位',
  'phone': '电话',
  'email': '邮箱',
  'description': '说明',
  'quantity': '数量',
  'note': '备注',
  'priority': '优先级',
  'content': '内容',
  'remark': '备注',
  'business_type': '业务类型',
  'flow_name': '流程名称',
  'warehouse_name': '仓库名称',
  'product_name': '商品名称',
  'supplier_name': '供应商名称',
  'batch_no': '批次号',
  'lot_size': '批量',
  'sample_size': '抽样数',
  'ticket_no': '工单号',
  'waybill_no': '运单号',
  'version': '版本',
  'reason': '原因',
  'opportunity_name': '商机名称',
  'owner': '负责人',
  'receipt': '收款',
  'payment': '付款',
  'orders': '订单',
  'boms': '物料清单',
  'warehouses': '仓库',
  'waybills': '运单',
  'workspace': '项目进度',
  'dashboard': '财务概览',
  'receivables': '应收款',
  'payables': '应付款',
  'transactions': '收支明细',
  'summary': '概览',
  'sources': '来源单据',
  'tasks': '作业任务',
  'stock': '库存',
  'tickets': '售后工单',
  'customers': '客户',
  'opportunities': '销售机会',
  'report': '销售分析',
  'plan': '补货计划',
  'suppliers': '供应商',
  'departments': '部门',
  'schedules': '排班',
  'employees': '员工',
  'records': '考勤记录',
  'inspections': '质检记录',
  'flows': '审批流程',
  'requests': '我的申请',
  'status': '状态',
  'total': '总数',
  'items': '明细',
  'data': '数据',
  'rows': '记录',
  'count': '数量',
  'amount': '金额',
  'name': '名称',
  'page': '当前页',
  'platforms': '支持平台',
  'desktop_capability': '桌面能力',
  'projects': '项目',
  'currency': '币种',
  'start_date': '起始日期',
  'end_date': '结束日期',
  'leads': '线索',
  'contacts': '联系人',
  'followups': '跟进',
  'products': '商品',
  'paid': '已付',
  'unpaid': '未付',
  'pending': '待处理',
  'active': '在职',
  'completed': '已完成',
  'open': '进行中',
  'overdue': '逾期',
  'today': '今天',
  'id': '编号',
  'title': '标题',
  'created_at': '创建时间',
  'updated_at': '更新时间'
};
List<String> moduleQueries(Map data, String id) => {
      for (final tool in data['ai_tools'] as List? ?? [])
        if (tool['tool_id'] == 'mod__$id')
          for (final action in tool['actions'] as List? ?? [])
            if (action['read_only'] == true &&
                RegExp(r'^query_[a-z][a-z0-9_]*$').hasMatch(action['action'].toString()))
              action['action'].toString().substring(6)
    }.toList();

// The module's own business response narrows the general tool catalog.
bool moduleTabVisible(String id, String tab, Map grants) => switch ((id, tab)) {
  ('xcagi-scm', 'warehouses' || 'suppliers') => grants['can_create'] == true,
  ('xcagi-bi', 'orders') => grants['can_drilldown'] == true,
  _ => true,
};

class ModuleWorkspace extends StatefulWidget {
  const ModuleWorkspace(this.repo, this.item, {super.key});
  final MobileRepository repo;
  final MarketCapability item;
  @override
  State<ModuleWorkspace> createState() => _ModuleWorkspaceState();
}

class _ModuleWorkspaceState extends State<ModuleWorkspace> {
  String get id => widget.item.id;
  late final session = NativeWorkspaceSession(widget.repo.client);
  final sections = <String, String>{};
  final grants = <String, bool>{};
  final cursors = [''];
  int page = 1, firstPageCount = 0;
  String section = '';
  late Future<Map> response;
  DateTime month = DateTime.now();
  String get period => month.toIso8601String().substring(0, 7);
  bool get monthly => id == 'xcagi-bi' || section == 'months';
  @override
  void initState() {
    super.initState();
    session.addListener(invalidate);
    response = load();
  }

  void invalidate() {
    if (mounted) {
      setState(() {
        sections.clear();
        response = Future.error(StateError('账号已切换，请重新打开'));
      });
    }
  }

  @override
  void dispose() {
    session.dispose();
    super.dispose();
  }

  Future<Map> read(String path, [Map<String, String> query = const {}]) async {
    final result = await session.api.workspaceRequest('api/mod/$id/$path',
        expectedGeneration: session.generation, expectedBase: session.base, activeModId: id, query: query);
    if (!session.active) throw StateError('账号已切换');
    if (result.isEmpty || result['success'] == false || result['error'] != null) {
      throw StateError((result['message'] ?? result['error'] ?? '查询失败').toString());
    }
    if (path == 'plan' || path == 'report') {
      if (mounted && section == path) {
        setState(() {
          for (final key in ['can_create', 'can_drilldown']) {
            grants[key] = result[key] == true;
          }
        });
      }
    }
    return result['data'] is Map ? result['data'] as Map : result;
  }

  Future<Map> load() async {
    await session.ready;
    if (sections.isEmpty) {
      // Discover capabilities as the signed-in actor. Only business requests carry the active module.
      final meta = await session.request('api/mods/$id', query: {'include_tools': 'true'});
      final data = meta['data'] as Map;
      if (data['id'] != id) throw StateError('模块标识不一致');
      final queries = moduleQueries(data, id);
      final menu = <String, String>{};
      for (final key in queries) {
        if (key == 'workspace' && id == 'xcagi-pms') {
          final contract = await read(key);
          for (final entity in contract['entities']) {
            final name = entity['id'] as String;
            if (RegExp(r'^[a-z_]+$').hasMatch(name)) menu['workspace/$name'] = entity['label'];
          }
        } else {
          menu[key] = _labels[key] ?? key;
        }
      }
      if (id == 'xcagi-crm' && menu.containsKey('summary')) {
        for (final k in ['customers', 'contacts', 'leads', 'opportunities', 'followups']) {
          menu[k] = _labels[k]!;
        }
      }
      if (id == 'xcagi-crm-sales-planning' && menu.containsKey('opportunities')) {
        menu['months'] = _labels['months']!;
      }
      if (!mounted || !session.active) return {};
      if (menu.isEmpty) throw StateError('当前账号没有可用的查询权限');
      const preferred = ['months', 'summary', 'report', 'tickets', 'orders', 'departments'];
      section = preferred.firstWhere(menu.containsKey, orElse: () => menu.keys.first);
      setState(() {
        sections[section] = menu[section]!;
        sections.addAll(menu);
      });
    }
    return read(section == 'months' ? 'months/$period' : section, {
      if (id == 'xcagi-bi') ...{
        'start_date': '$period-01',
        'end_date': DateTime(month.year, month.month + 1, 0).toIso8601String().substring(0, 10)
      },
      if (page > 1 && cursors.length == 1) 'page': '$page',
      if (cursors.length > 1) 'after': cursors.last
    });
  }

  void reload({String? tab, int? move, String? cursor}) {
    if (!session.active) return;
    setState(() {
      if (tab != null) {
        section = tab;
        page = 1;
        cursors.length = 1;
      }
      if (move != null) {
        page += move;
        if (cursor != null) cursors.add(cursor);
        if (move < 0 && cursors.length > 1) cursors.removeLast();
      }
      response = load();
    });
  }

  @override
  Widget build(BuildContext context) {
    final c = AppTheme.colors(context);
    final tabs = sections.keys.where((s) => moduleTabVisible(id, s, grants));
    return Scaffold(
        backgroundColor: c.page,
        appBar: AppBar(
            title: Text(widget.item.title),
            actions: [IconButton(tooltip: '刷新', onPressed: reload, icon: const Icon(Icons.refresh))]),
        body: SafeArea(
            child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
          if (tabs.length > 1)
            SingleChildScrollView(
                scrollDirection: Axis.horizontal,
                padding: const EdgeInsets.symmetric(horizontal: 16),
                child: Row(children: [
                  for (final s in tabs)
                    Padding(
                        padding: const EdgeInsets.only(right: 8),
                        child: ChoiceChip(
                            showCheckmark: false,
                            selectedColor: AppTheme.brand,
                            labelStyle: TextStyle(color: s == section ? Colors.white : c.textPrimary),
                            label: Text(sections[s]!),
                            selected: s == section,
                            onSelected: (_) => reload(tab: s)))
                ])),
          if (monthly)
            Row(mainAxisAlignment: MainAxisAlignment.center, children: [
              for (final n in [-1, 0, 1])
                if (n == 0)
                  Text('${month.year}年${month.month}月')
                else
                  IconButton(
                      onPressed: () {
                        month = DateTime(month.year, month.month + n);
                        reload(tab: section);
                      },
                      icon: Icon(n < 0 ? Icons.chevron_left : Icons.chevron_right))
            ]),
          Expanded(
              child: FutureBuilder<Map>(
                  future: response,
                  builder: (context, snap) {
                    if (snap.connectionState != ConnectionState.done) {
                      return const Center(child: CircularProgressIndicator());
                    }
                    if (snap.hasError) {
                      return Center(
                          child: Column(mainAxisSize: MainAxisSize.min, children: [
                        Text(mobileErrorText(snap.error!)),
                        if (session.active) TextButton(onPressed: reload, child: const Text('重试'))
                      ]));
                    }
                    final model = snap.data!;
                    final rows = model['items'] ?? model['data'] ?? model['records'] ?? model['rows'];
                    if (page == 1 && rows is List) firstPageCount = rows.length;
                    final pagination = model['pagination'];
                    final total = model['total'] is int
                        ? model['total']
                        : pagination is Map ? pagination['total'] : null;
                    final pageSize = pagination is Map && pagination['page_size'] is int &&
                            pagination['page_size'] > 0
                        ? pagination['page_size'] as int
                        : firstPageCount;
                    final after = model['next_after'] as String?;
                    final next = after != null ||
                        rows is List &&
                            rows.isNotEmpty &&
                            total is int &&
                            pageSize > 0 && page * pageSize < total;
                    return ListView(padding: const EdgeInsets.all(16), children: [
                      Row(children: [
                        Expanded(
                            child: Text(id == 'xcagi-long-recorder' ? '录制能力' : sections[section]!,
                                style: Theme.of(context).textTheme.titleLarge)),
                        if (total is int) Text('共 $total 条')
                      ]),
                      const SizedBox(height: 12),
                      if (id == 'xcagi-scm' && grants['can_create'] == false)
                        const Text('当前可查看补货计划。选择供应商和仓库需采购单创建及查看权限。'),
                      if (id == 'xcagi-long-recorder') const Text('请在 Windows 或 macOS 客户端开始录屏。'),
                      ...fields(model),
                      if (page > 1 || next)
                        Row(mainAxisAlignment: MainAxisAlignment.spaceBetween, children: [
                          TextButton(
                              onPressed: page > 1 ? () => reload(move: -1) : null, child: const Text('上一页')),
                          Text('第 $page 页'),
                          TextButton(
                              onPressed: next ? () => reload(move: 1, cursor: after) : null,
                              child: const Text('下一页'))
                        ])
                    ]);
                  }))
        ])));
  }

  Iterable<Widget> fields(Map map) sync* {
    final c = AppTheme.colors(context);
    final metrics = <Widget>[], groups = <Widget>[];
    for (final e in map.entries) {
      final k = e.key.toString(), v = e.value;
      if ({'success', 'permissions', 'mod_id', 'page_size', 'per_page', 'next_after', 'total', 'page'}
              .contains(k) ||
          k.startsWith('can_')) {
        continue;
      }
      final name = _labels[k] ?? k;
      if (v is Map || v is List) {
        if (v.isEmpty) {
          groups.add(Card(
              color: c.surface,
              child: Padding(
                  padding: const EdgeInsets.all(24),
                  child: Column(children: [
                    Icon(Icons.inbox_outlined, color: c.textSecondary),
                    const SizedBox(height: 8),
                    Text(['items', 'data', 'records', 'rows'].contains(k) ? '暂无记录' : '$name · 暂无记录')
                  ]))));
          continue;
        }
        if (!['items', 'data', 'records', 'rows'].contains(k)) {
          groups.add(Padding(
              padding: const EdgeInsets.symmetric(vertical: 12),
              child: Text(name, style: Theme.of(context).textTheme.titleMedium)));
        }
        if (v is Map) {
          groups.addAll(fields(v));
          continue;
        }
        for (final row in v) {
          final title = row is Map
              ? (row['name'] ??
                      row['title'] ??
                      row['date'] ??
                      row['code'] ??
                      row['order_no'] ??
                      row['flow_name'] ??
                      row.values.firstOrNull ??
                      name)
                  .toString()
              : '';
          groups.add(row is Map
              ? Card(
                  color: c.surface,
                  child: ExpansionTile(
                      title: Text(title),
                      subtitle: row['order_amount'] == null ? null : Text('订单金额  ${row["order_amount"]}'),
                      children: fields(row).toList()))
              : ListTile(title: Text({'win32': 'Windows', 'darwin': 'macOS'}[row] ?? row.toString())));
        }
      } else {
        final value = v == null
            ? '—'
            : v is bool
                ? (v ? '是' : '否')
                : v == 'screenRecorder'
                    ? '长录屏'
                    : v.toString();
        metrics.add(Padding(
            padding: const EdgeInsets.all(14),
            child: Row(children: [
              Expanded(child: Text(name, style: TextStyle(color: c.textSecondary))),
              Flexible(
                  child: Text(value,
                      textAlign: TextAlign.end, style: const TextStyle(fontWeight: FontWeight.w600)))
            ])));
      }
    }
    if (metrics.isNotEmpty) yield Card(color: c.surface, child: Column(children: metrics));
    yield* groups;
  }
}
