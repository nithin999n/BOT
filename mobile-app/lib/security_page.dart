import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'app_lock.dart';
import 'connection.dart';

String timeAgo(Object? at) {
  final t = (at as num?)?.toInt() ?? 0;
  if (t == 0) return '';
  final d = DateTime.now().difference(
    DateTime.fromMillisecondsSinceEpoch(t * 1000),
  );
  if (d.inMinutes < 1) return 'just now';
  if (d.inHours < 1) return '${d.inMinutes} min ago';
  if (d.inDays < 1) return '${d.inHours} h ago';
  return '${d.inDays} d ago';
}

/// Guard mode, trusted phones, alerts, panic button and the security diary.
class SecurityPage extends StatefulWidget {
  const SecurityPage({super.key, required this.conn});
  final BotConnection conn;

  @override
  State<SecurityPage> createState() => _SecurityPageState();
}

class _SecurityPageState extends State<SecurityPage> {
  BotConnection get conn => widget.conn;
  Timer? _refresh;
  bool _checking = false;

  @override
  void initState() {
    super.initState();
    conn.security.addListener(_onState);
    conn.checkup.addListener(_onCheckup);
    conn.addListener(_onConn);
    conn.send({'type': 'sec_get'});
    _refresh = Timer.periodic(
      const Duration(seconds: 5),
      (_) => conn.send({'type': 'sec_get'}),
    );
  }

  @override
  void dispose() {
    _refresh?.cancel();
    conn.security.removeListener(_onState);
    conn.checkup.removeListener(_onCheckup);
    conn.removeListener(_onConn);
    super.dispose();
  }

  void _onConn() {
    if (mounted) setState(() {});
  }

  void _onCheckup() {
    if (mounted) setState(() => _checking = false);
  }

  void _onState() {
    if (!mounted) return;
    setState(() {});
    final text = '${conn.security.value?['message'] ?? ''}';
    if (text.isNotEmpty) _note(text);
  }

  void _note(String text) {
    ScaffoldMessenger.of(context)
      ..clearSnackBars()
      ..showSnackBar(
        SnackBar(
          content: Text(text),
          behavior: SnackBarBehavior.floating,
          duration: const Duration(seconds: 6),
        ),
      );
  }

  void _send(String type, [Map<String, Object?> more = const {}]) {
    HapticFeedback.selectionClick();
    if (!conn.send({'type': type, ...more})) _note('Not connected to the PC');
  }

