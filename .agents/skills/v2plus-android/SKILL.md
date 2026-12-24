---
name: v2plus-android
description: >-
  فقط برای توسعه، تست، بیلد یا انتشار نسخهٔ اپ اندرویدی v2Plus در v2plus/ در مخزن Astra،
  شامل اتصال کانفیگ، مدیریت اشتراک، پینگ واقعی و گزارش کیفیت اپ به Astra.
  درخواست‌های پنل وب، بک‌اند یا ورکرهای Astra به‌تنهایی این اسکیل را فعال نمی‌کنند.
---

# اپ اندرویدی v2Plus

ریشهٔ اپ پوشهٔ `v2plus/` در ریشهٔ Git آسترا است. Kotlin، Jetpack Compose، Hilt، Room و sing-box/libbox دارد. نام نمایشی v2Plus و شناسهٔ نصب `com.aistudio.noraray.v2k9mx` است. برای کار روی اپ از ریشهٔ مخزن `cd v2plus` را اجرا کن. مسیرهای بعدی نسبت به این پوشه هستند.

## انتخاب مسیر مرتبط

مبدأ مسیرهای زیر `app/src/main/java/com/example/` است. فقط فایل‌های مسئول قابلیت و تست نزدیک را باز کن.

| موضوع | مسیر |
|---|---|
| رابط، زبان، نمایش مصرف و اشتراک | `MainActivity.kt`، `ui/screens/`، `ui/components/`، `ui/i18n/AppStrings.kt`، `ui/theme/` و `ui/viewmodel/` |
| وارد کردن و تازه‌سازی ساب، QR، داده‌ها | `data/repository/ConfigRepository.kt`، `domain/parser/`، `domain/qr/`، `data/local/`، `data/preferences/` |
| VPN، تغییر کانفیگ، اتصال مجدد و مسیر فیزیکی | `service/NoraRayVpnService.kt`، `TunnelCoreEngine.kt`، `SingBoxConfigBuilder.kt`، `LibboxRuntime.kt`، `RecoveryPolicy.kt`، `VpnConnectionState.kt` در همان پوشهٔ service |
| تست واقعی چند کانفیگ، پینگ، jitter، loss و رتبه | `domain/ping/PingEngine.kt`، `ProbeMetrics.kt` و `service/PingBatchController.kt`، `PingBatchService.kt` |
| کشور و شبکه | `domain/geo/`، `data/repository/SubscriptionQualityReporter.kt` |
| گزارش به Astra | `data/repository/SubscriptionQualityReporter.kt` و مسیر دریافت ساب در `ConfigRepository.kt` |

- مطالعه را با `rg --files app/src` شروع کن؛ جست‌وجو را به app/src و در صورت نیاز فایل‌های Gradle محدود کن. فایل‌های APK، کش Gradle، گزارش گوشی، local.properties، اسرار و خروجی بیلد را فقط در صورت نیاز مستقیم بررسی کن.
- تغییر مدل Room را با migrationهای `di/AppModule.kt` و تست مهاجرت داده‌های قدیمی هماهنگ کن تا اشتراک‌ها و کانفیگ‌های نصب فعلی حفظ شوند.
- تست اتصال واقعی از پروکسی همان کانفیگ می‌گذرد. اندازه‌گیری پینگ، jitter، loss، انتقال داده، لغو تست، اولویت‌بندی و تغییر شبکه را با تست‌های `ProbeMetricsTest`، `ProbeTransportTest` و `ConnectionQualityTest` سازگار نگه دار.
- دریافت ساب و امضای گزارش را با `QualityStorageTest` و `SubscriptionNoticesTest` بررسی کن. در صورت رضایت صریح کاربر در درخواست ساب واجد شرایط، قرارداد `X-V2Plus-Quality: 3`، `subscription-userinfo`، grant و proof هر مسیر را حفظ کن. گزارش HTTPS به `/api/v1/sub-quality` می‌رود؛ URI کامل کانفیگ، توکن و کلید را در لاگ یا گزارش منتشر نکن.
- فقط اگر قرارداد مشترک گزارش یا اشتراک تغییر می‌کند، از پروژه Astra بخش مربوط `backend/app/api/subscription.py`، `backend/app/services/sub_quality.py` و در صورت نیاز گیرندهٔ هاب `mobile-app/backend-go/internal/handlers/sub_quality.go` را بررسی کن. ویرایش یا انتشار اپ به‌خودی‌خود مجوز تغییر سرور تولید نیست.

