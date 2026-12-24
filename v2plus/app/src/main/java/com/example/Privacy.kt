package com.example

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import com.example.data.model.AppLanguage

internal data class PrivacyText(
    val policyTitle: String, val qualityTitle: String, val vpnTitle: String,
    val accept: String, val decline: String, val cancel: String, val ok: String,
    val quality: String, val vpn: String, val storage: String
) {
    val policy get() = "v2Plus · ${BuildConfig.VERSION_NAME}\n\n$vpn\n\n$quality\n\n$storage"
}

internal fun privacyText(language: AppLanguage) = when (language) {
    AppLanguage.FA -> PrivacyText(
        "سیاست حریم خصوصی", "ارسال اختیاری نتایج تست", "اتصال از طریق سرور انتخابی",
        "موافقم", "ادامه بدون ارسال", "لغو", "بستن",
        "برای گرفتن نتیجه‌های بهتر و مرتب‌کردن کانفیگ‌های آسترا، با اجازهٔ شما v2Plus شناسهٔ تصادفی نصب، شناسهٔ تست و مسیر، پینگ، نوسان، افت و نوع شبکه یا اپراتور را به آسترا می‌فرستد. سرور IP و زمان درخواست را می‌بیند. محتوای ترافیک ارسال نمی‌شود. تست و اتصال بدون گزارش هم کار می‌کند. در تنظیمات می‌توانید ارسال را خاموش کنید.",
        "v2Plus در حالت VPN ترافیک برنامه‌های غیرمستثنا را حتی در پس‌زمینه از تونل رمزگذاری‌شده به سرور انتخابی می‌فرستد. در حالت پروکسی فقط برنامه‌های تنظیم‌شده از آن عبور می‌کنند. ارائه‌دهنده می‌تواند IP، مقصد، زمان و محتوای رمزگذاری‌نشدهٔ مقصد را ببیند. فقط از سرور مطمئن استفاده کنید.",
        "لینک و کلید اشتراک، تنظیمات و نتایج محلی تا حذف در برنامه یا پاک‌کردن داده‌های برنامه روی گوشی می‌مانند. دوربین برای QR و فهرست برنامه‌ها برای استثناها محلی‌اند. خاموش‌کردن گزارش، شناسهٔ محلی را حذف می‌کند. در هاب آسترا دادهٔ خام تا ۱۵ دقیقه بعد از پایان ساعت و شمارنده‌ها تا ۲۴ ساعت پس از آخرین به‌روزرسانی نگهداری می‌شوند.\n\nمیزبان اشتراک هنگام دریافت و تازه‌سازی، لینک و IP را می‌بیند. برای DNS و تست از DNS دستگاه، Google، Cloudflare و country.is استفاده می‌شود. مقصد تست IP خروجی را می‌بیند. نگهداری و حذف سوابق سرویس‌های بیرونی تابع سیاست آن‌هاست. برای حذف سوابق سرور با پشتیبانی ناشر در صفحهٔ Google Play یا ارائه‌دهندهٔ مربوط تماس بگیرید."
    )
    AppLanguage.AR_IQ -> PrivacyText(
        "سياسة الخصوصية", "مشاركة نتائج الاختبار اختياريًا", "الاتصال بالخادم المحدد",
        "أوافق", "متابعة دون إرسال", "إلغاء", "إغلاق",
        "لتحسين النتائج وترتيب مسارات Astra، يرسل v2Plus بموافقتك إلى Astra معرّف تثبيت عشوائي ومعرّفات الاختبار والمسار والتأخير والتذبذب والفقد ونوع الشبكة أو المشغّل. يرى الخادم IP والوقت دون محتوى التصفح. يمكنك الرفض أو الإيقاف من الإعدادات دون تعطيل الاتصال أو الاختبار.",
        "يمر مرور التطبيقات غير المستثناة في VPN حتى في الخلفية عبر نفق مشفّر إلى الخادم المختار. البروكسي للتطبيقات المضبوطة فقط. يمكن للمزود رؤية IP والوجهات والوقت والمحتوى غير المشفّر.",
        "تبقى الاشتراكات والمفاتيح والإعدادات والنتائج محليًا حتى حذفها أو مسح بيانات التطبيق. الكاميرا ورموز QR وقائمة الاستثناءات محلية. التعطيل يمحو معرّف التقرير. بيانات Astra الخام حتى ١٥ دقيقة بعد نهاية الساعة والعدادات ٢٤ ساعة بعد التحديث. يرى مضيف الاشتراك الرابط وIP. يستخدم DNS والاختبار شبكة الجهاز وGoogle وCloudflare وcountry.is التي قد ترى IP الخروج. للحذف اتصل بدعم الناشر في Google Play أو بمزود الخدمة وفق سياسته."
    )
    AppLanguage.RU -> PrivacyText(
        "Конфиденциальность", "Отправка результатов тестов", "Подключение к серверу",
        "Согласен", "Без отправки", "Отмена", "Закрыть",
        "Для улучшения результатов и сортировки маршрутов Astra с вашего согласия v2Plus передаёт Astra случайный ID установки, ID теста и маршрута, задержку, джиттер, потери и сеть или оператора. Сервер видит IP и время, без содержимого трафика. Отказ или отключение в настройках не мешает тестам и подключению.",
        "В режиме VPN трафик приложений кроме исключений идёт в том числе в фоне по зашифрованному туннелю к выбранному серверу. Прокси действует только для настроенных приложений. Провайдер видит IP, адреса, время и незашифрованные данные.",
        "Подписки, ключи, настройки и тесты хранятся до удаления или очистки данных. QR и исключения локальны. Отключение удаляет ID. Исходные данные Astra хранятся до 15 минут после конца часа, счётчики — 24 часа после обновления. Хост подписки видит ссылку и IP. DNS и тесты используют сеть устройства, Google, Cloudflare и country.is, которым может быть виден выходной IP. Для удаления обратитесь в поддержку в Google Play или к провайдеру согласно его правилам."
    )
    AppLanguage.ZH -> PrivacyText(
        "隐私政策", "自愿分享测试结果", "连接选定服务器",
        "同意", "继续但不发送", "取消", "关闭",
        "为了改善测试结果和 Astra 节点排序，经您同意，v2Plus 会向 Astra 发送随机安装标识、测试与线路标识、延迟、抖动、丢包和网络类型或运营商。服务器可见 IP 和时间，不包含流量内容。拒绝或在设置中关闭不会影响测试与连接。",
        "VPN 模式将未排除应用的流量（包括后台流量）通过加密隧道转发到所选服务器。代理仅适用于已配置的应用。提供商可见 IP、目标、时间及未加密内容。",
        "订阅、密钥、设置和测试保存在本机直到删除或清除应用数据。扫码和排除列表在本地处理。关闭报告会删除本地标识。Astra 原始记录保留至本小时结束后 15 分钟，计数保留至更新后 24 小时。订阅服务器可见链接和 IP。DNS 和测试使用本机网络、Google、Cloudflare 和 country.is，可能看到出口 IP。删除请求请联系 Google Play 上的发布商支持或按提供商政策联系相应服务商。"
    )
    AppLanguage.EN -> PrivacyText(
        "Privacy policy", "Optional test reports", "Connect through the selected server",
        "I agree", "Continue without sharing", "Cancel", "Close",
        "For better results and route ranking on Astra subscriptions, with your permission v2Plus sends Astra a random installation ID, test and route IDs, latency, jitter, loss and network type or carrier. Astra sees the IP and time, without browsing content. Tests and connections work if you decline. You can turn sharing off in Settings.",
        "VPN mode uses Android VpnService to forward traffic of non-excluded apps, including in the background, through an encrypted tunnel to your server. Proxy mode covers only configured apps. The provider can see IP, destinations, time and unencrypted content. Use a trusted server.",
        "Subscriptions, keys, settings and results stay locally until removed or app data is cleared. QR scans and app exclusions are local. Turning reports off deletes the local ID. Astra hub raw reports expire 15 minutes after the hour ends and counters 24 hours after updates. The subscription host sees your link and IP during refresh. DNS and tests use device DNS, Google, Cloudflare and country.is and may expose exit IP. Provider retention varies. For deletion contact publisher support on Google Play or the respective provider."
    )
}

@Composable
internal fun PrivacyDialog(
    title: String, body: String, accept: String, onAccept: () -> Unit,
    decline: String? = null, onDecline: () -> Unit = onAccept,
    link: String? = null, onLink: () -> Unit = {}
) {
    AlertDialog(
        onDismissRequest = onDecline,
        title = { Text(title) },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                Text(body)
                if (link != null) TextButton(onClick = onLink) { Text(link) }
            }
        },
        confirmButton = { TextButton(onClick = onAccept) { Text(accept) } },
        dismissButton = { if (decline != null) TextButton(onClick = onDecline) { Text(decline) } }
    )
}
