import 'package:flutter/material.dart';

import '../../data/mobile_repository.dart';
import '../../policy/mobile_error_policy.dart';
import '../../policy/mobile_runtime_policy.dart';
import '../devtools/timeline_screen.dart';
import '../workspace/native_workspace_session.dart';

// Only fixed read contracts are callable. Never use a server menu path as an API.
const platformReads = {
  'market-overview': ('xcmax/market-proxy/admin/catalog', 'items'),
  'founder-autonomy': ('xcmax/ops/founder-autonomy', 'dimensions'),
  'server-functions': ('xcmax/admin/daily-digests', 'records'),
  'customer-service-tickets': ('xcmax/admin/customer-service/tickets', 'items'),
  'approval-hub': ('ops/autonomy/work-orders', 'items'),
  'employee-autonomy': ('xcmax/market-proxy/admin/employee-autonomy/suggestions', 'items'),
  'duty-roster-graph': ('mobile/v1/admin/employees', 'items'),
  'tools': ('tools', 'tools'),
  'persy-knowledge': ('knowledge/v1/datasets', 'datasets'),
  'delivery-center': ('xcmax/admin/customer-deliveries/standard', 'items'),
  'xcmax-admin': ('mobile/v1/admin/home', 'employees'),
};

typedef PlatformRecord = Map<String, Object?>;

List<PlatformRecord> platformRows(String page, PlatformRecord response) {
  if (response['success'] == false || response['ok'] == false) {
    throw StateError('读取失败，请检查当前账号权限');
  }
  final payload = response['data'] ?? response;
  final field = platformReads[page]!.$2;
  final records = payload is Map ? payload[field] : payload;
  if (page == 'persy-knowledge' && records is Map) {
    return [for (final entry in records.entries)
      if (entry.value is Map) {'dataset_id': entry.key, ...Map<String,Object?>.from(entry.value)}];
  }
  if (records is! List) throw StateError('未收到有效的业务记录');
  return records.map((row) {
    if (row is String) return <String, Object?>{'name': row};
    if (row is! Map) throw StateError('记录格式错误');
    return Map<String, Object?>.from(row);
  }).toList();
}

Map<String,String> productActions(PlatformRecord row) {
  final state = row['compliance_status'];
  if (state == 'reviewing' || state == 'under_review') return const {'approve':'通过并上架','delist':'下架'};
  if (state == 'delisted' || row['is_public'] != true) return const {'restore':'恢复上架'};
  if (state == 'restricted') return const {'approve':'解除限制','delist':'下架'};
  return const {'restrict':'限制','delist':'下架'};
}

class PlatformPanel extends StatefulWidget {
  const PlatformPanel(this.repository, this.page, this.title, this.icon, {super.key});
  final MobileRepository repository;
  final String page, title;
  final IconData icon;
  @override
  State<PlatformPanel> createState() => _PlatformPanelState();
}

class _PlatformPanelState extends State<PlatformPanel> {
  late final session = NativeWorkspaceSession(widget.repository.client)..addListener(_invalidate);
  late Future<List<PlatformRecord>> result = _load();
  String filter = '';
  Map<String,String> metrics = {};
  int offset = 0;
  bool get paged => const {'market-overview', 'customer-service-tickets'}.contains(widget.page);

  void _invalidate() {
    if (mounted) Navigator.of(context).maybePop();
  }

  @override
  void dispose() {
    session.dispose();
    super.dispose();
  }

