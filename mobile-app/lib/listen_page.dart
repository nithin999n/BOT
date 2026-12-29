import 'dart:async';
import 'dart:io';
import 'dart:math' as math;
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_pcm_sound/flutter_pcm_sound.dart';
import 'package:wakelock_plus/wakelock_plus.dart';

import 'connection.dart';

/// Hear what the laptop's microphone hears, live - at home or away (Tailscale), even with the lid closed.
class ListenPage extends StatefulWidget {
  const ListenPage({super.key, required this.conn});
  final BotConnection conn;

  @override
  State<ListenPage> createState() => _ListenPageState();
}

class _ListenPageState extends State<ListenPage> {
  static const _rate = 16000;
  double _head = 0.2; // seconds collected before playing; grows if the connection keeps stuttering
  double get _maxDelay => _head + 0.6; // if we fall further behind, skip ahead so it stays live
  int _dropouts = 0;

  StreamSubscription<Uint8List>? _sub;
  Timer? _noReply;
  Timer? _tick;
  bool _want = false; // you pressed Start
  bool _pcOn = false; // the laptop is streaming its mic
  bool _keepLid = true;
  bool _auto = true;
  String _denoise = 'normal'; // noise cancelling on the laptop: off / normal / strong
  double _gain = 1.0;
  double _level = 0;
  String _status = '';
  String _mic = '';
  DateTime? _since;
  DateTime? _lastSound;
  bool _audioReady = false;
  bool _wasOnline = false;

  // jitter buffer: collect a little before playing, so small network hiccups don't crackle
  final List<Int16List> _pending = [];
  bool _prebuffering = true;
  final _clock = Stopwatch();
  double _fed = 0; // seconds of sound handed to the speaker since _clock started

  // recording to the phone
  RandomAccessFile? _wav;
  String? _wavPath;
  int _wavBytes = 0;

  BotConnection get conn => widget.conn;

