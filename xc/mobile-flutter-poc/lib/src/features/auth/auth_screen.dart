import 'dart:async';

import 'package:animations/animations.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../../api/mobile_api.dart';
import '../../data/mobile_repository.dart';
import '../../data/mobile_repository_scope.dart';
import '../../platform/external_url_launcher.dart';
import '../../theme/app_theme.dart';
import '../legal/legal_consent_screen.dart'
    show mobilePrivacyUrl, mobileTermsUrl, MobileLegalReader;
import '../scan/scan_qr_screen.dart';
import '../../policy/mobile_error_policy.dart';

part 'auth_screen_state.part.dart';
part 'auth_screen_login_widgets.part.dart';
part 'auth_screen_agreement_widgets.part.dart';

Future<bool> openMarketRegistration(ExternalUrlLauncher launcher) async {
  final uri = Uri.parse('${XcagiMobileTopology.marketBaseUrl}/register')
      .replace(queryParameters: {'source': 'xcagi-mobile'});
  try {
    return await launcher(uri);
  } catch (_) {
    return false;
  }
}

class AuthScreen extends StatefulWidget {
  const AuthScreen({
    super.key,
    this.repository,
    this.onDone,
    this.openExternalUrl,
    this.onFirstUse,
    this.openLegalDocument,
    this.resumePending = false,
  });

  final MobileRepository? repository;
  final VoidCallback? onDone;
  final ExternalUrlLauncher? openExternalUrl;
  final Future<bool> Function()? onFirstUse;
  final MobileLegalReader? openLegalDocument;
  final bool resumePending;

  @override
  State<AuthScreen> createState() => _AuthScreenState();
}

class _LoginTagline extends StatefulWidget {
  const _LoginTagline({required this.compact});

  final bool compact;

  @override
  State<_LoginTagline> createState() => _LoginTaglineState();
}

class _LoginTaglineState extends State<_LoginTagline> {
  static const _roles = ['工作搭档', '会议助手', '创作伙伴'];
  Timer? _timer;
  int _index = 0;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    if (MediaQuery.disableAnimationsOf(context) ||
        MediaQuery.accessibleNavigationOf(context) ||
        !TickerMode.valuesOf(context).enabled) {
      _timer?.cancel();
      _timer = null;
      _index = 0;
      return;
    }
    _timer ??= Timer.periodic(const Duration(milliseconds: 3600), (_) {
      if (WidgetsBinding.instance.framesEnabled) {
        setState(() => _index = (_index + 1) % _roles.length);
      }
    });
  }

  @override
  void dispose() {
    _timer?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final role = _roles[_index];
    return Semantics(
      label: '让 AI 成为你的工作搭档',
      excludeSemantics: true,
      child: DefaultTextStyle.merge(
        style: TextStyle(
          color: Colors.white,
          fontSize: widget.compact ? 22 : 26,
          height: 1.35,
          fontWeight: FontWeight.w700,
          shadows: const [Shadow(blurRadius: 12)],
        ),
        textAlign: TextAlign.center,
        child: Wrap(
          alignment: WrapAlignment.center,
          crossAxisAlignment: WrapCrossAlignment.center,
          children: [
            const Text('让 AI 成为你的'),
            ClipRect(
              child: PageTransitionSwitcher(
                duration: const Duration(milliseconds: 600),
                transitionBuilder: (child, enter, exit) => SharedAxisTransition(
                  animation: enter,
                  secondaryAnimation: exit,
                  transitionType: SharedAxisTransitionType.vertical,
                  fillColor: Colors.transparent,
                  child: child,
                ),
                child: Text(role, key: ValueKey(role)),
              ),
            ),
          ],
        ),
      ),
    );
  }
}
