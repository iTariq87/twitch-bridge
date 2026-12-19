# Twitch Bridge لـ Kodi

إضافة Kodi لتصفح Twitch (قنواتك المتابَعة، الأكثر مشاهدة، الفئات، البحث)
وتشغيل البثوث بدون إعلانات، مع حاوية Docker محلية صغيرة (sidecar) تتولى
فك البث ومنع الإعلانات بطريقة vaft: عند ظهور إعلان مدمج تُطلب نفس القناة
بصيغة مشغّل أخرى نظيفة ويُقدَّم البث النظيف لـ Kodi.

- **الإضافة** (`plugin.video.tariq.twitchbridge`): واجهة عربية خفيفة داخل Kodi.
- **الحاوية** (`sidecar/`): Streamlink + خادم HLS محلي على المنفذ 8099.
- تسجيل الدخول بحساب Twitch يكون بكود تفعيل من twitch.tv/activate،
  بدون إدخال كلمة المرور في الإضافة أبدًا. التوكن يبقى على جهاز المستخدم فقط.

## التثبيت مرة واحدة

١. ثبّت إضافة المستودع `repository.tariq.twitchbridge` من ملف zip مرة واحدة
   (الإعدادات ← الإضافات ← التثبيت من ملف مضغوط).
٢. بعدها ثبّت **Twitch Bridge** من داخل Kodi: التثبيت من مستودع ←
   Twitch Bridge Repository ← إضافات الفيديو.
٣. شغّل الحاوية على نفس الجهاز (Docker arm64، منفذ 8099) من مجلد `sidecar/`.

## التحديثات التلقائية

- **الإضافة**: تحديثاتها تصل داخل Kodi تلقائيًا عبر هذا المستودع.
- **الحاوية**: عند كل إعادة تشغيل تتحقق من `sidecar/VERSION` هنا، وإذا وجدت
  إصدارًا أحدث تنزّل ملفاتها وتتحقق من سلامتها قبل الاستبدال. أي فشل يعني
  الاستمرار بالإصدار الحالي، فلا تنكسر المشاهدة بسبب تحديث.

## الجديد في 0.5.3

- تأخير البث ثواني بسيطة عن المباشر (حجز آخر مقطعين) حتى لا يصل
  مقطع إعلاني إلى Kodi قبل رصد الإعلان والتبديل للنسخة النظيفة.

## الجديد في 0.5.2

- تجهيز النسخ الاحتياطية مسبقًا أثناء نظافة البث، حتى لا تأخذ النسخة
  المطلوبة وقت الإعلان إعلانَ بداية خاصًا بها، مع تذكّر آخر نسخة نظيفة
  وتجربتها أولًا.

## الجديد في 0.5.1

- تبديل مبكر قبل الإعلان: تُرصد علامات الإعلان القادم (SCTE35/PREFETCH)
  ويُبدَّل لبث نظيف قبل ما يوصل أول مقطع إعلاني، مع نافذة بث قصيرة
  قرب البث المباشر حتى يأخذ التبديل مفعوله بسرعة.
- إصلاح أيقونة المستودع وإعداد اسم المستخدم.

---

# Twitch Bridge for Kodi (English)

A Kodi addon to browse Twitch (followed channels, most watched,
categories, search) and watch streams ad-free, with a small local
Docker sidecar that resolves streams and blocks ads vaft-style: when
a stitched ad appears, the same channel is requested as a clean
player type and the clean stream is served to Kodi.

- **Addon** (`plugin.video.tariq.twitchbridge`): light Kodi UI in
  Arabic and English, following Kodi's language setting.
- **Sidecar** (`sidecar/`): Streamlink + a local HLS server on port 8099.
- Twitch login uses the official device-code flow at
  twitch.tv/activate. Your password is never entered in the addon,
  and the token stays on your device only.

## One-time install

1. Install the `repository.tariq.twitchbridge` addon from zip once
   (Settings, Add-ons, Install from zip file).
2. Then install **Twitch Bridge** inside Kodi: Install from
   repository, Twitch Bridge Repository, Video add-ons.
3. Run the sidecar container on the same device (Docker arm64,
   port 8099) from the `sidecar/` folder.

## Automatic updates

- **Addon**: updates arrive inside Kodi automatically via this repository.
- **Sidecar**: on every restart it checks `sidecar/VERSION` here; if a
  newer version exists it downloads its files and verifies them
  before replacing. Any failure keeps the current version running,
  so an update can never break playback.

## What's new in 0.5.3

- The stream now runs a few seconds behind live (last two segments
  held back) so no ad segment reaches Kodi before the break is
  detected and the clean backup takes over.

## What's new in 0.5.2

- Backup player types are pre-resolved while the stream is clean, so a
  backup requested during a break does not earn its own pre-roll, and
  the last clean backup is remembered and tried first.

## What's new in 0.5.1

- Earlier ad switching: upcoming-ad markers (SCTE35/PREFETCH) are
  detected and a clean stream is served before the first ad segment
  can be buffered, with a short live window so switches take effect
  fast.
- Repository icon and username setting fixes.
