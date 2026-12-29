import 'dart:async';
import 'dart:math' as math;
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_pcm_sound/flutter_pcm_sound.dart';
import 'package:wakelock_plus/wakelock_plus.dart';

import 'connection.dart';

/// See (and optionally hear) the laptop's camera live - at home or away (Tailscale).
class CameraPage extends StatefulWidget {
  const CameraPage({super.key, required this.conn});
  final BotConnection conn;

  @override
  State<CameraPage> createState() => _CameraPageState();
}

class _CameraPageState extends State<CameraPage> {
  static const _rate = 16000;

  StreamSubscription<Uint8List>? _frameSub;
  StreamSubscription<Uint8List>? _audioSub;
  Timer? _noReply;
  Timer? _tick;

  bool _want = false; // you pressed Start
  bool _pcOn = false; // the laptop is streaming its camera
  bool _night = true;
  String _quality = 'medium'; // low / medium / high
  bool _sound = false; // also listen to the mic
  String _status = '';
  Uint8List? _frame;
  int _frames = 0;
  DateTime? _since;
  DateTime? _lastFrame;
  bool _audioReady = false;
  bool _wasOnline = false;
  bool _fit = true; // fit (letterbox) vs fill the screen

  // tiny audio jitter buffer (same idea as the Listen page)
  final List<Int16List> _pending = [];
  bool _prebuffering = true;
  final _clock = Stopwatch();
  double _fed = 0;
  double _head = 0.2;

  BotConnection get conn => widget.conn;

  @override
  void initState() {
    super.initState();
    conn.camState.addListener(_onPcState);
    conn.addListener(_onConn);
    _wasOnline = conn.online;
    _frameSub = conn.camFrames.listen(_onFrame);
    _audioSub = conn.audio.listen(_onAudio);
    _tick = Timer.periodic(const Duration(seconds: 1), (_) {
      if (mounted && _pcOn) setState(() {});
    });
    WakelockPlus.enable();
  }

  @override
  void dispose() {
    conn.camState.removeListener(_onPcState);
    conn.removeListener(_onConn);
    _frameSub?.cancel();
    _audioSub?.cancel();
    _tick?.cancel();
    _noReply?.cancel();
    if (_want) {
      conn.send({'type': 'cam_stop'});
      if (_sound) conn.send({'type': 'listen_stop'});
    }
    if (_audioReady) FlutterPcmSound.release().catchError((_) {});
    WakelockPlus.disable();
    super.dispose();
  }

  // ------------------------------------------------------------------ connection

  void _onConn() {
    final online = conn.online;
    if (online == _wasOnline || !mounted) return;
    _wasOnline = online;
    setState(() {
      _pcOn = false;
      if (_want)
        _status = online
            ? 'Reconnected, opening the camera again…'
            : 'Connection lost. Reconnecting…';
    });
    if (online && _want) _askPc();
  }

  void _onPcState() {
    final m = conn.camState.value;
    if (m == null || !mounted) return;
    _noReply?.cancel();
    setState(() {
      _pcOn = m['on'] == true && _want;
      final text = (m['message'] ?? '').toString();
      if (text.isNotEmpty) _status = text;
      if (m['quality'] != null) _quality = m['quality'].toString();
      if (m['night'] != null) _night = m['night'] == true;
      if (_pcOn) {
        _since ??= DateTime.now();
      } else {
        _since = null;
        if (m['on'] != true) _want = false;
      }
    });
  }

  void _askPc() {
    conn.send({'type': 'cam_start', 'quality': _quality, 'night': _night});
    if (_sound)
      conn.send({
        'type': 'listen_start',
        'gain': 1.0,
        'keep_lid': true,
        'auto': true,
        'denoise': 'normal',
      });
    _noReply?.cancel();
    _noReply = Timer(const Duration(seconds: 7), () {
      if (mounted && _want && !_pcOn) {
        setState(
          () => _status =
              'The laptop didn\'t answer. Is it awake and is BOT updated on the PC?',
        );
      }
    });
  }

  Future<void> _start() async {
    if (!conn.online) {
      setState(
        () => _status =
            'Not connected to the PC. Away from home? Turn on Tailscale on this phone.',
      );
      return;
    }
    HapticFeedback.mediumImpact();
    setState(() {
      _want = true;
      _frames = 0;
      _status = 'Opening the laptop camera…';
    });
    _askPc();
  }

