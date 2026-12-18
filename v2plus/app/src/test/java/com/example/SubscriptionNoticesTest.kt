package com.example

import com.example.domain.parser.subscriptionNoticesForDisplay
import org.junit.Assert.assertEquals
import org.junit.Test

class SubscriptionNoticesTest {
    private val refresh = "قبل‌اتصال‌بافیلترشکن‌خاموش‌آپدیت‌بزنید❌ ||آخرین‌بار: ۲۴ آذر ۲۰:۰۵"

    @Test fun hidesOldAndCustomizedHeaderWithoutLosingRefreshText() {
        assertEquals(listOf(refresh), subscriptionNoticesForDisplay(
            listOf("✨ testmamadddd - 45.9G - 28d ✨", "کانفیگ‌پلاس|همیشه‌وصل‌باش😉", refresh)
        ))
        assertEquals(listOf(refresh), subscriptionNoticesForDisplay(
            listOf("وضعیت جدید حساب", "تبلیغ با قالب جدید", refresh)
        ))
    }

    @Test fun keepsWarningsAndFiltersKnownRedundantBannersRegardlessOfPosition() {
        val warning = "⛔ اشتراک منقضی شده"
        assertEquals(listOf(warning, refresh), subscriptionNoticesForDisplay(
            listOf(warning, "test • ۴۵٫۹ گیگ • ۲۸ روز", refresh, "Config Plus")
        ))
    }
}
