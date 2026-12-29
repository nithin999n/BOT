"""
Run after `flutter create` (CI does this). Adds the permissions BOT needs to
android/app/src/main/AndroidManifest.xml and names the app "BOT".
"""
import pathlib
import re
import sys

manifest = pathlib.Path("android/app/src/main/AndroidManifest.xml")
s = manifest.read_text(encoding="utf-8")

PERMISSIONS = [
    "android.permission.INTERNET",
    "android.permission.RECORD_AUDIO",
    "android.permission.ACCESS_NETWORK_STATE",
    "android.permission.ACCESS_WIFI_STATE",
    "android.permission.USE_BIOMETRIC",
]
SPEECH_QUERY = """    <queries>
        <intent>
            <action android:name="android.speech.RecognitionService" />
        </intent>
    </queries>
"""

if "usesCleartextTraffic" not in s:  # LAN uses plain ws:// on your own Wi-Fi
    s = s.replace("<application", '<application\n        android:usesCleartextTraffic="true"', 1)

s = re.sub(r'android:label="[^"]*"', 'android:label="BOT"', s, count=1)

for perm in PERMISSIONS:
    if perm not in s:
        s = s.replace("<application", f'<uses-permission android:name="{perm}" />\n    <application', 1)

if "android.speech.RecognitionService" not in s:
    s = s.replace("</manifest>", SPEECH_QUERY + "</manifest>", 1)

manifest.write_text(s, encoding="utf-8")
print(s)
if "RECORD_AUDIO" not in s or "RecognitionService" not in s:
    sys.exit("patching AndroidManifest.xml failed")

# The fingerprint prompt (local_auth) needs a FragmentActivity and an AppCompat theme.
activities = list(pathlib.Path("android/app/src/main").rglob("MainActivity.kt"))
if not activities:
    sys.exit("MainActivity.kt not found")
for f in activities:
    k = f.read_text(encoding="utf-8")
    k = re.sub(r"\bFlutterActivity\b", "FlutterFragmentActivity", k)
    f.write_text(k, encoding="utf-8")
    print(f"--- {f}\n{k}")
    if "FlutterFragmentActivity()" not in k:
        sys.exit("patching MainActivity.kt failed")
for f in pathlib.Path("android/app/src/main/res").glob("values*/styles.xml"):
    x = f.read_text(encoding="utf-8")
    x = re.sub(r'(<style name="LaunchTheme" parent=")[^"]*"', r'\1Theme.AppCompat.DayNight.NoActionBar"', x)
    f.write_text(x, encoding="utf-8")

# Some plugins (e.g. flutter_pcm_sound) still compile against an old Android SDK, but the AndroidX
# libraries they pull in need 34+. Make every Android library plugin compile against a current SDK.
FORCE_SDK = 36
KTS = f"""
// BOT: compile all Android library plugins against SDK {FORCE_SDK} (old plugins pin an old one)
subprojects {{
    val botForceSdk = {{
        val ext = extensions.findByName("android")
        if (ext != null && plugins.hasPlugin("com.android.library")) {{
            try {{
                ext.javaClass.getMethod("setCompileSdk", Int::class.javaObjectType).invoke(ext, {FORCE_SDK})
            }} catch (e: Exception) {{
                ext.javaClass.getMethod("compileSdkVersion", Int::class.javaPrimitiveType).invoke(ext, {FORCE_SDK})
            }}
        }}
    }}
    if (state.executed) botForceSdk() else afterEvaluate {{ botForceSdk() }}
}}
"""
GROOVY = f"""
// BOT: compile all Android library plugins against SDK {FORCE_SDK} (old plugins pin an old one)
subprojects {{ p ->
    def botForceSdk = {{
        if (p.plugins.hasPlugin("com.android.library") && p.extensions.findByName("android") != null) {{
            p.android.compileSdkVersion {FORCE_SDK}
        }}
    }}
    if (p.state.executed) {{ botForceSdk() }} else {{ p.afterEvaluate {{ botForceSdk() }} }}
}}
"""
for name, block in (("android/build.gradle.kts", KTS), ("android/build.gradle", GROOVY)):
    f = pathlib.Path(name)
    if not f.exists():
        continue
    g = f.read_text(encoding="utf-8")
    if "BOT: compile all Android library plugins" not in g:
        g = g + "\n" + block
        f.write_text(g, encoding="utf-8")
    print(f"--- {name}\n{g}")
    break
else:
    sys.exit("no android/build.gradle(.kts) found to patch")