- برای WireGuard با لینک‌های wireguard:// و wg:// در WireGuardLink.kt و برای VLESS با REALITY روی TCP/raw یا XHTTP/SplitHTTP، مسیر تست گروهی و اتصال از `service/XrayBridge.kt` و فرایند محلی Xray عبور می‌کند. فایل‌های APK و so محلی‌اند. اسکریپت انتشار در صورت نبود هسته آن را می‌سازد. پیش از اولین بیلد مستقیم Gradle و پس از تغییر هسته، از ریشهٔ اپ با Go و NDK دستور `sh core/build.sh` را اجرا کن و حضور `lib/arm64-v8a/libvpluscore.so` در APK و اجرای آن روی گوشی را بررسی کن. بیلد فعلی این هسته برای arm64 است.
- فقط ساب HTTPS روی `sub.vokqem.ir/sub/` با grant و proof منطبق گزارش می‌دهد. نتایج محلی مستقل‌اند. پس از تکمیل تست روی یک شبکه، حداقل ۲۰٪ مسیرهای امضاشده در کل و در هر ساب باید پینگ معتبر، افت زیر ۵۰٪ و انتقال موفق داشته باشند. گزارش‌ها برای هر ساب جداگانه و حداکثر صدتایی ارسال می‌شوند. تست‌های `BridgeAndReportTest` و `QualityStorageTest` را اجرا کن. آمار ساب انتخاب‌شده در پیش‌زمینه هر دقیقه تازه می‌شود. حذف ساب و کانفیگ‌هایش تراکنشی است و سرویس وجود کانفیگ فعال را از Room دنبال می‌کند.

- از ۱٫۲۳، رضایت گزارش در SubscriptionQualityReporter برای نصب و ارتقا پیش‌فرض خاموش است. بدون رضایت، هدر شبکه و کیفیت یا گزارش ارسال نشود. لغو، تماس‌های گزارش را متوقف و شناسه و مجوزها را پاک می‌کند. افشا و سیاست پنج زبان در Privacy.kt و دسترسی از MainActivity و SettingsScreen است. افشای تونل پیش از اولین اتصال شامل مسیر Tile هم می‌شود. خرید بیرونی و درخواست خودکار استثنای باتری حذف شده‌اند.
- ساب فقط HTTPS و بدون تغییر مسیر به HTTP است. در SingBoxConfigBuilder و XrayBridge اتصال و تست بدون رمزگذاری رد می‌شود، اعتبارسنجی TLS را با پارامتر ساب خاموش نکن. تغییرات را با BridgeAndReportTest و QualityStorageTest بررسی کن. دسترسی بازبین را فقط در App access خصوصی بده و داخل بیلد و مخزن نگذار.

- ورود JSON مستقیم Xray، آرایه و Base64 در XrayJson.kt و V2RayUriParser.kt فقط خروجی VLESS با XHTTP/SplitHTTP و TLS را به لینک تبدیل می‌کند. listener، DNS و routing ورودی اجرا نمی‌شوند. حالت، مسیر، میزبان، SNI، اثرانگشت و extra از جمله padding تا XrayBridge حفظ شوند. BridgeAndReportTest را اجرا کن.

## بیلد و اعتبارسنجی

- نسخهٔ Gradle را از `gradle/wrapper/gradle-wrapper.properties` و نسخهٔ اپ، ABI و signing را از `app/build.gradle.kts` بخوان. روی این مک Gradle 9.3.1 در کش wrapper موجود است و JDK معتبر در Android Studio است. در نبود gradlew یا gradle در PATH از executable کش استفاده کن.
- نمونهٔ فرمان از ریشهٔ اپ: `JAVA_HOME="/Applications/Android Studio.app/Contents/jbr/Contents/Home" "$HOME"/.gradle/wrapper/dists/gradle-9.3.1-bin/*/gradle-9.3.1/bin/gradle :app:testDebugUnitTest`. برای تمرکز، `--tests 'com.example.QualityStorageTest'` یا کلاس مرتبط را بده.
- برای APK انتشار arm64 از ریشهٔ اپ `./release-arm64.sh --offline` را اجرا کن. Gradle به‌تنهایی APK بدون امضا می‌سازد. اسکریپت تست و بیلد را اجرا و امضاها را در چند سطح API کنترل می‌کند. خروجی قابل تحویل `v2Plus-<versionName>-arm64.apk` است.
- از نسخهٔ ۱٫۲۱ به بعد مسیر چرخش امضا با `--rotation-min-sdk-version 28` ثابت است. کلید قبلی برای API 24–27 و کلید اختصاصی برای API 28 به بالا لازم‌اند. فایل‌های خصوصی و سند انتقال در `~/.android/v2plus-signing/` هستند. در نبودشان از نسخهٔ پشتیبان بازیابی کن و کلید جایگزین نساز. نصب ارتقایی را با `adb install -r` روی دستگاه تست بررسی کن.
- فقط برای انتشار نسخهٔ جدید، versionCode/versionName را متناسب با نسخهٔ قبلی افزایش بده. شناسهٔ نصب و کلید امضا را حفظ کن؛ مقادیر keystore و سایر اسرار را در اسکیل یا خروجی نیاور. برای رفتار VPN و شبکه در صورت دسترسی از دستگاه واقعی استفاده کن و موارد تست‌نشده را مشخص کن.
- بعد از تغییر رفتاری، همین راهنما را با کد و تست مرتبط تطبیق بده و فقط قواعد پایدار تغییرکرده را به‌روز کن؛ زیر ۵۰ خط نگه دار.