  @override
  void initState() {
    super.initState();
    conn.listenState.addListener(_onPcState);
    conn.addListener(_onConn);
    _wasOnline = conn.online;
    _sub = conn.audio.listen(_onAudio);
    _tick = Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted && (_pcOn || _wav != null)) setState(() {});
    });
    WakelockPlus.enable();
  }

  @override
  void dispose() {
    conn.listenState.removeListener(_onPcState);
    conn.removeListener(_onConn);
    _sub?.cancel();
    _tick?.cancel();
    _noReply?.cancel();
    if (_want) conn.send({'type': 'listen_stop'});
    _closeWav();
    if (_audioReady) FlutterPcmSound.release().catchError((_) {});
    WakelockPlus.disable();
    super.dispose();
  }

  // ------------------------------------------------------------------ connection

  /// Wi-Fi blip / switched to mobile data: when we're back, ask the laptop again.
  void _onConn() {
    final online = conn.online;
    if (online == _wasOnline || !mounted) return;
    _wasOnline = online;
    setState(() {
      _pcOn = false;
      _prebuffering = true;
      _pending.clear();
      if (_want) _status = online ? 'Reconnected, listening again…' : 'Connection lost. Reconnecting…';
    });
    if (online && _want) _askPc();
  }

  void _onPcState() {
    final m = conn.listenState.value;
    if (m == null || !mounted) return;
    _noReply?.cancel();
    setState(() {
      _pcOn = m['on'] == true && _want;
      final text = (m['message'] ?? '').toString();
      if (text.isNotEmpty) _status = text;
      final mic = (m['mic'] ?? '').toString();
      if (mic.isNotEmpty) _mic = mic;
      if (_pcOn) {
        _since ??= DateTime.now();
      } else {
        _since = null;
        if (m['on'] != true) _want = false;
      }
    });
  }

  void _askPc() {
    conn.send({'type': 'listen_start', 'gain': _gain, 'keep_lid': _keepLid, 'auto': _auto, 'denoise': _denoise});
    _noReply?.cancel();
    _noReply = Timer(const Duration(seconds: 6), () {
      if (mounted && _want && !_pcOn) {
        setState(() => _status = 'The laptop didn\'t answer. Is it awake and is BOT updated on the PC?');
      }
    });
  }

  Future<bool> _initAudio() async {
    if (_audioReady) return true;
    try {
      await FlutterPcmSound.setup(sampleRate: _rate, channelCount: 1);
      await FlutterPcmSound.setFeedThreshold(_rate ~/ 20);
      _audioReady = true;
      return true;
    } catch (e) {
      if (mounted) setState(() => _status = 'Can\'t play sound on this phone: $e');
      return false;
    }
  }

  Future<void> _start() async {
    if (!conn.online) {
      setState(() => _status = 'Not connected to the PC. Away from home? Turn on Tailscale on this phone.');
      return;
    }
    if (!await _initAudio()) return;
    HapticFeedback.mediumImpact();
    setState(() {
      _want = true;
      _status = 'Connecting to the laptop\'s microphone…';
      _prebuffering = true;
      _pending.clear();
    });
    _askPc();
  }

  void _stop() {
    HapticFeedback.selectionClick();
    conn.send({'type': 'listen_stop'});
    _stopRecording();
    setState(() {
      _want = false;
      _pcOn = false;
      _since = null;
      _level = 0;
      _pending.clear();
      _prebuffering = true;
      _status = 'Stopped. The laptop\'s lid setting is back to normal.';
    });
  }

  // ------------------------------------------------------------------ sound

  void _onAudio(Uint8List chunk) {
    if (!_want) return;
    final samples = Uint8List.fromList(chunk).buffer.asInt16List(); // copy = aligned
    var sum = 0.0;
    var n = 0;
    for (var i = 0; i < samples.length; i += 4) {
      final v = samples[i] / 32768.0;
      sum += v * v;
      n++;
    }
    final level = (math.sqrt(sum / math.max(1, n)) * 3).clamp(0.0, 1.0);
    if (level > 0.12) _lastSound = DateTime.now();
    final wav = _wav;
    if (wav != null) {
      try {
        wav.writeFromSync(chunk);
        _wavBytes += chunk.length;
      } catch (_) {
        _stopRecording();
      }
    }
    if (_audioReady) _play(samples);
    if (mounted && (level - _level).abs() > 0.03) setState(() => _level = level);
  }

  void _play(Int16List samples) {
    if (_prebuffering) {
      _pending.add(samples);
      final have = _pending.fold<int>(0, (n, p) => n + p.length) / _rate;
      if (have < _head) return; // small head start so hiccups don't crackle
      _prebuffering = false;
      _clock
        ..reset()
        ..start();
      _fed = 0;
      for (final p in _pending) {
        _feed(p);
      }
      _pending.clear();
      return;
    }
    final buffered = _fed - _clock.elapsedMilliseconds / 1000.0;
    if (buffered < 0) {
      // ran dry (network hiccup): build a head start again, a bit bigger each time it keeps happening
      _dropouts++;
      if (_head < 0.6) _head = math.min(0.6, _head + 0.1);
      _prebuffering = true;
      _pending
        ..clear()
        ..add(samples);
      return;
    }
    if (buffered > _maxDelay) return; // too far behind: skip this bit so it stays live
    _feed(samples);
  }

  void _feed(Int16List s) {
    _fed += s.length / _rate;
    FlutterPcmSound.feed(PcmArrayInt16.fromList(s)).catchError((_) {});
  }

  // ------------------------------------------------------------------ recording

  Future<void> _toggleRecording() async {
    if (_wav != null) {
      _stopRecording();
      return;
    }
    final now = DateTime.now();
    String two(int v) => v.toString().padLeft(2, '0');
    final name = 'laptop-${now.year}${two(now.month)}${two(now.day)}-${two(now.hour)}${two(now.minute)}${two(now.second)}.wav';
    for (final base in const [
      '/storage/emulated/0/Download/BOT',
      '/storage/emulated/0/Android/data/com.botremote.bot_app/files/BOT',
    ]) {
      try {
        final dir = Directory(base)..createSync(recursive: true);
        final path = '${dir.path}/$name';
        final f = File(path).openSync(mode: FileMode.write);
        f.writeFromSync(_wavHeader(0));
        setState(() {
          _wav = f;
          _wavPath = path;
          _wavBytes = 0;
          _status = 'Recording… it will be saved in Download/BOT';
        });
        return;
      } catch (_) {
        continue;
      }
    }
    setState(() => _status = 'Couldn\'t save a recording on this phone.');
  }

  void _stopRecording() {
    final path = _closeWav();
    if (path != null && mounted) {
      setState(() => _status = 'Saved recording: ${path.split('/').last} (in Download/BOT) ✅');
    }
  }

  /// Finish the WAV file (write the real sizes into its header). Returns its path.
  String? _closeWav() {
    final f = _wav;
    if (f == null) return null;
    _wav = null;
    try {
      f.setPositionSync(0);
      f.writeFromSync(_wavHeader(_wavBytes));
      f.closeSync();
    } catch (_) {}
    return _wavPath;
  }

  Uint8List _wavHeader(int dataLen) {
    final b = ByteData(44);
    void tag(int o, String t) {
      for (var i = 0; i < 4; i++) {
        b.setUint8(o + i, t.codeUnitAt(i));
      }
    }

    tag(0, 'RIFF');
    b.setUint32(4, 36 + dataLen, Endian.little);
    tag(8, 'WAVE');
    tag(12, 'fmt ');
    b.setUint32(16, 16, Endian.little);
    b.setUint16(20, 1, Endian.little); // PCM
    b.setUint16(22, 1, Endian.little); // mono
    b.setUint32(24, _rate, Endian.little);
    b.setUint32(28, _rate * 2, Endian.little);
    b.setUint16(32, 2, Endian.little);
    b.setUint16(34, 16, Endian.little);
    tag(36, 'data');
    b.setUint32(40, dataLen, Endian.little);
    return b.buffer.asUint8List();
  }

  // ------------------------------------------------------------------ UI

  String _clockText(Duration d) {
    final h = d.inHours;
    final m = (d.inMinutes % 60).toString().padLeft(2, '0');
    final s = (d.inSeconds % 60).toString().padLeft(2, '0');
    return h > 0 ? '$h:$m:$s' : '$m:$s';
  }

  String _timeOfDay(DateTime t) {
    final h = t.hour % 12 == 0 ? 12 : t.hour % 12;
    return '$h:${t.minute.toString().padLeft(2, '0')} ${t.hour < 12 ? 'AM' : 'PM'}';
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final live = _want && _pcOn;
    final since = _since;
    final last = _lastSound;
    return Scaffold(
      appBar: AppBar(title: const Text('Listen to laptop 🎧')),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          Text(
            'Hear what\'s happening around your laptop, live. Works at home and when you\'re away '
            '(with Tailscale on), even with the laptop\'s lid closed.',
            textAlign: TextAlign.center,
            style: TextStyle(color: cs.onSurfaceVariant),
          ),
          const SizedBox(height: 24),
          Center(
            child: GestureDetector(
              onTap: _want ? _stop : _start,
              child: AnimatedContainer(
                duration: const Duration(milliseconds: 120),
                width: 190 + (live ? _level * 40 : 0),
                height: 190 + (live ? _level * 40 : 0),
                decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  color: live ? Colors.green : (_want ? cs.tertiaryContainer : cs.primaryContainer),
                  boxShadow: [
                    if (live) BoxShadow(color: Colors.green.withValues(alpha: 0.45), blurRadius: 30 + _level * 40, spreadRadius: 4),
                  ],
                ),
                child: Column(mainAxisAlignment: MainAxisAlignment.center, children: [
                  Icon(live ? Icons.hearing : Icons.hearing_disabled, size: 64, color: live ? Colors.white : cs.onPrimaryContainer),
                  const SizedBox(height: 6),
                  Text(
                    live ? 'Listening' : (_want ? 'Connecting…' : 'Start listening'),
                    style: TextStyle(fontSize: 17, fontWeight: FontWeight.w700, color: live ? Colors.white : cs.onPrimaryContainer),
                  ),
                  if (live && since != null)
                    Text(_clockText(DateTime.now().difference(since)), style: const TextStyle(color: Colors.white70)),
                  if (_want) Text('tap to stop', style: TextStyle(fontSize: 12, color: live ? Colors.white70 : cs.onPrimaryContainer)),
                ]),
              ),
            ),
          ),
          const SizedBox(height: 20),
          ClipRRect(
            borderRadius: BorderRadius.circular(6),
            child: LinearProgressIndicator(
              value: live ? _level : 0,
              minHeight: 8,
              color: Colors.green,
              backgroundColor: cs.surfaceContainerHighest,
            ),
          ),
          const SizedBox(height: 6),
          Text(
            live
                ? '${last == null ? 'Quiet so far 🤫' : 'Last sound: ${_timeOfDay(last)}'}'
                    '${_dropouts > 2 ? ' · weak connection, buffering ${(_head * 1000).round()} ms' : ''}'
                : (_mic.isEmpty ? '' : 'Mic: $_mic'),
            textAlign: TextAlign.center,
            style: TextStyle(color: cs.onSurfaceVariant, fontSize: 12),
          ),
          const SizedBox(height: 8),
          SwitchListTile(
            contentPadding: EdgeInsets.zero,
            title: const Text('Keep listening when the lid is closed'),
            subtitle: const Text('While you listen, closing the lid won\'t put the laptop to sleep. '
                'It goes back to normal when you stop.'),
            value: _keepLid,
            onChanged: (v) {
              setState(() => _keepLid = v);
              if (_want) conn.send({'type': 'listen_lid', 'on': v});
            },
          ),
          SwitchListTile(
            contentPadding: EdgeInsets.zero,
            title: const Text('Auto volume'),
            subtitle: const Text('Makes quiet rooms louder, keeps loud sounds from blasting'),
            value: _auto,
            onChanged: (v) {
              setState(() => _auto = v);
              conn.send({'type': 'listen_gain', 'value': _gain, 'auto': v, 'denoise': _denoise});
            },
          ),
          const SizedBox(height: 4),
          Text('Noise cancelling', style: TextStyle(fontWeight: FontWeight.w600, color: cs.onSurface)),
          const SizedBox(height: 6),
          SegmentedButton<String>(
            segments: const [
              ButtonSegment(value: 'off', label: Text('Off')),
              ButtonSegment(value: 'normal', icon: Icon(Icons.noise_aware), label: Text('Normal')),
              ButtonSegment(value: 'strong', icon: Icon(Icons.noise_control_off), label: Text('Strong')),
            ],
            selected: {_denoise},
            onSelectionChanged: (v) {
              setState(() => _denoise = v.first);
              conn.send({'type': 'listen_gain', 'value': _gain, 'auto': _auto, 'denoise': _denoise});
            },
          ),
          const SizedBox(height: 4),
          Text(
            _denoise == 'strong'
                ? 'Strong: removes more noise, voices sound a little thinner'
                : (_denoise == 'normal'
                    ? 'Normal: removes fan hiss, hum and buzz, keeps every real sound'
                    : 'Off: the raw sound from the laptop mic'),
            style: TextStyle(color: cs.onSurfaceVariant, fontSize: 12),
          ),
          const SizedBox(height: 8),
          Row(children: [
            const Icon(Icons.volume_down),
            Expanded(
              child: Slider(
                value: _gain,
                min: 0.25,
                max: 4,
                divisions: 15,
                label: '${_gain.toStringAsFixed(2)}×',
                onChanged: (v) => setState(() => _gain = v),
                onChangeEnd: (v) => conn.send({'type': 'listen_gain', 'value': v, 'auto': _auto, 'denoise': _denoise}),
              ),
            ),
            const Icon(Icons.volume_up),
          ]),
          const SizedBox(height: 6),
          OutlinedButton.icon(
            onPressed: live || _wav != null ? _toggleRecording : null,
            icon: Icon(_wav != null ? Icons.stop_circle : Icons.fiber_manual_record, color: Colors.redAccent),
            label: Text(_wav != null
                ? 'Stop recording (${_clockText(Duration(milliseconds: _wavBytes * 1000 ~/ (_rate * 2)))})'
                : 'Record to phone'),
          ),
          const SizedBox(height: 12),
          if (_status.isNotEmpty)
            Card(
              child: Padding(
                padding: const EdgeInsets.all(14),
                child: Row(children: [
                  Icon(live ? Icons.check_circle : Icons.info_outline, color: live ? Colors.green : cs.primary),
                  const SizedBox(width: 10),
                  Expanded(child: Text(_status)),
                ]),
              ),
            ),
          Card(
            color: cs.secondaryContainer,
            child: const Padding(
              padding: EdgeInsets.all(14),
              child: Text(
                'Good to know 💡\n'
                '• Start listening BEFORE you close the lid. If the laptop is already asleep, the phone can\'t wake it.\n'
                '• Away from home: turn on Tailscale on this phone, then open BOT.\n'
                '• Keep this screen open while you listen.\n'
                '• Some laptops switch their microphone off when the lid is shut (privacy hardware). '
                'If you hear nothing with the lid closed, open it a little.\n'
                '• The laptop stays awake while you listen, so don\'t pack it in a bag.',
              ),
            ),
          ),
        ],
      ),
    );
  }
}