  Future<bool> _sure(String title, String text, String yes) async {
    final ok = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: Text(title),
        content: Text(text),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(ctx, false),
            child: const Text('Cancel'),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(ctx, true),
            child: Text(yes),
          ),
        ],
      ),
    );
    return ok == true;
  }

  Future<void> _phoneAction(Map<String, dynamic> p, String action) async {
    final key = p['key'];
    if (action == 'rename') {
      final c = TextEditingController(text: '${p['name']}');
      final name = await showDialog<String>(
        context: context,
        builder: (ctx) => AlertDialog(
          title: const Text('Name this phone'),
          content: TextField(controller: c, autofocus: true, maxLength: 40),
          actions: [
            FilledButton(
              onPressed: () => Navigator.pop(ctx, c.text),
              child: const Text('Save'),
            ),
          ],
        ),
      );
      if (name == null) return;
      _send('sec_phone', {'key': key, 'action': action, 'name': name});
      return;
    }
    _send('sec_phone', {'key': key, 'action': action});
  }

  Widget _option(
    Map<String, dynamic> st,
    String name,
    String title,
    String sub,
  ) {
    final o = st['options'] as Map? ?? const {};
    return SwitchListTile(
      title: Text(title),
      subtitle: Text(sub),
      value: o[name] == true,
      onChanged: st['trusted'] == true
          ? (v) => _send('sec_option', {'name': name, 'on': v})
          : null,
    );
  }

  Widget _title(String t) => Padding(
    padding: const EdgeInsets.fromLTRB(16, 20, 16, 4),
    child: Text(t, style: Theme.of(context).textTheme.titleMedium),
  );

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final st = conn.security.value;
    final live = conn.online && st != null;
    final guard = live && st['guard'] == true;
    final trusted = live && st['trusted'] == true;
    final ringing = live && st['siren_on'] == true;
    final armIn = live ? (st['arm_in'] as num?)?.toInt() ?? 0 : 0;
    final phones = live ? st['phones'] as List? ?? const [] : const [];
    final log = live ? st['log'] as List? ?? const [] : const [];
    final newWifi = live ? st['new_wifi'] as List? ?? const [] : const [];
    final checks = conn.checkup.value;
    return Scaffold(
      appBar: AppBar(title: const Text('Security 🛡️')),
      body: ListView(
        padding: const EdgeInsets.only(bottom: 40),
        children: [
          ValueListenableBuilder<bool>(
            valueListenable: appLockOn,
            builder: (_, on, __) => SwitchListTile(
              secondary: const Icon(Icons.fingerprint),
              title: const Text('Fingerprint lock for this app'),
              subtitle: const Text(
                'Someone holding your phone can\'t open BOT',
              ),
              value: on,
              onChanged: (v) async {
                final problem = await setAppLock(v);
                if (problem != null && mounted) _note(problem);
              },
            ),
          ),
          if (!live)
            const Padding(
              padding: EdgeInsets.all(24),
              child: Text(
                'Connect to the laptop to see its security. If this stays empty, BOT on the laptop needs an update.',
              ),
            ),
          if (live && !trusted)
            Card(
              margin: const EdgeInsets.all(16),
              color: cs.tertiaryContainer,
              child: const Padding(
                padding: EdgeInsets.all(14),
                child: Text(
                  'This phone isn\'t trusted yet, so it can\'t change anything here.\n'
                  'On the laptop: right-click the BOT tray icon → Trust the newest phone.',
                ),
              ),
            ),
          if (live) ...[
            Card(
              margin: const EdgeInsets.all(16),
              color: guard ? cs.errorContainer : null,
              child: Padding(
                padding: const EdgeInsets.all(14),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Text(
                      guard
                          ? (armIn > 0
                                ? '🥷 Guarding in $armIn s, walk away…'
                                : '🥷 The ninja is guarding your laptop')
                          : '🥷 Guard mode',
                      style: Theme.of(context).textTheme.titleMedium,
                    ),
                    const SizedBox(height: 6),
                    const Text(
                      'Locks the laptop. If someone touches it, unplugs the charger or plugs in a USB device, '
                      'you get an alert and a photo here. Keep BOT open on your phone to see it right away.',
                    ),
                    const SizedBox(height: 10),
                    FilledButton.icon(
                      onPressed: guard && !trusted
                          ? null
                          : () => _send('sec_guard', {'on': !guard}),
                      icon: Icon(guard ? Icons.lock_open : Icons.shield),
                      label: Text(guard ? 'Stop guarding' : 'Start guarding'),
                    ),
                  ],
                ),
              ),
            ),
            _option(
              st,
              'siren',
              'Siren in guard mode',
              'A loud alarm when someone touches it',
            ),
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 8),
              child: Row(
                children: [
                  Expanded(
                    child: FilledButton.icon(
                      style: FilledButton.styleFrom(
                        backgroundColor: cs.error,
                        foregroundColor: cs.onError,
                      ),
                      onPressed: () {
                        HapticFeedback.heavyImpact();
                        _send('sec_panic');
                      },
                      icon: const Icon(Icons.warning),
                      label: const Text('Panic'),
                    ),
                  ),
                  const SizedBox(width: 12),
                  Expanded(
                    child: OutlinedButton.icon(
                      onPressed: trusted
                          ? () => _send('sec_ring', {'on': !ringing})
                          : null,
                      icon: Icon(
                        ringing
                            ? Icons.notifications_off
                            : Icons.notifications_active,
                      ),
                      label: Text(ringing ? 'Stop ringing' : 'Find laptop'),
                    ),
                  ),
                ],
              ),
            ),
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: 16),
              child: Text(
                'Panic locks the laptop, stops the camera, mic and running commands, mutes it and throws other phones out.',
                style: TextStyle(color: cs.onSurfaceVariant, fontSize: 12),
              ),
            ),
            _title('Phones'),
            for (final raw in phones)
              Builder(
                builder: (_) {
                  final p = Map<String, dynamic>.from(raw as Map);
                  final me = p['me'] == true;
                  final state = p['blocked'] == true
                      ? 'blocked'
                      : (p['trusted'] == true ? 'trusted' : 'NOT trusted');
                  return ListTile(
                    leading: Icon(
                      p['blocked'] == true
                          ? Icons.block
                          : (p['trusted'] == true
                                ? Icons.verified_user
                                : Icons.help_outline),
                      color: p['trusted'] == true ? Colors.green : cs.error,
                    ),
                    title: Text('${p['name']}${me ? ' (this phone)' : ''}'),
                    subtitle: Text(
                      '$state · ${p['online'] == true ? 'connected now' : timeAgo(p['last'])} · ${p['ip']}',
                    ),
                    trailing: !trusted
                        ? null
                        : PopupMenuButton<String>(
                            onSelected: (a) => _phoneAction(p, a),
                            itemBuilder: (_) => [
                              const PopupMenuItem(
                                value: 'rename',
                                child: Text('Rename'),
                              ),
                              if (p['trusted'] != true)
                                const PopupMenuItem(
                                  value: 'trust',
                                  child: Text('Trust'),
                                ),
                              if (!me && p['online'] == true)
                                const PopupMenuItem(
                                  value: 'kick',
                                  child: Text('Disconnect'),
                                ),
                              if (!me && p['trusted'] == true)
                                const PopupMenuItem(
                                  value: 'untrust',
                                  child: Text('Stop trusting'),
                                ),
                              if (!me && p['blocked'] != true)
                                const PopupMenuItem(
                                  value: 'block',
                                  child: Text('Block'),
                                ),
                              if (!me)
                                const PopupMenuItem(
                                  value: 'forget',
                                  child: Text('Forget'),
                                ),
                            ],
                          ),
                  );
                },
              ),
            _option(
              st,
              'trusted_only',
              'Trusted phones only',
              'The PIN alone is not enough to connect',
            ),
            ListTile(
              leading: const Icon(Icons.phonelink_erase),
              title: const Text('Lost a phone? New PIN'),
              subtitle: const Text(
                'Changes the PIN and forgets every other phone',
              ),
              enabled: trusted,
              onTap: () async {
                if (await _sure(
                  'New PIN?',
                  'All other phones are thrown out and need the new PIN. This phone keeps working.',
                  'Change it',
                )) {
                  _send('sec_new_pin');
                }
              },
            ),
            _title('Alerts'),
            if (newWifi.isNotEmpty)
              ListTile(
                leading: Icon(Icons.wifi_find, color: cs.error),
                title: Text('New network: ${newWifi.join(', ')}'),
                trailing: TextButton(
                  onPressed: trusted ? () => _send('sec_wifi') : null,
                  child: const Text('Trust it'),
                ),
              ),
            _option(
              st,
              'spy_alert',
              'New app uses the camera or mic',
              'Tells you the first time an app uses them',
            ),
            _option(
              st,
              'startup_alert',
              'New program starts with Windows',
              'A common trick of viruses',
            ),
            _option(
              st,
              'strict_wifi',
              'Tailscale only on new Wi-Fi',
              'On networks the laptop doesn\'t know, only the encrypted Tailscale connection works',
            ),
            _option(
              st,
              'clip_guard',
              'Clear copied keys',
              'Empties the laptop\'s clipboard a minute after you copy an API key or token',
            ),
            _title('Check-up'),
            for (final c in checks ?? const [])
              ListTile(
                dense: true,
                leading: Icon(
                  c['ok'] == true ? Icons.check_circle : Icons.error,
                  color: c['ok'] == true ? Colors.green : Colors.orange,
                ),
                title: Text('${c['title']}'),
                subtitle: '${c['fix']}'.isEmpty ? null : Text('${c['fix']}'),
              ),
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: 16),
              child: OutlinedButton.icon(
                onPressed: _checking
                    ? null
                    : () {
                        setState(() => _checking = true);
                        Timer(const Duration(seconds: 45), _onCheckup);
                        _send('sec_checkup');
                      },
                icon: const Icon(Icons.health_and_safety),
                label: Text(_checking ? 'Checking…' : 'Check my laptop'),
              ),
            ),
            _title('Security diary'),
            if (log.isEmpty) const ListTile(title: Text('Nothing yet')),
            for (final e in log)
              ListTile(
                dense: true,
                leading: Text(switch ('${e['kind']}') {
                  'danger' => '🚨',
                  'warn' => '⚠️',
                  _ => '·',
                }),
                title: Text('${e['title']}'),
                subtitle: '${e['message']}'.isEmpty
                    ? null
                    : Text('${e['message']}'),
                trailing: Text(
                  timeAgo(e['at']),
                  style: const TextStyle(fontSize: 11),
                ),
              ),
            if (trusted && log.isNotEmpty)
              TextButton(
                onPressed: () => _send('sec_clear_log'),
                child: const Text('Clear diary'),
              ),
          ],
        ],
      ),
    );
  }
}
