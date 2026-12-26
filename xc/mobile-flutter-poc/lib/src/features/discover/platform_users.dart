import 'package:flutter/material.dart';
import '../../data/mobile_repository.dart';
import '../../policy/mobile_error_policy.dart';
import '../workspace/native_workspace_session.dart';

class PlatformUsers extends StatefulWidget {
  const PlatformUsers(this.repository, {super.key});
  final MobileRepository repository;
  @override
  State<PlatformUsers> createState() => _PlatformUsersState();
}

class _PlatformUsersState extends State<PlatformUsers> {
  late final session = NativeWorkspaceSession(widget.repository.client)..addListener(_invalidate);
  int offset = 0;
  late Future<List> users = _read();

  void _invalidate() {
    if (mounted) Navigator.of(context).maybePop();
  }

  Future<List> _read() async {
    await session.ready;
    final result = await session.api.adminWorkspaceRead('api/xcmax/admin/market/users',
        expectedBase: session.base,
        expectedGeneration: session.generation,
        query: {'limit': '50', 'offset': '$offset'});
    final data = result['data'];
    final rows = result['users'] ?? (data is Map ? data['users'] : null);
    if (!session.active || result['success'] == false || rows is! List) {
      throw StateError('用户目录不可用');
    }
    return rows;
  }

  void _page(int delta) => setState(() {
        offset += delta;
        users = _read();
      });

  @override
  void dispose() {
    session.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => Scaffold(
      appBar: AppBar(
          title: const Text('用户管理'),
          actions: [IconButton(onPressed: () => _page(0), icon: const Icon(Icons.refresh), tooltip: '刷新')]),
      body: SafeArea(
          child: FutureBuilder<List>(
              future: users,
              builder: (context, state) {
                if (state.connectionState != ConnectionState.done) {
                  return const Center(child: CircularProgressIndicator());
                }
                if (state.hasError) return Center(child: Text(mobileErrorText(state.error)));
                final rows = state.requireData;
                return ListView(children: [
                  if (rows.isEmpty) const ListTile(title: Text('暂无更多用户')),
                  for (final row in rows)
                    ListTile(
                        onTap: row['id'] is! int ? null : () async {
                          await Navigator.of(context).push(MaterialPageRoute(builder: (_) =>
                              _UserAccess(widget.repository, Map<String, Object?>.from(row))));
                          if (mounted && session.active) _page(0);
                        },
                        leading: const Icon(Icons.person_outline),
                        title: Text(row['username']?.toString() ?? '—'),
                        trailing: Text(row['is_admin'] == true
                            ? '管理员'
                            : row['is_enterprise'] == true
                                ? '企业'
                                : '用户')),
                  if (offset > 0 || rows.length == 50)
                    Row(mainAxisAlignment: MainAxisAlignment.spaceAround, children: [
                      TextButton(onPressed: offset > 0 ? () => _page(-50) : null, child: const Text('上一页')),
                      TextButton(
                          onPressed: rows.length == 50 ? () => _page(50) : null, child: const Text('下一页'))
                    ])
                ]);
              })));
}

class _UserAccess extends StatefulWidget {
  const _UserAccess(this.repository, this.user);
  final MobileRepository repository;
  final Map<String, Object?> user;
  @override
  State<_UserAccess> createState() => _UserAccessState();
}

class _UserAccessState extends State<_UserAccess> {
  late final session = NativeWorkspaceSession(widget.repository.client)..addListener(_close);
  int get id => widget.user['id'] as int;
  bool busy = false;
  String search = '';
  late Future<Map<String,String>> modules = _load();
  Set<String> granted = {};
  void _close() {
    if (mounted) Navigator.of(context).maybePop();
  }

  @override
  void dispose() {
    session.dispose();
    super.dispose();
  }