  void _stop() {
    HapticFeedback.selectionClick();
    conn.send({'type': 'cam_stop'});
    if (_sound) conn.send({'type': 'listen_stop'});
    setState(() {
      _want = false;
      _pcOn = false;
      _since = null;
      _status = 'Camera off. (The light on the laptop goes out now.)';
    });
  }

  // ------------------------------------------------------------------ video

  void _onFrame(Uint8List jpeg) {
    if (!_want) return;
    _frames++;
    _lastFrame = DateTime.now();
    if (mounted) setState(() => _frame = jpeg);
  }

  // ------------------------------------------------------------------ sound (optional)

  Future<void> _toggleSound(bool on) async {
    setState(() => _sound = on);
    if (on) {
      if (!await _initAudio()) {
        setState(() => _sound = false);
        return;
      }
      _prebuffering = true;
      _pending.clear();
      if (_want)
        conn.send({
          'type': 'listen_start',
          'gain': 1.0,
          'keep_lid': true,
          'auto': true,
          'denoise': 'normal',
        });
    } else {
      conn.send({'type': 'listen_stop'});
    }
  }

  Future<bool> _initAudio() async {
    if (_audioReady) return true;
    try {
      await FlutterPcmSound.setup(sampleRate: _rate, channelCount: 1);
      await FlutterPcmSound.setFeedThreshold(_rate ~/ 20);
      _audioReady = true;
      return true;
    } catch (e) {
      if (mounted)
        setState(() => _status = 'Can\'t play sound on this phone: $e');
      return false;
    }
  }

  void _onAudio(Uint8List chunk) {
    if (!_sound || !_audioReady) return;
    final samples = Uint8List.fromList(chunk).buffer.asInt16List();
    if (_prebuffering) {
      _pending.add(samples);
      final have = _pending.fold<int>(0, (n, p) => n + p.length) / _rate;
      if (have < _head) return;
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
      _prebuffering = true;
      _pending
        ..clear()
        ..add(samples);
      return;
    }
    if (buffered > _head + 0.6) return;
    _feed(samples);
  }

  void _feed(Int16List s) {
    _fed += s.length / _rate;
    FlutterPcmSound.feed(PcmArrayInt16.fromList(s)).catchError((_) {});
  }

  // ------------------------------------------------------------------ UI

  void _setQuality(String q) {
    setState(() => _quality = q);
    if (_want) conn.send({'type': 'cam_start', 'quality': q, 'night': _night});
  }

