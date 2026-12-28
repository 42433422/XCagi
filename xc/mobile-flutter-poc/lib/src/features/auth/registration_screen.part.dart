part of 'auth_screen.dart';

Future<bool?> openNativeRegistration(
    NavigatorState navigator, MobileRepository repository,
    {required ExternalUrlLauncher openExternalUrl,
    MobileLegalReader? openLegalDocument,
    Future<bool> Function()? onFirstUse}) {
  return navigator.push<bool>(MaterialPageRoute(
      settings: const RouteSettings(name: 'native-registration'),
      builder: (_) => Theme(
          data: _AuthScreenState._theme,
          child: _RegistrationScreen(
              repository, openExternalUrl, openLegalDocument, onFirstUse))));
}

class _RegistrationScreen extends StatefulWidget {
  const _RegistrationScreen(
      this.repository, this.launch, this.reader, this.firstUse);
  final MobileRepository repository;
  final ExternalUrlLauncher launch;
  final MobileLegalReader? reader;
  final Future<bool> Function()? firstUse;

  @override
  State<_RegistrationScreen> createState() => _RegistrationState();
}

class _RegistrationState extends State<_RegistrationScreen> {
  final _name = TextEditingController(),
      _password = TextEditingController(),
      _email = TextEditingController(),
      _code = TextEditingController();
  bool _visible = false,
      _generated = false,
      _saving = false,
      _sending = false,
      _pendingPlan = false;
  bool get _busy => _saving || _sending;
  String? _error;
  Timer? _timer;
  int _seconds = 0;

  @override
  void dispose() {
    _timer?.cancel();
    for (final field in [_name, _password, _email, _code]) {
      field.dispose();
    }
    super.dispose();
  }

  void _generate() {
    final random = Random.secure();
    String hex(int n) =>
        List.generate(n, (_) => random.nextInt(16).toRadixString(16)).join();
    _name.text = 'xc_${hex(12)}';
    _password.text = hex(32);
    setState(() {
      _generated = true;
      _error = null;
    });
  }

  void _changed(String _) => setState(() => _error = null);

  Future<void> _submit({bool sendCode = false}) async {
    if (_busy || _pendingPlan || (sendCode && _seconds > 0)) return;
    final email = _email.text.trim();
    if ((sendCode || email.isNotEmpty) &&
        !RegExp(r'^[^@\s]+@[^@\s]+\.[^@\s]+$').hasMatch(email)) {
      setState(() => _error = '请填写正确的邮箱地址');
      return;
    }
    FocusScope.of(context).unfocus();
    setState(() {
      _error = null;
      _sending = sendCode;
      _saving = !sendCode;
    });
    try {
      if (sendCode) {
        await widget.repository.client.sendRegistrationCode(email);
        if (!mounted) return;
        _seconds = 60;
        _timer = Timer.periodic(const Duration(seconds: 1), (timer) {
          setState(() => _seconds = (60 - timer.tick).clamp(0, 60));
          if (_seconds == 0) timer.cancel();
        });
        ScaffoldMessenger.of(context)
            .showSnackBar(const SnackBar(content: Text('请查收邮件，验证码 5 分钟内有效')));
        return;
      }
      final accept = widget.firstUse;
      if (accept != null && !await accept()) return;
      if (!mounted) return;
      final result = await widget.repository.register(
          username: _name.text.trim(),
          password: _password.text,
          email: email,
          verificationCode: _code.text);
      if (!mounted) return;
      TextInput.finishAutofillContext();
      if (result == RegistrationResult.signedIn) {
        Navigator.of(context).pop(true);
      } else {
        _timer?.cancel();
        _pendingPlan = true;
      }
    } catch (error) {
      if (!mounted) return;
      _error = error is MobileApiException &&
              const {400, 409, 422}.contains(error.statusCode) &&
              error.message.isNotEmpty &&
              error.message.length < 120
          ? error.message
          : error is MobileRepositoryException
              ? error.message
              : mobileErrorText(error,
                  fallback: sendCode ? '验证码发送失败，请重试' : '注册失败，请重试');
    } finally {
      if (mounted) setState(() => _sending = _saving = false);
    }
  }

