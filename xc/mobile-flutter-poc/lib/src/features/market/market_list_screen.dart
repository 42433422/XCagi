import 'package:flutter/material.dart';

import '../../data/mobile_repository.dart';
import '../../data/mobile_repository_scope.dart';
import '../../policy/mobile_error_policy.dart';
import '../../theme/app_theme.dart';
import '../../widgets/app_avatar.dart';
import '../../policy/avatar_policy.dart';
import '../../widgets/we_ui.dart';

class MarketListScreen extends StatefulWidget {
  const MarketListScreen({super.key, this.repository});
  final MobileRepository? repository;

  @override
  State<MarketListScreen> createState() => _MarketListScreenState();
}

class _MarketListScreenState extends State<MarketListScreen> {
  late final MobileRepository repo;
  late final int generation;
  final search = TextEditingController();
  bool employees = false, installedOnly = false, loading = true;
  String error = '', working = '';
  List<MarketCapability> items = [];
  int request = 0;

  @override
  void initState() {
    super.initState();
    repo = MobileRepositoryScope.resolve(context, explicit: widget.repository);
    generation = repo.client.authGeneration;
    _load();
  }

  @override
  void dispose() {
    search.dispose();
    super.dispose();
  }

  Future<void> _load({MarketCapability? changed}) async {
    final id = ++request;
    setState(() {
      loading = true;
      error = '';
    });
    try {
      if (generation != repo.client.authGeneration) {
        throw const MobileRepositoryException('账号已切换，请重新打开市场');
      }
      final rows = await repo.loadMarketCapabilities(employees: employees);
      if (!mounted || request != id) return;
      items = rows;
      if (changed != null) {
        final found = rows.where((e) => e.id == changed.id).firstOrNull;
        final verified = found != null && _installed(found) != _installed(changed);
        _message(verified ? (_installed(changed) ? '已卸载' : '已安装') : '目录尚未确认变更，请刷新查看');
      }
    } catch (e) {
      if (mounted && request == id) error = mobileErrorText(e);
    } finally {
      if (mounted && request == id) setState(() => loading = false);
    }
  }

  bool _installed(MarketCapability item) => item.payload['is_installed'] == true;
  void _message(String text) => ScaffoldMessenger.of(context)
    ..hideCurrentSnackBar()
    ..showSnackBar(SnackBar(content: Text(text)));