  String _clockText(Duration d) {
    final m = (d.inMinutes % 60).toString().padLeft(2, '0');
    final s = (d.inSeconds % 60).toString().padLeft(2, '0');
    final h = d.inHours;
    return h > 0 ? '$h:$m:$s' : '$m:$s';
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final live = _want && _pcOn && _frame != null;
    final since = _since;
    final stale =
        _lastFrame != null &&
        DateTime.now().difference(_lastFrame!).inSeconds >= 3;
    return Scaffold(
      backgroundColor: Colors.black,
      appBar: AppBar(
        title: const Text('Laptop camera 📹'),
        backgroundColor: Colors.black,
        foregroundColor: Colors.white,
        actions: [
          if (live)
            IconButton(
              tooltip: _fit ? 'Fill screen' : 'Fit',
              icon: Icon(
                _fit ? Icons.fit_screen : Icons.crop_free,
                color: Colors.white,
              ),
              onPressed: () => setState(() => _fit = !_fit),
            ),
        ],
      ),
      body: Column(
        children: [
          Expanded(
            child: Stack(
              fit: StackFit.expand,
              children: [
                if (_frame != null)
                  Image.memory(
                    _frame!,
                    gaplessPlayback: true,
                    fit: _fit ? BoxFit.contain : BoxFit.cover,
                  )
                else
                  Center(
                    child: Column(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Icon(
                          _want ? Icons.hourglass_top : Icons.videocam_off,
                          color: Colors.white24,
                          size: 72,
                        ),
                        const SizedBox(height: 12),
                        Text(
                          _want ? 'Opening the camera…' : 'Camera is off',
                          style: const TextStyle(color: Colors.white38),
                        ),
                      ],
                    ),
                  ),
                if (live)
                  Positioned(
                    top: 10,
                    left: 10,
                    child: Container(
                      padding: const EdgeInsets.symmetric(
                        horizontal: 10,
                        vertical: 5,
                      ),
                      decoration: BoxDecoration(
                        color: Colors.black54,
                        borderRadius: BorderRadius.circular(20),
                      ),
                      child: Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          Container(
                            width: 9,
                            height: 9,
                            decoration: BoxDecoration(
                              color: stale ? Colors.orange : Colors.red,
                              shape: BoxShape.circle,
                            ),
                          ),
                          const SizedBox(width: 6),
                          Text(
                            stale ? 'reconnecting' : 'LIVE',
                            style: const TextStyle(
                              color: Colors.white,
                              fontSize: 12,
                              fontWeight: FontWeight.w700,
                            ),
                          ),
                          if (since != null) ...[
                            const SizedBox(width: 8),
                            Text(
                              _clockText(DateTime.now().difference(since)),
                              style: const TextStyle(
                                color: Colors.white70,
                                fontSize: 12,
                              ),
                            ),
                          ],
                        ],
                      ),
                    ),
                  ),
              ],
            ),
          ),
          _controls(cs, live),
        ],
      ),
    );
  }

  Widget _controls(ColorScheme cs, bool live) {
    return Container(
      color: const Color(0xFF14161C),
      padding: const EdgeInsets.fromLTRB(16, 12, 16, 20),
      child: SafeArea(
        top: false,
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            if (_status.isNotEmpty)
              Padding(
                padding: const EdgeInsets.only(bottom: 10),
                child: Text(
                  _status,
                  style: const TextStyle(color: Colors.white60, fontSize: 12),
                ),
              ),
            Row(
              children: [
                SizedBox(
                  width: 92,
                  height: 92,
                  child: GestureDetector(
                    onTap: _want ? _stop : _start,
                    child: AnimatedContainer(
                      duration: const Duration(milliseconds: 150),
                      decoration: BoxDecoration(
                        shape: BoxShape.circle,
                        color: live
                            ? Colors.red
                            : (_want ? Colors.orange : cs.primary),
                      ),
                      child: Column(
                        mainAxisAlignment: MainAxisAlignment.center,
                        children: [
                          Icon(
                            _want ? Icons.stop : Icons.videocam,
                            color: Colors.white,
                            size: 30,
                          ),
                          const SizedBox(height: 2),
                          Text(
                            _want ? 'Stop' : 'Watch',
                            style: const TextStyle(
                              color: Colors.white,
                              fontWeight: FontWeight.w700,
                            ),
                          ),
                        ],
                      ),
                    ),
                  ),
                ),
                const SizedBox(width: 16),
                Expanded(
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      SegmentedButton<String>(
                        style: const ButtonStyle(
                          visualDensity: VisualDensity.compact,
                        ),
                        segments: const [
                          ButtonSegment(
                            value: 'low',
                            label: Text('Data saver'),
                          ),
                          ButtonSegment(value: 'medium', label: Text('Normal')),
                          ButtonSegment(value: 'high', label: Text('HD')),
                        ],
                        selected: {_quality},
                        onSelectionChanged: (v) => _setQuality(v.first),
                      ),
                      const SizedBox(height: 2),
                      Text(
                        _quality == 'high'
                            ? 'HD 720p · uses the most data'
                            : (_quality == 'low'
                                  ? 'Smoothest on a weak/mobile connection'
                                  : 'Good balance'),
                        style: const TextStyle(
                          color: Colors.white38,
                          fontSize: 11,
                        ),
                      ),
                    ],
                  ),
                ),
              ],
            ),
            const SizedBox(height: 6),
            SwitchListTile(
              dense: true,
              contentPadding: EdgeInsets.zero,
              activeThumbColor: cs.primary,
              title: const Text(
                'Hear the room too',
                style: TextStyle(color: Colors.white),
              ),
              subtitle: const Text(
                'Adds live sound from the laptop mic',
                style: TextStyle(color: Colors.white38, fontSize: 12),
              ),
              value: _sound,
              onChanged: _toggleSound,
            ),
            SwitchListTile(
              dense: true,
              contentPadding: EdgeInsets.zero,
              activeThumbColor: cs.primary,
              title: const Text(
                'Night boost',
                style: TextStyle(color: Colors.white),
              ),
              subtitle: const Text(
                'Brightens a dark room (a little grainy)',
                style: TextStyle(color: Colors.white38, fontSize: 12),
              ),
              value: _night,
              onChanged: (v) {
                setState(() => _night = v);
                if (_want) conn.send({'type': 'cam_night', 'on': v});
              },
            ),
            const SizedBox(height: 4),
            const Text(
              '💡 The laptop\'s camera light stays ON the whole time it\'s watching — that\'s built into the '
              'hardware and can\'t be switched off. For no light, use "Listen to laptop" (sound only).',
              style: TextStyle(color: Colors.white38, fontSize: 11),
            ),
          ],
        ),
      ),
    );
  }
}
