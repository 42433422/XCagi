import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../../data/mobile_repository.dart';
import '../../data/mobile_repository_scope.dart';
import '../../models/conversation.dart';
import '../../policy/avatar_policy.dart';
import '../../theme/app_theme.dart';
import '../../theme/message_avatar_layout.dart';
import '../../widgets/app_avatar.dart';
import '../../widgets/we_ui.dart';
import '../voice/voice_input_sheet.dart';
import '../voice/reply_readout.dart';
import '../../policy/mobile_error_policy.dart';
import 'cs_message_list.dart';

part 'cs_chat_screen_widgets.part.dart';
part 'cs_chat_screen_input.part.dart';

class CsChatScreen extends StatefulWidget {
  const CsChatScreen({super.key, this.repository});

  final MobileRepository? repository;

  @override
  State<CsChatScreen> createState() => _CsChatScreenState();
}

class _CsChatScreenState extends State<CsChatScreen> with ReplyReadout<CsChatScreen> {
  late final MobileRepository _repository;
  late Future<void> _future;
  final _controller = TextEditingController();
  final _scrollController = ScrollController();
  var _messages = <CsMessage>[];
  CsInfo? _info;
  var _voiceMode = false;
  var _streaming = false;
  String? _error;

  @override
  void initState() {
    super.initState();
    _repository = MobileRepositoryScope.resolve(
      context,
      explicit: widget.repository,
    );
    bindReadout(_repository);
    _future = _load();
  }