  Future<List<PlatformRecord>> _load() async {
    await session.ready;
    final kind = (await session.api.loadSession()).accountKind;
    if (!session.active || !MobileConversationRuntimePolicy.isAdminAccountKind(kind)) {
      throw StateError('需要平台管理员权限');
    }
    final page = widget.page;
    if (const {'desktop-runtime', 'live-studio', 'data-sources'}.contains(page)) {
      return [for (final d in await widget.repository.loadDesktopDevices())
        {'title': d.label, 'status': d.online ? '在线' : '离线', 'description': d.platform, 'updated_at': d.lastSeenAt}];
    }
    if (page == 'workflow-visualization' || page == 'chat-debug') {
      return [for (final task in await widget.repository.loadTasks(limit: 100))
        {'title': task.title, 'status': task.status, 'task_id': task.taskId, 'updated_at': task.updatedAt,
         'progress': task.progressPercent, 'description': task.executionTarget,
         'assignments':task.employeeAssignments,'execution_status':task.executionStatus,
         'approval_status':task.approvalStatus,'delivery_status':task.deliveryStatus}];
    }
    final api = platformReads[page]!.$1;
    final response = await session.api.adminWorkspaceRead('api/$api',
        expectedBase: session.base, expectedGeneration: session.generation,
        query: {
          if (paged) ...{'limit': '50', 'offset': '$offset'},
          if (page == 'persy-knowledge') 'include_documents': 'false',
          if (page == 'server-functions') 'limit': '30',
        });
    if (!session.active) throw StateError('账号已切换');
    final payload = response['data'] ?? response;
    if (payload is Map) {
      const names = {'employee_count':'平台员工','market_profile_count':'市场档案','feature_count':'服务功能',
        'market_connected':'市场连接','total':'记录总数','overall_progress':'总体进度','dataset_count':'知识库',
        'document_count':'文档总数','chunk_count':'分段总数','count':'记录总数'};
      metrics = {for (final entry in names.entries) if (payload[entry.key] != null)
        entry.value: payload[entry.key] is bool ? (payload[entry.key] ? '已连接':'未连接') :
          '${payload[entry.key]}${entry.key == "overall_progress" ? "%" : ""}'};
    }
    return platformRows(page, response);
  }

  void reload([int delta = 0]) => setState(() {
    offset += delta;
    result = _load();
  });

  static const fields = {
    'wo_id':'工单号','title':'标题','name':'名称','display_name':'显示名称','label':'名称','employee_name':'员工',
    'subject':'主题','customer_name':'客户','delivery_no':'交付编号','ticket_no':'工单编号',
    'digest_date':'日期','date':'日期','dataset_id':'知识库','tool_name':'工具名称','summary':'摘要','id':'编号',
    'status_label':'状态说明','status':'状态','state':'状态','compliance_status':'审核状态','progress':'进度',
    'type':'类型','category':'分类','priority':'优先级','version':'版本','account_name':'账号',
    'day':'日期','body_text':'摘要正文','source_employee_id':'发起员工','risk_level':'风险等级','detail':'详情','description':'说明','content':'内容','message':'消息','reason':'原因',
    'install_count':'安装次数','chunk_count':'分段数','document_count':'文档数','created_at':'创建时间','updated_at':'更新时间',
  };

  bool busy = false;
  static const actions = {'approved':'通过', 'held':'暂缓', 'rejected':'拒绝'};

