import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:url_launcher/url_launcher.dart';

import 'connection.dart';
import 'security_page.dart' show timeAgo;

void _snack(BuildContext context, String text) {
  ScaffoldMessenger.of(context)
    ..clearSnackBars()
    ..showSnackBar(
      SnackBar(
        content: Text(text),
        behavior: SnackBarBehavior.floating,
        duration: const Duration(seconds: 5),
      ),
    );
}

Widget _jobIcon(Map<String, dynamic> j) {
  if (j['running'] == true) {
    return const SizedBox(
      width: 22,
      height: 22,
      child: CircularProgressIndicator(strokeWidth: 2),
    );
  }
  if (j['stopped'] == true) return const Icon(Icons.stop_circle);
  return j['code'] == 0
      ? const Icon(Icons.check_circle, color: Colors.green)
      : const Icon(Icons.cancel, color: Colors.redAccent);
}

/// Your projects, running commands and localhost, on your phone.
class DevPage extends StatefulWidget {
  const DevPage({super.key, required this.conn});
  final BotConnection conn;

  @override
  State<DevPage> createState() => _DevPageState();
}

class _DevPageState extends State<DevPage> {
  BotConnection get conn => widget.conn;
  StreamSubscription<Map<String, dynamic>>? _sub;
  List<Map<String, dynamic>>? _projects;
  final Map<String, Map<String, dynamic>> _status = {};
  final Map<String, Map<String, dynamic>> _jobs = {};
  List<Map<String, dynamic>>? _ports;
  List<int> _open = [];
  String _problem = '';

  @override
  void initState() {
    super.initState();
    _sub = conn.dev.listen(_onDev);
    _load();
  }

  @override
  void dispose() {
    _sub?.cancel();
    super.dispose();
  }

  void _load({bool rescan = false}) {
    setState(() {
      _problem = '';
      if (rescan) _projects = null;
    });
    if (!conn.send({'type': 'dev_projects', 'rescan': rescan})) {
      setState(() => _problem = 'Not connected to the PC');
    }
    conn.send({'type': 'dev_ports'});
  }

  List<Map<String, dynamic>> _maps(Object? v) => [
    for (final e in v as List? ?? const []) Map<String, dynamic>.from(e as Map),
  ];

  void _onDev(Map<String, dynamic> m) {
    if (!mounted) return;
    switch (m['type']) {
      case 'dev_projects':
        setState(() {
          _projects = _maps(m['items']);
          _jobs.clear();
          for (final j in _maps(m['jobs'])) {
            _jobs['${j['id']}'] = j;
          }
        });
      case 'dev_status':
        final s = Map<String, dynamic>.from(m['item'] as Map);
        setState(() => _status['${s['path']}'] = s);
      case 'dev_started' || 'dev_job':
        final j = Map<String, dynamic>.from(m['job'] as Map);
        setState(() => _jobs['${j['id']}'] = j);
        if (m['type'] == 'dev_started') {
          Navigator.of(context).push(
            MaterialPageRoute<void>(
              builder: (_) => _JobPage(conn: conn, job: j),
            ),
          );
        }
      case 'dev_ports':
        setState(() {
          _ports = _maps(m['items']);
          _open = [for (final p in m['open'] as List? ?? const []) p as int];
        });
      case 'dev_preview':
        final public = (m['public'] as num?)?.toInt() ?? 0;
        if (public == 0) {
          _snack(context, '${m['message']}');
          return;
        }
        setState(() => _open = [..._open, m['port'] as int]);
        _browse(Uri(scheme: 'http', host: conn.liveHost, port: public));
      case 'dev_note':
        if (m['untrusted'] == true) {
          setState(() => _problem = '${m['message']}');
        } else {
          _snack(context, '${m['message']}');
        }
    }
  }

  Future<void> _browse(Uri url) async {
    var ok = false;
    try {
      ok = await launchUrl(url, mode: LaunchMode.externalApplication);
    } catch (_) {}
    if (!ok && mounted) _snack(context, 'Open this in your browser: $url');
  }