  @override
  void dispose() {
    _controller.dispose();
    _scrollController.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final colors = AppTheme.colors(context);
    return Scaffold(
      backgroundColor: colors.page,
      body: SafeArea(
        bottom: false,
        child: Column(
          children: [
            WeTopBar(
              title: '专属客服',
              showBack: true,
              onBack: () => Navigator.of(context).maybePop(),
              titleWidget: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                mainAxisSize: MainAxisSize.min,
                children: [
                  Text(
                    '专属客服',
                    style: TextStyle(
                      color: colors.textPrimary,
                      fontSize: 17,
                      height: 1.29,
                      fontWeight: FontWeight.w500,
                      letterSpacing: 0,
                    ),
                  ),
                  if (_info != null)
                    Row(
                      children: [
                        Container(
                          width: 8,
                          height: 8,
                          decoration: BoxDecoration(
                            color: _info!.online
                                ? colors.weChatOnline
                                : colors.textTertiary,
                            shape: BoxShape.circle,
                          ),
                        ),
                        const SizedBox(width: 6),
                        Text(
                          _info!.online
                              ? _info!.name.ifEmpty('客服在线')
                              : _info!.name.ifEmpty('客服离线'),
                          style: TextStyle(
                            color: _info!.online
                                ? colors.weChatOnline
                                : colors.textTertiary,
                            fontSize: 12,
                            height: 1.2,
                            letterSpacing: 0,
                          ),
                        ),
                      ],
                    ),
                ],
              ),
              actions: [
                readoutSwitch,
                AppAvatar(
                  imageSource: _info?.avatar,
                  fallback: AppAvatarFallback.customerService,
                  size: 34,
                  borderRadius: BorderRadius.circular(17),
                  contentDescription: '专属客服',
                ),
              ],
            ),
            Expanded(
              child: FutureBuilder<void>(
                future: _future,
                builder: (context, snapshot) {
                  final loading =
                      snapshot.connectionState == ConnectionState.waiting;
                  return Column(
                    children: [
                      Expanded(
                        child: buildCsMessageList(
                          loading: loading,
                          color: colors.brand,
                          empty: _CsEmptyState(error: _error),
                          controller: _scrollController,
                          count: _messages.length,
                          itemBuilder: (context, index) => _CsBubble(
                            message: _messages[index],
                            readout: _spoken(_messages[index])
                                ? readoutButton(_messages[index].messageId, _messages[index].body) : null,
                            streaming:
                                _streaming && index == _messages.length - 1,
                            onDelete: () => setState(
                              () => _messages = [..._messages]..removeAt(index),
                            ),
                            onReply: () {
                              final quote = _messages[index].body;
                              _controller.text =
                                  '引用「${quote.take(60)}」\n${_controller.text}';
                              _controller.selection = TextSelection.collapsed(
                                offset: _controller.text.length,
                              );
                            },
                          ),
                        ),
                      ),
                      if (_voiceMode && !_streaming)
                        VoiceInputBar(
                          beforeListening: stopReading,
                          review: _reviewVoice,
                          onKeyboard: () => setState(() => _voiceMode = false),
                          onResult: (text) {
                            final review = _reviewVoice;
                            _insertVoiceText(text);
                            if (review) {
                              setState(() => _voiceMode = false);
                            } else {
                              _send();
                            }
                          },
                        )
                      else
                      _CsInputBar(
                        controller: _controller,
                        streaming: _streaming,
                        onSend: _send,
                        onStop: () => setState(() => _streaming = false),
                        onVoice: _startVoiceInput,
                      ),
                    ],
                  );
                },
              ),
            ),
          ],
        ),
      ),
    );
  }

  Future<void> _load() async {
    try {
      final results = await Future.wait<Object>([
        _repository.loadCsInfo().catchError(
              (_) =>
                  const CsInfo(available: false, name: '专属客服', online: false),
            ),
        _repository.loadCsMessages(),
      ]);
      if (!mounted) return;
      setState(() {
        _info = results[0] as CsInfo;
        _messages = results[1] as List<CsMessage>;
        _error = null;
      });
      scrollCsToBottom(_scrollController);
    } catch (error) {
      if (!mounted) return;
      setState(() => _error = mobileErrorText(error));
    }
  }

  bool _spoken(CsMessage m) => !m.isUser && m.sender != 'system' &&
      m.msgType == 'text' && m.body.trim().isNotEmpty;

  Future<void> _send() async {
    final text = _controller.text.trim();
    if (text.isEmpty || _streaming) return;
    _controller.clear();
    final local = CsMessage(
      messageId: 'local_user_${DateTime.now().microsecondsSinceEpoch}',
      sender: 'user',
      body: text,
      timestamp: '刚刚',
    );
    setState(() {
      _messages = [..._messages, local];
      _streaming = true;
    });
    beginReadout(local.messageId);
    scrollCsToBottom(_scrollController);

    try {
      final response = await _repository.sendCsMessage(text);
      if (!mounted) return;
      if (response.reply.trim().isNotEmpty) {
        setState(() {
          _messages = [
            ..._messages,
            CsMessage(
              messageId: '${response.messageId.ifEmpty(local.messageId)}_cs',
              sender: 'cs',
              body: response.reply,
              timestamp: response.timestamp.ifEmpty('刚刚'),
            ),
          ];
        });
        readNew(local.messageId, [(id: _messages.last.messageId, text: response.reply)]);
      } else {
        final fresh = await _repository.loadCsMessages();
        if (!mounted) return;
        final known = _messages.map((m) => m.messageId).toSet();
        setState(() => _messages = fresh);
        final anchor = fresh.lastIndexWhere((m) => m.isUser &&
            response.messageId.isNotEmpty && m.messageId == response.messageId);
        if (anchor >= 0) {
          readNew(local.messageId, fresh.skip(anchor + 1).takeWhile((m) => !m.isUser)
              .where((m) => _spoken(m) && known.add(m.messageId))
              .map((m) => (id: m.messageId, text: m.body)));
        }
      }
    } catch (error) {
      if (mounted) showCsSnack(context, mobileErrorText(error));
    } finally {
      if (mounted) {
        setState(() => _streaming = false);
        scrollCsToBottom(_scrollController);
      }
    }
  }

  void _insertVoiceText(String text) {
    final recognized = text.trim();
    if (recognized.isEmpty) return;
    final current = _controller.text.trim();
    _controller.text = current.isEmpty ? recognized : '$current $recognized';
    _controller.selection = TextSelection.collapsed(
      offset: _controller.text.length,
    );
  }

  bool get _reviewVoice => _controller.text.isNotEmpty;

  void _startVoiceInput() {
    FocusScope.of(context).unfocus();
    setState(() => _voiceMode = true);
  }
}