  Future<void> _decide(String id, String decision, {PlatformRecord? product}) async {
    final label = product == null ? actions[decision]! : productActions(product)[decision]!;
    final subject = product == null ? '工单' : '商品';
    if (busy || !session.active) return;
    setState(() => busy = true);
    String note = '';
    try {
      final confirmed = await showDialog<bool>(context: context, builder: (ctx) => AlertDialog(
        title: Text('确认$label$subject？'),
        content: Column(mainAxisSize: MainAxisSize.min, children: [
          Text(product == null ? id : '${product['name']} · #$id'),
          if (const {'rejected','held','restrict','delist'}.contains(decision))
            TextField(onChanged: (v) => note = v.trim(), decoration: InputDecoration(labelText: decision == 'delist' ? '下架原因（至少 4 个字）' : '说明（选填）')),
        ]),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('取消')),
          FilledButton(onPressed: () => Navigator.pop(ctx, true), child: Text(label)),
        ],
      ));
      if (!mounted || !session.active || confirmed != true) return;
      if (product == null) {
        await session.api.decidePlatformOrder(id, decision, note,
            expectedBase: session.base, expectedGeneration: session.generation);
      } else {
        if (decision == 'delist' && note.runes.length < 4) {
          ScaffoldMessenger.of(context).showSnackBar(const SnackBar(content: Text('下架原因至少 4 个字')));
          return;
        }
        await session.api.reviewProduct(int.parse(id), decision, note, session.generation, session.base);
      }
      if (mounted && session.active) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text('$subject $id 已$label')));
        reload();
      }
    } catch (e) {
      if (mounted && session.active) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(mobileErrorText(e))));
      }
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  Widget _card(PlatformRecord row, int index) {
    final values = {for (final k in fields.keys)
      if (row[k] != null && row[k] is! Map && row[k] is! List && row[k].toString().trim().isNotEmpty)
        k: row[k].toString().trim()};
    final title = values.isEmpty ? '第 ${offset + index + 1} 条记录' : values.values.first;
    const labels = {'approved':'已通过','draft':'草稿','pending':'待处理','completed':'已完成','running':'执行中','failed':'失败','rejected':'已拒绝','held':'暂缓','active':'启用','disabled':'停用'};
    for (final key in ['status','compliance_status']) {
      if (values.containsKey(key)) values[key] = labels[values[key]] ?? values[key]!;
    }
    final summary = [for (final key in ['status_label','compliance_status','status','progress','category','version','day','updated_at','description','document_count'])
      if (values.containsKey(key)) key == 'progress' ? '${values[key]}%' : key == 'document_count' ? '${values[key]} 份文档' : values[key]].take(2).join(' · ');
    final task = row['task_id'];
    final assignments = row['assignments'];
    final progress = row['progress'];
    return Card(elevation: 0, margin: const EdgeInsets.only(bottom: 9), clipBehavior: Clip.antiAlias, child: ExpansionTile(
      leading: Icon(widget.icon, color: Theme.of(context).colorScheme.primary),
      title: Text(title, maxLines: 2, overflow: TextOverflow.ellipsis),
      subtitle: summary.isEmpty ? null : Text(summary, maxLines: 2, overflow: TextOverflow.ellipsis),
      children: [
        if (progress is num) LinearProgressIndicator(value: (progress / 100).clamp(0.0, 1.0)),
        if (task is String && widget.page == 'workflow-visualization') ...[
          for (final stage in const {'approval_status':'审批','execution_status':'执行','delivery_status':'交付'}.entries)
            ListTile(leading: const Icon(Icons.arrow_downward), title: Text(stage.value),
                trailing: Text(labels[row[stage.key]] ?? row[stage.key]?.toString() ?? '—')),
          if (assignments is Map)
            for (final entry in assignments.entries)
              ListTile(leading: const Icon(Icons.person_outline), title: Text(entry.key.toString()),
                  subtitle: Text((entry.value as List).join(' → '))),
        ],
        if (task is String && task.isNotEmpty)
          ListTile(title: const Text('查看执行时间线'), trailing: const Icon(Icons.chevron_right),
            onTap: () => Navigator.of(context).push(MaterialPageRoute(builder: (_) =>
              TimelineScreen(repository: widget.repository, taskId: task, toolLabel: title)))),
        if (widget.page == 'approval-hub' && row['can_decide'] == true && row['wo_id'] is String)
          Wrap(children: [for (final action in actions.entries)
            TextButton(onPressed: busy ? null : () => _decide(row['wo_id'] as String, action.key),
              child: Text(action.value))]),
        if (widget.page == 'market-overview' && row['id'] is int)
          Wrap(children: [for (final action in productActions(row).entries)
            TextButton(onPressed: busy ? null : () => _decide('${row['id']}', action.key, product: row),
              child: Text(action.value))]),
        for (final entry in values.entries)
          ListTile(title: Text(fields[entry.key]!), subtitle: SelectableText(entry.value)),
      ],
    ));
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(title: Text(widget.title), actions: [
      IconButton(onPressed: reload, icon: const Icon(Icons.refresh), tooltip: '刷新'),
    ]),
    body: SafeArea(child: FutureBuilder<List<PlatformRecord>>(future: result, builder: (context, snapshot) {
      if (snapshot.connectionState != ConnectionState.done) return const Center(child: CircularProgressIndicator());
      if (snapshot.hasError) { return Center(child: ListTile(title: Text(mobileErrorText(snapshot.error)),
          trailing: TextButton(onPressed: reload, child: const Text('重试')))); }
      final all = snapshot.requireData;
      final rows = all.where((row) => fields.keys.any((k) =>
          (row[k]?.toString() ?? '').toLowerCase().contains(filter))).toList();
      return ListView(padding: const EdgeInsets.all(14), children: [
        if (widget.page == 'data-sources') const ListTile(title: Text('客来来接待绑定'), subtitle: Text('仅限在已绑定的电脑上查看和管理接待账号。以下为已连接设备。')),
        if (widget.page == 'live-studio') const ListTile(title: Text('直播设备'), subtitle: Text('开播和导播需要在电脑端操作')),
        if (metrics.isNotEmpty) Wrap(spacing: 8, children: [
          for (final m in metrics.entries) Chip(label: Text('${m.key}  ${m.value}')),
        ]),
        if (widget.page == 'chat-debug') const _DebugComparison(),
        if (widget.page == 'xcmax-admin') const ListTile(title: Text('平台员工')),
        if (widget.page == 'chat-debug' || widget.page == 'workflow-visualization')
          const ListTile(title: Text('最近执行记录'), subtitle: Text('展开任务查看执行时间线')),
        TextField(decoration: const InputDecoration(prefixIcon: Icon(Icons.search), hintText: '搜索本页'),
            onChanged: (v) => setState(() => filter = v.trim().toLowerCase())),
        const SizedBox(height: 12),
        if (rows.isEmpty) const ListTile(title: Text('暂无匹配记录')),
        if (widget.page == 'duty-roster-graph')
          for (final area in rows.map((r) => r['yuangon_area']).toSet())
            ExpansionTile(initiallyExpanded: true, title: Text(area?.toString() ?? '未分组'),
              leading: const Icon(Icons.account_tree_outlined),
              children: [for (final row in rows.where((r) => r['yuangon_area'] == area)) _card(row, rows.indexOf(row))])
        else for (int i = 0; i < rows.length; i++) _card(rows[i], i),
        if (paged && (offset > 0 || all.length == 50))
          Row(mainAxisAlignment: MainAxisAlignment.spaceBetween, children: [
            TextButton(onPressed: offset == 0 ? null : () => reload(-50), child: const Text('上一页')),
            TextButton(onPressed: all.length == 50 ? () => reload(50) : null, child: const Text('下一页')),
          ]),
      ]);
    })),
  );
}