  Future<void> _free(Map<String, dynamic> p) async {
    final yes = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: Text('Free port ${p['port']}?'),
        content: Text(
          'This stops ${p['program']}${'${p['folder']}'.isEmpty ? '' : ' (${p['folder']})'}. '
          'Anything it hasn\'t saved is lost.',
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.pop(ctx, false),
            child: const Text('Cancel'),
          ),
          FilledButton(
            onPressed: () => Navigator.pop(ctx, true),
            child: const Text('Stop it'),
          ),
        ],
      ),
    );
    if (yes == true) {
      conn.send({'type': 'dev_free_port', 'port': p['port'], 'pid': p['pid']});
    }
  }

  String _gitLine(Map<String, dynamic>? s) {
    if (s == null) return 'checking…';
    if (s['ok'] != true) return 'too big or not readable';
    return [
      '${s['branch']}',
      if (s['changed'] != 0) '✏️ ${s['changed']} changed',
      if (s['ahead'] != 0) '⬆️ ${s['ahead']} to push',
      if (s['behind'] != 0) '⬇️ ${s['behind']} to pull',
      if (s['changed'] == 0 && s['ahead'] == 0 && s['behind'] == 0) 'clean',
    ].join(' · ');
  }

  Widget _projectsTab() {
    final items = _projects;
    if (items == null) return const Center(child: CircularProgressIndicator());
    return RefreshIndicator(
      onRefresh: () async => _load(rescan: true),
      child: ListView(
        children: [
          for (final p in items)
            ListTile(
              leading: const Icon(Icons.folder_open),
              title: Text('${p['name']}'),
              subtitle: Text(_gitLine(_status['${p['path']}'])),
              onTap: () => Navigator.of(context).push(
                MaterialPageRoute<void>(
                  builder: (_) => _ProjectPage(
                    conn: conn,
                    path: '${p['path']}',
                    name: '${p['name']}',
                  ),
                ),
              ),
            ),
          if (items.isEmpty)
            const Padding(
              padding: EdgeInsets.all(24),
              child: Text('No git projects found on the laptop.'),
            ),
        ],
      ),
    );
  }

  Widget _portsTab() {
    final items = _ports;
    if (items == null) return const Center(child: CircularProgressIndicator());
    return RefreshIndicator(
      onRefresh: () async => conn.send({'type': 'dev_ports'}),
      child: ListView(
        padding: const EdgeInsets.all(12),
        children: [
          const Text(
            'Open a web app running on your laptop in this phone\'s browser. '
            'Only this phone can use it, and it closes after 30 quiet minutes.',
          ),
          const SizedBox(height: 8),
          for (final p in items)
            Card(
              child: ListTile(
                title: Text('localhost:${p['port']}'),
                subtitle: Text(
                  '${p['program']}${'${p['folder']}'.isEmpty ? '' : ' in ${p['folder']}'} · started ${timeAgo(p['since'])}',
                ),
                trailing: Wrap(
                  children: [
                    IconButton(
                      tooltip: 'Open on this phone',
                      icon: const Icon(Icons.open_in_browser),
                      onPressed: () =>
                          conn.send({'type': 'dev_preview', 'port': p['port']}),
                    ),
                    if (_open.contains(p['port']))
                      IconButton(
                        tooltip: 'Close for this phone',
                        icon: const Icon(Icons.link_off),
                        onPressed: () {
                          conn.send({
                            'type': 'dev_preview',
                            'port': p['port'],
                            'on': false,
                          });
                          setState(
                            () => _open = [
                              for (final o in _open)
                                if (o != p['port']) o,
                            ],
                          );
                        },
                      )
                    else
                      IconButton(
                        tooltip: 'Free this port',
                        icon: const Icon(Icons.power_settings_new),
                        onPressed: () => _free(p),
                      ),
                  ],
                ),
              ),
            ),
          if (items.isEmpty)
            const Padding(
              padding: EdgeInsets.all(16),
              child: Text('No dev servers are running. Pull down to refresh.'),
            ),
        ],
      ),
    );
  }

  Widget _runsTab() {
    final jobs = _jobs.values.toList()
      ..sort((a, b) => (b['started'] as num).compareTo(a['started'] as num));
    return ListView(
      children: [
        for (final j in jobs)
          ListTile(
            leading: _jobIcon(j),
            title: Text('${j['name']}'),
            subtitle: Text('${j['project']} · ${timeAgo(j['started'])}'),
            onTap: () => Navigator.of(context).push(
              MaterialPageRoute<void>(
                builder: (_) => _JobPage(conn: conn, job: j),
              ),
            ),
          ),
        if (jobs.isEmpty)
          const Padding(
            padding: EdgeInsets.all(24),
            child: Text('Open a project and run something.'),
          ),
      ],
    );
  }

  @override
  Widget build(BuildContext context) {
    return DefaultTabController(
      length: 3,
      child: Scaffold(
        appBar: AppBar(
          title: const Text('Developer 👨‍💻'),
          actions: [
            IconButton(
              tooltip: 'Refresh',
              icon: const Icon(Icons.refresh),
              onPressed: _load,
            ),
          ],
          bottom: const TabBar(
            tabs: [
              Tab(text: 'Projects'),
              Tab(text: 'Localhost'),
              Tab(text: 'Runs'),
            ],
          ),
        ),
        body: _problem.isNotEmpty
            ? Padding(padding: const EdgeInsets.all(24), child: Text(_problem))
            : TabBarView(children: [_projectsTab(), _portsTab(), _runsTab()]),
      ),
    );
  }
}

