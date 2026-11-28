import 'dart:async';
import 'dart:math' as math;
import 'dart:typed_data';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:record/record.dart';
import 'package:wakelock_plus/wakelock_plus.dart';

import 'connection.dart';

/// Talk into the phone, hear it on the laptop (walkie-talkie), or use the phone as the laptop's microphone.
class PhoneMicPage extends StatefulWidget {
  const PhoneMicPage({super.key, required this.conn});
  final BotConnection conn;

  @override
  State<PhoneMicPage> createState() => _PhoneMicPageState();
}

class _PhoneMicPageState extends State<PhoneMicPage> {
  static const _rate = 16000;
  final _rec = AudioRecorder();
  StreamSubscription<Uint8List>? _audio;
  Timer? _noReply;
  String _mode = 'speaker'; // 'speaker' = laptop speakers, 'mic' = laptop microphone (VB-CABLE)
  bool _pcOn = false; // the PC is ready to play our voice
  bool _asked = false; // waiting for the PC's answer
  bool _holding = false; // push-to-talk pressed
  bool _live = false; // "keep mic on"
  bool _micReady = false;
  double _level = 0;
  double _gain = 1.5;
  String _status = '';
  bool? _cable;
  bool _wasOnline = false;

  BotConnection get conn => widget.conn;
  bool get _sending => _holding || _live;

  @override
  void initState() {
    super.initState();
    conn.micState.addListener(_onPcState);
    conn.addListener(_onConn);
    _wasOnline = conn.online;
    WakelockPlus.enable(); // the mic stops if the screen turns off
    _askPc();
  }

  @override
  void dispose() {
    conn.micState.removeListener(_onPcState);
    conn.removeListener(_onConn);
    _noReply?.cancel();
    _audio?.cancel();
    _rec.stop().catchError((_) => null).whenComplete(_rec.dispose);
    conn.send({'type': 'mic_stop'});
    WakelockPlus.disable();
    super.dispose();
  }

  /// Reconnected (Wi-Fi blip): the PC forgot us, so open the laptop side again.
  void _onConn() {
    final online = conn.online;
    if (online == _wasOnline || !mounted) return;
    _wasOnline = online;
    setState(() {
      _pcOn = false;
      _status = online ? '' : 'Not connected to the PC';
    });
    if (online) _askPc();
  }

  void _onPcState() {
    final m = conn.micState.value;
    if (m == null || !mounted) return;
    _noReply?.cancel();
    setState(() {
      _asked = false;
      _pcOn = m['on'] == true;
      if (m['cable'] is bool) _cable = m['cable'] as bool;
      final text = (m['message'] ?? '').toString();
      if (text.isNotEmpty) _status = text;
      if (!_pcOn) _live = false;
    });
  }

  void _askPc() {
    if (!conn.online) {
      setState(() => _status = 'Not connected to the PC');
      return;
    }
    _asked = true;
    conn.send({'type': 'mic_start', 'mode': _mode, 'rate': _rate, 'gain': _gain});
    _noReply?.cancel();
    _noReply = Timer(const Duration(seconds: 4), () {
      if (mounted && _asked) {
        setState(() {
          _asked = false;
          _status = 'The PC didn\'t answer. Update BOT on the PC (it needs the new version) and try again.';
        });
      }
    });
  }

  Future<bool> _ensureMic() async {
    if (_micReady) return true;
    try {
      if (!await _rec.hasPermission()) {
        if (mounted) setState(() => _status = 'Please allow the microphone for BOT 🎙️');
        return false;
      }
      final stream = await _rec.startStream(const RecordConfig(
        encoder: AudioEncoder.pcm16bits,
        sampleRate: _rate,
        numChannels: 1,
        autoGain: true,
        echoCancel: true,
        noiseSuppress: true,
      ));
      _audio = stream.listen(_onAudio, onError: (_) {
        _micReady = false;
        if (mounted) setState(() => _status = 'The phone mic stopped. Tap to try again.');
      }, onDone: () {
        _micReady = false;
        _audio = null;
      });
      _micReady = true;
      return true;
    } catch (e) {
      if (mounted) setState(() => _status = 'Can\'t open the phone mic: $e');
      return false;
    }
  }

  void _onAudio(Uint8List data) {
    // how loud (for the meter)
    final bd = ByteData.sublistView(data);
    var sum = 0.0;
    final n = data.lengthInBytes ~/ 2;
    for (var i = 0; i < n; i += 4) {
      final v = bd.getInt16(i * 2, Endian.little) / 32768.0;
      sum += v * v;
    }
    final rms = n > 0 ? math.sqrt(sum / (n / 4).ceil()) : 0.0;
    final level = (rms * 4).clamp(0.0, 1.0);
    if (_sending && _pcOn) conn.sendBytes(data);
    if (mounted && (level - _level).abs() > 0.02) setState(() => _level = level);
  }

  Future<void> _talk(bool down) async {
    if (down) {
      HapticFeedback.mediumImpact();
      setState(() => _holding = true);
      if (!await _ensureMic()) {
        if (mounted) setState(() => _holding = false);
        return;
      }
      if (!_pcOn && !_asked) _askPc();
    } else {
      HapticFeedback.selectionClick();
      setState(() => _holding = false);
    }
  }

  Future<void> _setLive(bool on) async {
    if (on && !await _ensureMic()) return;
    if (on && !_pcOn && !_asked) _askPc();
    HapticFeedback.selectionClick();
    setState(() => _live = on);
  }

