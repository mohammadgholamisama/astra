# Astra Mobile Ping

اپ اندروید (`client/`) + هاب Go (`backend-go/`) برای پینگ واقعی چند دستگاه و ترتیب خودکار کانفیگ‌ها در پنل.

## روی سرور پنل

با `astra-helper apply-update` سرویس `astra-ping-hub` هم بیلد/ری‌استارت می‌شود:

- گوش می‌دهد روی `127.0.0.1:18080`
- از طریق nginx پنل: `https://<ASTRA_PANEL_DOMAIN>/ping-api/`
- هر ۱۵ دقیقه میانگین پینگ‌ها را به `POST /api/admin/config-order/ping-rank` می‌فرستد
- `.env` پنل و `data/` دست‌نخورده می‌مانند؛ env هاب جدا در `mobile-app/backend-go/.env` است

## توسعه لوکال

```bash
cd backend-go && docker compose up --build
cd client && npm i && npx react-native run-android
```

## گزارش کیفیت v2plus

نسخهٔ v2plus پس از به‌روزرسانی یک اشتراک Astra روی HTTPS، مجوز محدود گزارش
را از هدرهای اشتراک می‌گیرد. برای هر مسیر واقعی در این اشتراک، Astra یک امضای
مختص همان اشتراک صادر می‌کند. اپ امضا را از لینک نمایشی حذف می‌کند و پینگ،
جیتر و درصد از دست رفتن بسته‌ها را با امضا به صورت گروهی به
`/ping-api/api/v1/sub-quality` می‌فرستد. هاب امضا را بدون مراجعه به دیتابیس
بررسی می‌کند. Redis یک نمونهٔ آخر برای هر دستگاه و مسیر نگه می‌دارد.
نمونه‌ها بعد از انتشار رتبه‌بندی پاک می‌شوند و در صورت اختلال حداکثر تا ۱۵
دقیقه بعد از پایان ساعت باقی می‌مانند. پنل برای رتبه‌بندی اشتراک‌ها از
امتیاز ساعتی استفاده می‌کند.

`astra-helper apply-update` کلید امضا را ایجاد و Astra و هاب را به‌روزرسانی
می‌کند. در نصب دستی هاب و Astra باید مقدار یکسان
`SUB_QUALITY_SIGNING_KEY` و آدرس Redis مشترک (`ASTRA_REDIS_URL`) داشته
باشند. `PING_HUB_PUBLIC_URL` باید نشانی HTTPS هاب باشد، مانند
`https://panel.example/ping-api`.