class _ProjectPage extends StatefulWidget {
  const _ProjectPage({
    required this.conn,
    required this.path,
    required this.name,
  });
  final BotConnection conn;
  final String path;
  final String name;

  @override
  State<_ProjectPage> createState() => _ProjectPageState();
}

class _ProjectPageState extends State<_ProjectPage> {
  StreamSubscription<Map<String, dynamic>>? _sub;
  List<dynamic>? _commands;
  Map<String, dynamic>? _scan;
  bool _scanning = false;

  @override
  void initState() {
    super.initState();
    _sub = widget.conn.dev.listen((m) {
      if (!mounted || m['path'] != widget.path) return;
      setState(() {
        if (m['type'] == 'dev_commands') _commands = m['items'] as List?;
        if (m['type'] == 'dev_scan') {
          _scan = m;
          _scanning = false;
        }
      });
    });
    _ask('dev_commands');
  }

  @override
  void dispose() {
    _sub?.cancel();
    super.dispose();
  }

  void _ask(String type, [Map<String, Object?> more = const {}]) {
    HapticFeedback.selectionClick();
    if (!widget.conn.send({'type': type, 'path': widget.path, ...more})) {
      _snack(context, 'Not connected to the PC');
    }
  }

  @override
  Widget build(BuildContext context) {
    final commands = _commands;
    final scan = _scan;
    final hits = scan?['hits'] as List? ?? const [];
    return Scaffold(
      appBar: AppBar(title: Text(widget.name)),
      body: ListView(
        padding: const EdgeInsets.only(bottom: 30),
        children: [
          ListTile(
            leading: const Icon(Icons.key),
            title: const Text('Look for leaked keys'),
            subtitle: Text(
              _scanning
                  ? 'Looking…'
                  : 'API keys and passwords in files git would publish',
            ),
            onTap: _scanning
                ? null
                : () {
                    setState(() => _scanning = true);
                    _ask('dev_scan');
                  },
          ),
          if (scan != null && hits.isEmpty)
            ListTile(
              dense: true,
              title: Text(
                scan['ok'] == true
                    ? '✅ No known kinds of keys in ${scan['files']} files'
                    : '${scan['message']}',
              ),
            ),
          for (final h in hits)
            ListTile(
              dense: true,
              leading: const Text('🔑'),
              title: Text('${h['what']} ${h['shown']}'),
              subtitle: Text(
                '${h['file']}${h['line'] == 0 ? '' : ':${h['line']}'}\n'
                '${h['tracked'] == true ? 'Git already tracks this file: if it was pushed, make a new key' : 'Not in git yet: add it to .gitignore'}',
              ),
            ),
          ListTile(
            leading: const Icon(Icons.cloud_done),
            title: const Text('GitHub build'),
            subtitle: const Text(
              'Did my last push build? Tells you when it finishes',
            ),
            onTap: () => _ask('dev_ci'),
          ),
          const Divider(),
          if (commands == null)
            const Padding(
              padding: EdgeInsets.all(24),
              child: Center(child: CircularProgressIndicator()),
            ),
          for (final c in commands ?? const [])
            ListTile(
              leading: Icon(
                c['risky'] == true ? Icons.shield : Icons.play_arrow,
              ),
              title: Text('${c['name']}'),
              subtitle: Text(
                '${c['cmd']}${c['risky'] == true ? '\nasks for your safety word' : ''}',
                maxLines: 3,
                overflow: TextOverflow.ellipsis,
                style: const TextStyle(fontFamily: 'monospace', fontSize: 11),
              ),
              onTap: () => _ask('dev_run', {'name': c['name']}),
            ),
          const Padding(
            padding: EdgeInsets.all(16),
            child: Text(
              'Add your own: put a file named .bot-commands.json in the project folder on the laptop, '
              'like {"start": "npm run dev"}',
              style: TextStyle(fontSize: 12),
            ),
          ),
        ],
      ),
    );
  }
}

