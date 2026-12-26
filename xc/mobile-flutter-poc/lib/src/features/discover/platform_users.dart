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
    final result = await session.api.workspaceRequest('api/xcmax/admin/market/users',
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