  Future<Map> _read(String path) async {
    final result = await session.api.adminWorkspaceRead('api/xcmax/admin/market/$path',
        expectedBase: session.base, expectedGeneration: session.generation);
    if (!session.active) throw StateError('账号已切换');
    return result['data'] is Map ? result['data'] as Map : result;
  }

  Future<Set<String>> _grants() async {
    final record = await _read('users/$id/mods');
    if (record['user_id'] != id || record['mod_ids'] is! List) throw StateError('用户授权读取失败');
    widget.user['is_enterprise'] = record['is_enterprise'];
    return (record['mod_ids'] as List).cast<String>().toSet();
  }

  Future<Map<String,String>> _load() async {
    await session.ready;
    granted = await _grants();
    final options = await _read('assignable-mods');
    return {
      for (final key in granted) key: key,
      for (final row in options['mods'] as List)
        if (row['id'] is String) row['id'] as String: (row['name'] ?? row['id']).toString(),
    };
  }

  Future<void> _set(String field, String name, bool enable, {String? module}) async {
    if (busy || !session.active) return;
    setState(() => busy = true);
    try {
      final accept = await showDialog<bool>(context: context, builder: (ctx) => AlertDialog(
        title: Text(enable ? '确认授予权限？' : '确认撤销权限？'),
        content: Text('${widget.user['username']} · #$id\n$name${module == null ? "" : "\n$module"}'
            '${field == "enterprise" && !enable ? "\n关闭后账号会变为待选套餐状态。" : ""}'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('取消')),
          FilledButton(onPressed: () => Navigator.pop(ctx, true), child: const Text('确认')),
        ],
      ));
      if (accept != true || !mounted || !session.active) return;
      await session.api.setPlatformPermission(id, field, enable, session.generation, session.base, module: module);
      if (!mounted || !session.active) return;
      if (module != null || field == 'enterprise') {
        granted = await _grants();
        if ((module != null ? granted.contains(module) : widget.user['is_enterprise']) != enable) {
          throw StateError('最新权限与操作不一致，请刷新');
        }
      } else {
        widget.user['is_admin'] = enable;
      }
      if (mounted && session.active) {
        ScaffoldMessenger.of(context).showSnackBar(const SnackBar(content: Text('权限已更新')));
      }
    } catch (error) {
      if (mounted && session.active) {
        ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(mobileErrorText(error))));
      }
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  @override
  Widget build(BuildContext context) => Scaffold(
    appBar: AppBar(title: Text('${widget.user['username']} · 权限')),
    body: SafeArea(child: FutureBuilder<Map<String,String>>(future: modules, builder: (context, state) {
      if (state.connectionState != ConnectionState.done) return const Center(child: CircularProgressIndicator());
      if (state.hasError) { return ListTile(title: Text(mobileErrorText(state.error)),
        trailing: TextButton(onPressed: () => setState(() => modules = _load()), child: const Text('重试'))); }
      final items = state.requireData.entries.where((e) => '${e.key} ${e.value}'.toLowerCase().contains(search));
      return ListView(children: [
        for (final role in const {'enterprise':'企业账号','admin':'平台管理员'}.entries)
          SwitchListTile(title: Text(role.value), value: widget.user['is_${role.key}'] == true,
              onChanged: busy || widget.user['is_${role.key}'] is! bool ? null :
                  (v) => _set(role.key,role.value,v)),
        const Divider(),
        ListTile(title: Text('已授权 ${granted.length} 个模块'), subtitle: const Text('授权后仍需在企业端安装')),
        Padding(padding: const EdgeInsets.symmetric(horizontal:16), child: TextField(
          onChanged: (v) => setState(() => search = v.trim().toLowerCase()),
          decoration: const InputDecoration(prefixIcon: Icon(Icons.search), hintText:'搜索模块'))),
        for (final entry in items)
          SwitchListTile(title: Text(entry.value), subtitle: Text(entry.key),
            value: granted.contains(entry.key),
            onChanged: busy ? null : (v) => _set('mods',entry.value,v,module:entry.key)),
      ]);
    })),
  );
}