  void _setMode(String mode) {
    if (mode == _mode) return;
    setState(() {
      _mode = mode;
      _status = '';
      _pcOn = false;
      if (mode == 'mic') _live = false;
    });
    _askPc();
  }

  @override
  Widget build(BuildContext context) {
    final cs = Theme.of(context).colorScheme;
    final on = _sending && _pcOn;
    return Scaffold(
      appBar: AppBar(title: const Text('Talk through laptop 🎙️')),
      body: ListView(
        padding: const EdgeInsets.all(16),
        children: [
          SegmentedButton<String>(
            segments: const [
              ButtonSegment(value: 'speaker', icon: Icon(Icons.volume_up), label: Text('Laptop speakers')),
              ButtonSegment(value: 'mic', icon: Icon(Icons.mic_external_on), label: Text('Laptop mic')),
            ],
            selected: {_mode},
            onSelectionChanged: (s) => _setMode(s.first),
          ),
          const SizedBox(height: 10),
          Text(
            _mode == 'speaker'
                ? 'Your voice comes out of the laptop\'s speakers. Great for calling someone in the other room 📢'
                : 'Your phone becomes the laptop\'s microphone for Google Meet, Zoom, Discord or recording. '
                    'In that app, choose "CABLE Output" as the microphone.',
            textAlign: TextAlign.center,
            style: TextStyle(color: cs.onSurfaceVariant),
          ),
          const SizedBox(height: 28),
          Center(
            child: Listener(
              onPointerDown: (_) => _talk(true),
              onPointerUp: (_) => _talk(false),
              onPointerCancel: (_) => _talk(false),
              child: AnimatedContainer(
                duration: const Duration(milliseconds: 120),
                width: 190 + _level * (on ? 40 : 0),
                height: 190 + _level * (on ? 40 : 0),
                decoration: BoxDecoration(
                  shape: BoxShape.circle,
                  color: on ? Colors.redAccent : cs.primaryContainer,
                  boxShadow: [
                    if (on)
                      BoxShadow(color: Colors.redAccent.withValues(alpha: 0.45), blurRadius: 30 + _level * 40, spreadRadius: 4),
                  ],
                ),
                child: Column(mainAxisAlignment: MainAxisAlignment.center, children: [
                  Icon(on ? Icons.mic : Icons.mic_none, size: 64, color: on ? Colors.white : cs.onPrimaryContainer),
                  const SizedBox(height: 6),
                  Text(
                    _live ? 'Mic is on' : (_holding ? 'Talking…' : 'Hold to talk'),
                    style: TextStyle(
                        fontSize: 17, fontWeight: FontWeight.w700, color: on ? Colors.white : cs.onPrimaryContainer),
                  ),
                ]),
              ),
            ),
          ),
          const SizedBox(height: 20),
          ClipRRect(
            borderRadius: BorderRadius.circular(6),
            child: LinearProgressIndicator(
              value: _micReady ? _level : 0,
              minHeight: 8,
              color: on ? Colors.redAccent : cs.primary,
              backgroundColor: cs.surfaceContainerHighest,
            ),
          ),
          const SizedBox(height: 8),
          SwitchListTile(
            contentPadding: EdgeInsets.zero,
            title: const Text('Keep mic on'),
            subtitle: const Text('No need to hold the button (best for calls)'),
            value: _live,
            onChanged: _setLive,
          ),
          Row(children: [
            const Icon(Icons.volume_down),
            Expanded(
              child: Slider(
                value: _gain,
                min: 0.5,
                max: 4,
                divisions: 7,
                label: '${_gain.toStringAsFixed(1)}×',
                onChanged: (v) => setState(() => _gain = v),
                onChangeEnd: (v) => conn.send({'type': 'mic_gain', 'value': v}),
              ),
            ),
            const Icon(Icons.volume_up),
          ]),
          Text('Loudness on the laptop', textAlign: TextAlign.center, style: TextStyle(color: cs.onSurfaceVariant, fontSize: 12)),
          const SizedBox(height: 16),
          if (_status.isNotEmpty)
            Card(
              child: Padding(
                padding: const EdgeInsets.all(14),
                child: Row(children: [
                  Icon(_pcOn ? Icons.check_circle : Icons.info_outline, color: _pcOn ? Colors.green : cs.primary),
                  const SizedBox(width: 10),
                  Expanded(child: Text(_status)),
                ]),
              ),
            ),
          if (_mode == 'mic' && _cable == false)
            Card(
              color: cs.secondaryContainer,
              child: const Padding(
                padding: EdgeInsets.all(14),
                child: Text(
                  'One-time setup on the PC 🛠️\n'
                  '1. Open vb-audio.com/Cable on the laptop and download "VB-CABLE Driver" (free).\n'
                  '2. Unzip it, right-click VBCABLE_Setup_x64 → Run as administrator → Install.\n'
                  '3. Restart the laptop, then come back here.',
                ),
              ),
            ),
          const SizedBox(height: 8),
          Text(
            _mode == 'speaker'
                ? 'Tip: keep the phone a little away from the laptop, or it may squeal 🙉'
                : 'Tip: keep this screen open during the call. Your voice goes to the laptop with a tiny delay.',
            textAlign: TextAlign.center,
            style: TextStyle(color: cs.onSurfaceVariant, fontSize: 12),
          ),
        ],
      ),
    );
  }
}
