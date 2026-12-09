// Run: npm test   (node --test, no extra dependencies; Node strips the types)
import assert from "node:assert/strict";
import { test } from "node:test";
import { cardTime, clockTime, dayLabel, fullTime, monthYear } from "../src/historyTime.ts";
import { formatDayLong, formatMonthLong, formatMonthShort, formatMonthYear, weekdayNames } from "../src/timeline.ts";

const loc = (lang) => (lang === "zh" ? "zh-CN" : "en-US");
const fresh = (lang, opts, d) => new Intl.DateTimeFormat(loc(lang), opts).format(d);
const d = new Date(2025, 9, 14, 8, 5, 0);
const now = new Date(2026, 2, 2, 12);

test("cached history formatters match fresh ones (called twice)", () => {
  for (const lang of ["zh", "en"]) {
    for (let i = 0; i < 2; i++) {
      assert.equal(clockTime(d, lang), fresh(lang, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }, d));
      assert.equal(fullTime(d, lang), fresh(lang, { dateStyle: "medium", timeStyle: "short" }, d));
      assert.equal(monthYear(d, lang), fresh(lang, { year: "numeric", month: lang === "zh" ? "long" : "short" }, d));
      assert.equal(
        cardTime(d, now, lang),
        fresh(lang, { year: "numeric", month: lang === "zh" ? "numeric" : "short", day: "numeric" }, d),
      );
      assert.equal(
        dayLabel(d, now, lang, (k) => k),
        fresh(lang, { year: "numeric", month: "long", day: "numeric", weekday: "short" }, d),
      );
    }
  }
});

test("cached timeline formatters match fresh ones (called twice)", () => {
  for (const lang of ["zh", "en"]) {
    for (let i = 0; i < 2; i++) {
      const monthOpts = { year: "numeric", month: lang === "zh" ? "long" : "short" };
      assert.equal(formatMonthYear("2025-10-14", lang), fresh(lang, monthOpts, new Date(2025, 9, 14, 12)));
      assert.equal(formatMonthLong(2025, 9, lang), fresh(lang, { year: "numeric", month: "long" }, new Date(2025, 9, 1, 12)));
      assert.equal(
        formatMonthShort(9, lang),
        fresh(lang, { month: lang === "zh" ? "numeric" : "short" }, new Date(2026, 9, 1, 12)),
      );
      assert.equal(formatDayLong("2025-10-14", lang), fresh(lang, { ...monthOpts, day: "numeric" }, new Date(2025, 9, 14, 12)));
      assert.equal(weekdayNames(lang).length, 7);
    }
  }
  assert.notEqual(formatMonthLong(2025, 9, "zh"), formatMonthLong(2025, 9, "en"));
});