class _JobPage extends StatefulWidget {
  const _JobPage({required this.conn, required this.job});
  final BotConnection conn;
  final Map<String, dynamic> job;

  @override
  State<_JobPage> createState() => _JobPageState();
}

class _JobPageState extends State<_JobPage> {
  StreamSubscription<Map<String, dynamic>>? _sub;
  final _scroll = ScrollController();
  late Map<String, dynamic> _job = widget.job;
  List<String> _lines = [];
  String _why = '';
  bool _thinking = false;

  @override
  void initState() {
    super.initState();
    _sub = widget.conn.dev.listen(_onDev);
    _send('dev_log');
  }

  @override
  void dispose() {
    _sub?.cancel();
    _scroll.dispose();
    super.dispose();
  }

  bool _send(String type) =>
      widget.conn.send({'type': type, 'id': widget.job['id']});

  void _onDev(Map<String, dynamic> m) {
    if (!mounted) return;
    final job = m['job'];
    final id = job is Map ? job['id'] : m['id'];
    if (id != widget.job['id']) return;
    setState(() {
      if (job is Map) _job = Map<String, dynamic>.from(job);
      switch (m['type']) {
        case 'dev_log':
          _lines = [for (final l in m['lines'] as List) '$l'];
        case 'dev_output':
          _lines = [..._lines, for (final l in m['lines'] as List) '$l'];
          if (_lines.length > 600) {
            _lines = _lines.sublist(_lines.length - 600);
          }
        case 'dev_explain':
          _why = '${m['text']}';
          _thinking = false;
      }
    });
    // follow the output, unless you scrolled up to read something
    if (!_scroll.hasClients ||
        _scroll.position.maxScrollExtent - _scroll.offset < 120) {
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (_scroll.hasClients) {
          _scroll.jumpTo(_scroll.position.maxScrollExtent);
        }
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final running = _job['running'] == true;
    final result = running
        ? 'running…'
        : (_job['stopped'] == true
              ? 'stopped'
              : (_job['code'] == 0
                    ? 'finished in ${_job['seconds']} s'
                    : 'failed (code ${_job['code']}) after ${_job['seconds']} s'));
    return Scaffold(
      appBar: AppBar(
        title: Text('${_job['name']}'),
        actions: [
          IconButton(
            tooltip: 'Copy output',
            icon: const Icon(Icons.copy),
            onPressed: () {
              Clipboard.setData(ClipboardData(text: _lines.join('\n')));
              _snack(context, 'Copied');
            },
          ),
        ],
      ),
      body: Column(
        children: [
          ListTile(
            leading: _jobIcon(_job),
            title: Text('${_job['project']}'),
            subtitle: Text(result),
            trailing: running
                ? FilledButton(
                    onPressed: () => _send('dev_stop'),
                    child: const Text('Stop'),
                  )
                : FilledButton.tonal(
                    onPressed: _thinking || _lines.isEmpty
                        ? null
                        : () {
                            if (_send('dev_explain')) {
                              setState(() => _thinking = true);
                            }
                          },
                    child: Text(_thinking ? 'Thinking…' : 'Explain 🧠'),
                  ),
          ),
          if (_why.isNotEmpty)
            ConstrainedBox(
              constraints: BoxConstraints(
                maxHeight: MediaQuery.sizeOf(context).height * 0.35,
              ),
              child: Card(
                margin: const EdgeInsets.all(12),
                child: SingleChildScrollView(
                  padding: const EdgeInsets.all(12),
                  child: SelectableText(_why),
                ),
              ),
            ),
          Expanded(
            child: Container(
              width: double.infinity,
              color: Colors.black,
              child: ListView.builder(
                controller: _scroll,
                padding: const EdgeInsets.all(10),
                itemCount: _lines.length,
                itemBuilder: (_, i) => Text(
                  _lines[i],
                  style: const TextStyle(
                    fontFamily: 'monospace',
                    fontSize: 11,
                    color: Color(0xFFD6E2FF),
                  ),
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }
}