  Future<void> _plans() async {
    final url = Uri.parse('${XcagiMobileTopology.marketBaseUrl}/account-plans')
        .replace(queryParameters: {'source': 'xcagi-mobile'});
    try {
      if (await widget.launch(url)) return;
    } catch (_) {
      // Keep the completed signup visible if no browser is available.
    }
    if (mounted) setState(() => _error = '无法打开方案页，请前往官网选择方案');
  }

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    final email = _email.text.trim().isNotEmpty;
    final submit = _name.text.trim().isNotEmpty &&
        _password.text.isNotEmpty &&
        (!email || _code.text.length == 6);
    const gap = SizedBox(height: 14);
    final form = AbsorbPointer(
        absorbing: _busy,
        child:
            Column(crossAxisAlignment: CrossAxisAlignment.stretch, children: [
          Text(_pendingPlan ? '注册成功' : '创建账号',
              style: TextStyle(
                  color: colors.textPrimary,
                  fontSize: 26,
                  fontWeight: FontWeight.w700)),
          gap,
          if (_pendingPlan) ...[
            SelectableText(_name.text),
            gap,
            const Text('账号已创建。请先在官网选择方案，开通后返回登录。'),
            gap,
          ] else ...[
            _AuthTextField(
                controller: _name,
                icon: Icons.person_outline_rounded,
                autofillHint: AutofillHints.newUsername,
                hintText: '账号（2 至 64 个字符）',
                onChanged: _changed),
            gap,
            _AuthTextField(
                controller: _password,
                icon: Icons.lock_outline_rounded,
                hintText: '密码（至少 6 个字符）',
                obscureText: !_visible,
                action: TextInputAction.next,
                autofillHint: AutofillHints.newPassword,
                suffix: IconButton(
                    tooltip: _visible ? '隐藏密码' : '显示密码',
                    onPressed: () => setState(() => _visible = !_visible),
                    icon: Icon(
                        _visible
                            ? Icons.visibility_off_outlined
                            : Icons.visibility_outlined,
                        size: 21)),
                onChanged: (s) {
                  _generated = false;
                  _changed(s);
                }),
            if (_generated)
              const Padding(
                  padding: EdgeInsets.only(top: 10),
                  child: Text('请先保存账号和初始密码，离开后不再显示。'))
            else if (_name.text.isEmpty && _password.text.isEmpty)
              TextButton(
                  onPressed: _generate, child: const Text('自动生成账号和初始密码')),
            gap,
            _AuthTextField(
                controller: _email,
                icon: Icons.mail_outline_rounded,
                keyboardType: TextInputType.emailAddress,
                autofillHint: AutofillHints.email,
                hintText: '邮箱（选填，用于找回密码）',
                onChanged: (s) {
                  _code.clear();
                  _changed(s);
                }),
            if (email) ...[
              gap,
              _AuthTextField(
                  controller: _code,
                  icon: Icons.verified_user_outlined,
                  keyboardType: TextInputType.number,
                  autofillHint: AutofillHints.oneTimeCode,
                  formatters: [
                    FilteringTextInputFormatter.digitsOnly,
                    LengthLimitingTextInputFormatter(6)
                  ],
                  hintText: '验证码',
                  onChanged: _changed,
                  suffix: TextButton(
                      onPressed: _seconds > 0 || _busy
                          ? null
                          : () => _submit(sendCode: true),
                      child: Text(_sending
                          ? '发送中…'
                          : _seconds > 0
                              ? '$_seconds 秒'
                              : '获取验证码'))),
            ],
            gap,
          ],
          if (_error != null)
            Semantics(
                liveRegion: true,
                child: Text(_error!,
                    style:
                        TextStyle(color: Theme.of(context).colorScheme.error))),
          gap,
          FilledButton(
              style: FilledButton.styleFrom(
                  backgroundColor: colors.brandContainer,
                  foregroundColor: Colors.white,
                  minimumSize: const Size.fromHeight(50)),
              onPressed: _pendingPlan
                  ? _plans
                  : _busy || !submit
                      ? null
                      : () => _submit(),
              child: Text(_pendingPlan
                  ? '前往官网选择方案'
                  : _saving
                      ? '注册中…'
                      : widget.firstUse != null
                          ? '同意并注册'
                          : '注册')),
          TextButton(
              onPressed: _busy ? null : () => Navigator.of(context).pop(),
              child: const Text('返回登录')),
          if (!_pendingPlan)
            _AgreementRow(openExternalUrl: (url) async {
              final reader = widget.reader;
              if (reader == null) {
                return widget.launch(url);
              }
              await reader(context, '用户协议与隐私政策', url);
              return true;
            }),
        ]));
    return PopScope(
        canPop: !_saving,
        child: Scaffold(
          backgroundColor: Colors.black,
          appBar: AppBar(
              backgroundColor: Colors.black,
              centerTitle: true,
              title: const Text('XCAGI',
                  style: TextStyle(
                      fontSize: 20,
                      letterSpacing: 4,
                      fontWeight: FontWeight.w600))),
          body: SafeArea(
              child: Align(
                  alignment: const Alignment(0, -.44),
                  child: SingleChildScrollView(
                      padding: const EdgeInsets.symmetric(
                          horizontal: 24, vertical: 16),
                      keyboardDismissBehavior:
                          ScrollViewKeyboardDismissBehavior.onDrag,
                      child: ConstrainedBox(
                          constraints: const BoxConstraints(maxWidth: 404),
                          child: AutofillGroup(
                              onDisposeAction: AutofillContextAction.cancel,
                              child: form))))),
        ));
  }
}
