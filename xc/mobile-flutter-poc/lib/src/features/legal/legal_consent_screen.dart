import 'dart:async';

import 'package:flutter/material.dart';
import 'package:webview_flutter/webview_flutter.dart';

const mobileTermsUrl = 'https://xiu-ci.com/privacy.html';
const mobilePrivacyUrl = mobileTermsUrl;

typedef MobileLegalReader = Future<bool> Function(
  BuildContext context,
  String title,
  Uri url,
);

// User-initiated and isolated from the app's authenticated API session.
Future<bool> openMobileLegalDocument(
  BuildContext context,
  String title,
  Uri url,
) async =>
    await Navigator.of(context).push<bool>(
      MaterialPageRoute(builder: (_) => _LegalDocument(title, url)),
    ) ??
    false;

class _LegalDocument extends StatefulWidget {
  const _LegalDocument(this.title, this.url);
  final String title;
  final Uri url;

  @override
  State<_LegalDocument> createState() => _LegalDocumentState();
}

class _LegalDocumentState extends State<_LegalDocument> {
  WebViewController? _controller;
  bool _readable = false, _failed = false;
  Timer? _deadline;

  @override
  void initState() {
    super.initState();
    unawaited(_load());
  }

  bool _allowed(Uri? parsed) =>
      parsed != null &&
      parsed.scheme == 'https' &&
      (parsed.host == widget.url.host || parsed.host == 'www.xiu-ci.com') &&
      parsed.port == 443 &&
      parsed.userInfo.isEmpty &&
      parsed.path == widget.url.path &&
      !parsed.hasQuery;

  Future<void> _load() async {
    _deadline = Timer(const Duration(seconds: 15), _fail);
    try {
      final controller = WebViewController();
      await controller.setJavaScriptMode(JavaScriptMode.disabled);
      await controller.setNavigationDelegate(NavigationDelegate(
        onNavigationRequest: (request) => _allowed(Uri.tryParse(request.url))
            ? NavigationDecision.navigate
            : NavigationDecision.prevent,
        onHttpError: (error) {
          final uri = error.request?.uri;
          if (uri == null || _allowed(uri)) _fail();
        },
        onWebResourceError: (error) {
          if (error.isForMainFrame != false) _fail();
        },
        onPageFinished: (url) {
          if (!mounted || _failed || !_allowed(Uri.tryParse(url))) return;
          _deadline?.cancel();
          setState(() => _readable = true);
        },
      ));
      if (!mounted || _failed) return;
      setState(() => _controller = controller);
      await controller.loadRequest(widget.url);
    } catch (_) {
      _fail();
    }
  }

  void _fail() {
    if (!mounted) return;
    _deadline?.cancel();
    setState(() => _failed = true);
  }

  @override
  void dispose() {
    _deadline?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => Scaffold(
        appBar: AppBar(title: Text(widget.title)),
        body: _failed
            ? const Center(child: Text('暂时无法打开文件。请返回后重试。'))
            : _controller == null
                ? const Center(child: CircularProgressIndicator())
                : WebViewWidget(controller: _controller!),
        bottomNavigationBar: SafeArea(
          child: TextButton(
            onPressed: _readable && !_failed
                ? () => Navigator.of(context).pop(true)
                : null,
            child: const Text('返回'),
          ),
        ),
      );
}