  Future<void> _detail(MarketCapability item) async {
    final remove = _installed(item);
    final action = remove ? '卸载' : '安装';
    final accepted = await showModalBottomSheet<bool>(
        context: context,
        showDragHandle: true,
        useSafeArea: true,
        isScrollControlled: true,
        builder: (context) => SafeArea(
            child: SingleChildScrollView(
                padding: const EdgeInsets.fromLTRB(22, 0, 22, 24),
                child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
                  Text(item.title, style: Theme.of(context).textTheme.titleLarge),
                  const SizedBox(height: 8),
                  Text([employees ? 'AI 员工' : '业务模块', item.payload['author'], item.payload['version']]
                      .whereType<String>()
                      .where((s) => s.isNotEmpty)
                      .join(' · ')),
                  const SizedBox(height: 18),
                  Text(item.subtitle, style: const TextStyle(height: 1.6)),
                  if (remove)
                    const Padding(padding: EdgeInsets.only(top: 18), child: Text('卸载后，当前企业将无法继续使用此能力。')),
                  const SizedBox(height: 24),
                  FilledButton(
                      onPressed: () => Navigator.pop(context, true),
                      style: remove
                          ? FilledButton.styleFrom(backgroundColor: AppTheme.colors(context).danger)
                          : null,
                      child: Text('确认$action')),
                ]))));
    if (!mounted || accepted != true || working.isNotEmpty) return;
    if (generation != repo.client.authGeneration) {
      _message('账号已切换，请重新打开市场');
      return;
    }
    setState(() => working = item.id);
    try {
      await repo.changeMarketInstallation(item);
      if (mounted) await _load(changed: item);
    } catch (e) {
      if (mounted) _message(mobileErrorText(e));
    } finally {
      if (mounted) setState(() => working = '');
    }
  }

  @override
  Widget build(BuildContext context) {
    final c = AppTheme.colors(context);
    final query = search.text.trim().toLowerCase();
    final rows = items
        .where((i) =>
            (!installedOnly || _installed(i)) &&
            [i.title, i.subtitle, i.id, i.payload['mod_category_label'], i.payload['author']]
                .whereType<String>()
                .any((v) => v.toLowerCase().contains(query)))
        .toList();
    final busy = working.isNotEmpty;
    return Scaffold(
        backgroundColor: c.page,
        body: SafeArea(
            child: Column(children: [
          WeTopBar(title: 'AI 市场', showBack: Navigator.canPop(context), actions: [
            IconButton(
                onPressed: busy || loading ? null : _load,
                icon: const Icon(Icons.refresh_rounded),
                tooltip: '刷新')
          ]),
          Container(
              color: c.surface,
              padding: const EdgeInsets.fromLTRB(16, 6, 16, 16),
              child: Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
                SegmentedButton<bool>(
                    style: SegmentedButton.styleFrom(
                        selectedBackgroundColor: const Color(0xff204fa8),
                        selectedForegroundColor: Colors.white),
                    showSelectedIcon: false,
                    segments: const [
                      ButtonSegment(value: false, icon: Icon(Icons.widgets_outlined), label: Text('业务模块')),
                      ButtonSegment(
                          value: true, icon: Icon(Icons.people_outline_rounded), label: Text('AI 员工')),
                    ],
                    selected: {employees},
                    onSelectionChanged: busy
                        ? null
                        : (value) {
                            if (value.single == employees) return;
                            employees = value.single;
                            search.clear();
                            items = [];
                            installedOnly = false;
                            _load();
                          }),
                const SizedBox(height: 12),
                TextField(
                    controller: search,
                    onChanged: (_) => setState(() {}),
                    textInputAction: TextInputAction.search,
                    decoration: InputDecoration(
                        filled: true,
                        fillColor: c.page,
                        hintText: employees ? '搜索员工、岗位或能力' : '搜索模块、行业或能力',
                        prefixIcon: const Icon(Icons.search_rounded),
                        suffixIcon: query.isEmpty
                            ? null
                            : IconButton(
                                icon: const Icon(Icons.cancel_outlined),
                                onPressed: () => setState(search.clear)),
                        border: OutlineInputBorder(
                            borderRadius: BorderRadius.circular(14), borderSide: BorderSide.none)))
              ])),
          if (loading) const LinearProgressIndicator(minHeight: 2),
          if (error.isNotEmpty)
            Expanded(
                child: Center(
                    child: Padding(
                        padding: const EdgeInsets.all(24),
                        child: Column(mainAxisSize: MainAxisSize.min, children: [
                          Text(error),
                          TextButton(onPressed: _load, child: const Text('重新加载'))
                        ]))))
          else if (!loading || items.isNotEmpty) ...[
            Padding(
                padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 6),
                child: Row(children: [
                  Text('${rows.length} 个结果', style: TextStyle(color: c.textSecondary)),
                  const Spacer(),
                  FilterChip(
                      selected: installedOnly,
                      label: const Text('仅看已安装'),
                      onSelected: (v) => setState(() => installedOnly = v))
                ])),
            Expanded(
                child: RefreshIndicator(
                    onRefresh: busy ? () async {} : _load,
                    child: ListView.separated(
                        key: ValueKey((employees, installedOnly, query)),
                        keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
                        physics: const AlwaysScrollableScrollPhysics(),
                        padding: const EdgeInsets.fromLTRB(16, 0, 16, 24),
                        itemCount: rows.isEmpty ? 1 : rows.length,
                        separatorBuilder: (_, __) => const SizedBox(height: 10),
                        itemBuilder: (context, index) {
                          if (rows.isEmpty) {
                            return Padding(
                                padding: const EdgeInsets.only(top: 48),
                                child: Center(
                                    child: Text(query.isNotEmpty
                                        ? '没有匹配的结果'
                                        : installedOnly
                                            ? '暂无已安装项目'
                                            : '暂无可用项目')));
                          }
                          final item = rows[index];
                          final installed = _installed(item);
                          final open = busy || loading ? null : () => _detail(item);
                          return Material(
                              color: c.surface,
                              borderRadius: BorderRadius.circular(18),
                              clipBehavior: Clip.antiAlias,
                              child: InkWell(
                                  onTap: open,
                                  child: Padding(
                                      padding: const EdgeInsets.all(16),
                                      child: Column(crossAxisAlignment: CrossAxisAlignment.start, children: [
                                        Row(children: [
                                          if (employees)
                                            AppAvatar(
                                                imageSource: employeeAvatarPool[
                                                    items.indexOf(item) % employeeAvatarPool.length],
                                                fallback: employeeAvatarFallback(
                                                    employeeId: item.id, name: item.title),
                                                size: 42,
                                                borderRadius: BorderRadius.circular(13))
                                          else
                                            Container(
                                                width: 42,
                                                height: 42,
                                                decoration: BoxDecoration(
                                                    borderRadius: BorderRadius.circular(13),
                                                    color: c.brand.withValues(alpha: .12)),
                                                child: Icon(Icons.view_in_ar_outlined, color: c.brand)),
                                          const SizedBox(width: 12),
                                          Expanded(
                                              child: Text(item.title,
                                                  maxLines: 2,
                                                  overflow: TextOverflow.ellipsis,
                                                  style: TextStyle(
                                                      color: c.textPrimary,
                                                      fontWeight: FontWeight.w600,
                                                      fontSize: 16))),
                                          const SizedBox(width: 6),
                                          if (working == item.id)
                                            const SizedBox.square(
                                                dimension: 22,
                                                child: CircularProgressIndicator(strokeWidth: 2))
                                          else if (installed)
                                            OutlinedButton(onPressed: open, child: const Text('管理'))
                                          else
                                            FilledButton(
                                                style: FilledButton.styleFrom(
                                                    backgroundColor: const Color(0xff204fa8),
                                                    foregroundColor: Colors.white),
                                                onPressed: open,
                                                child: const Text('安装'))
                                        ]),
                                        const SizedBox(height: 10),
                                        Text(item.subtitle,
                                            maxLines: 2,
                                            overflow: TextOverflow.ellipsis,
                                            style:
                                                TextStyle(height: 1.5, color: c.textSecondary, fontSize: 14)),
                                      ]))));
                        })))
          ]
        ])));
  }
}
