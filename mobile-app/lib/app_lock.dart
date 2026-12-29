import 'package:flutter/material.dart';
import 'package:local_auth/local_auth.dart';
import 'package:shared_preferences/shared_preferences.dart';

final _auth = LocalAuthentication();

/// Fingerprint lock on / off (kept on this phone only).
final appLockOn = ValueNotifier<bool>(false);
bool _asking = false;

/// Ask for the fingerprint, face or the phone's own PIN. Returns null if this phone has no screen lock.
Future<bool?> _askOwner(String reason) async {
  if (_asking) return false;
  _asking = true;
  try {
    if (!await _auth.isDeviceSupported()) return null;
    return await _auth.authenticate(
      localizedReason: reason,
      persistAcrossBackgrounding: true,
    );
  } on LocalAuthException catch (e) {
    return e.code == LocalAuthExceptionCode.noCredentialsSet ? null : false;
  } catch (_) {
    return false;
  } finally {
    _asking = false;
  }
}

/// Switch the lock (needs your fingerprint both ways). Returns a message if it didn't work.
Future<String?> setAppLock(bool on) async {
  final ok = await _askOwner(
    on ? 'Lock BOT with your fingerprint' : 'Switch the fingerprint lock off',
  );
  if (ok == null)
    return 'Set a screen lock or fingerprint on this phone first.';
  if (!ok) return 'Not confirmed, nothing changed.';
  final p = await SharedPreferences.getInstance();
  await p.setBool('appLock', on);
  appLockOn.value = on;
  return null;
}

/// Covers the whole app until you unlock it; locks again after a minute in the background.
class AppLock extends StatefulWidget {
  const AppLock({super.key, required this.child});
  final Widget child;

  @override
  State<AppLock> createState() => _AppLockState();
}

class _AppLockState extends State<AppLock> with WidgetsBindingObserver {
  bool _loaded = false;
  bool _locked = false;
  DateTime? _left;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _load();
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  Future<void> _load() async {
    final p = await SharedPreferences.getInstance();
    appLockOn.value = p.getBool('appLock') ?? false;
    if (!mounted) return;
    setState(() {
      _loaded = true;
      _locked = appLockOn.value;
    });
    if (_locked) _unlock();
  }

  Future<void> _unlock() async {
    final ok = await _askOwner('Unlock BOT');
    // null = the phone's screen lock was removed: there is nothing left to check against
    if (mounted && ok != false) setState(() => _locked = false);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.paused) {
      _left ??= DateTime.now();
    } else if (state == AppLifecycleState.resumed) {
      final left = _left;
      _left = null;
      if (appLockOn.value &&
          !_locked &&
          !_asking &&
          left != null &&
          DateTime.now().difference(left).inSeconds >= 60) {
        setState(() => _locked = true);
        _unlock();
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final covered = _locked || !_loaded;
    return Stack(
      children: [
        ExcludeFocus(
          excluding: covered,
          child: ExcludeSemantics(excluding: covered, child: widget.child),
        ),
        if (covered)
          Positioned.fill(
            child: Material(
              color: const Color(0xFF070C1C),
              child: !_loaded
                  ? const SizedBox()
                  : Center(
                      child: Column(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          const Icon(Icons.lock, size: 64),
                          const SizedBox(height: 12),
                          const Text('BOT is locked'),
                          const SizedBox(height: 20),
                          FilledButton.icon(
                            onPressed: _unlock,
                            icon: const Icon(Icons.fingerprint),
                            label: const Text('Unlock'),
                          ),
                        ],
                      ),
                    ),
            ),
          ),
      ],
    );
  }
}