// Desktop chat-debug/chatDebugSim.js is an offline comparison, never an executor.
class _DebugComparison extends StatefulWidget {
  const _DebugComparison();
  @override
  State<_DebugComparison> createState() => _DebugComparisonState();
}

class _DebugComparisonState extends State<_DebugComparison> {
  String input = '';
  @override
  Widget build(BuildContext context) {
    final printJob = RegExp('打印|打标签').hasMatch(input);
    final shipment = RegExp('生成|开单|发货单').hasMatch(input);
    final intent = shipment ? (printJob ? '开单并打印':'开单') : printJob ? '打印'
        : RegExp('查|价格|型号').hasMatch(input) ? '产品查询' : input.contains('客户') ? '客户查询' : '通用问答';
    return Card(child: Padding(padding: const EdgeInsets.all(16),child: Column(
      crossAxisAlignment: CrossAxisAlignment.start, children: [
        Text('对话模拟 · 不执行操作',style: Theme.of(context).textTheme.titleMedium),
        TextField(onChanged: (v) => setState(() => input = v.trim()),
          decoration: const InputDecoration(hintText:'输入测试消息，例如开单并打印')),
        if (input.isNotEmpty) ...[
          Chip(label: Text(intent)),
          ListTile(title: const Text('普通模式'), subtitle: Text(shipment && printJob ? '单步响应 → 建议分步执行' : '单步响应 → 可选自动动作')),
          ListTile(title: const Text('专业模式'), subtitle: Text(['意图识别', '任务规划', if (shipment) '生成发货单',
              if (printJob) ...['检查打印上下文','分发打印任务'], '汇总结果'].join(' → '))),
        ],
      ])));
  }
}
