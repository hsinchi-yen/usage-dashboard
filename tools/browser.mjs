// Screenshot or measure a dashboard page in headless Chrome (the system Chrome, driven by playwright-core).
//   node browser.mjs shot  <url> <out.png> [width=1920] [height=1080] [dark] [full]
//   node browser.mjs probe <url> [width=1920] [height=1080] [dark] [watch-seconds]
// probe prints JSON: every data-testid element (box, font size, text), all visible font sizes, what is above the
// fold, console errors, horizontal overflow, and (with watch-seconds) each data.json request the page made.
import { createRequire } from "node:module";
const require = createRequire(process.env.PLAYWRIGHT_FROM || "/home/hermesrunner/ClaudeWorkSpace/LLM_Image_Writer/");
const { chromium } = require("playwright-core");

const [mode, url, ...rest] = process.argv.slice(2);
const out = mode === "shot" ? rest.shift() : null;
const flags = rest.filter(a => /^[a-z]+$/.test(a)), nums = rest.filter(a => /^\d+$/.test(a)).map(Number);
const [width = 1920, height = 1080, watch = 0] = nums;
if (!url || (mode !== "shot" && mode !== "probe")) { console.error("usage: see the top of this file"); process.exit(2); }

const browser = await chromium.launch({ executablePath: process.env.CHROME || "/usr/bin/google-chrome", args: ["--no-first-run"] });
const page = await browser.newPage({ viewport: { width, height }, colorScheme: flags.includes("dark") ? "dark" : "light",
                                     timezoneId: "Asia/Taipei", locale: "zh-TW" });
const errors = [], fetches = [];
page.on("console", m => { if (m.type() === "error") errors.push(m.text()); });
page.on("pageerror", e => errors.push(String(e)));
page.on("request", r => { if (r.url().includes("data.json")) fetches.push(Date.now()); });
const t0 = Date.now();
await page.goto(url, { waitUntil: "networkidle" });
await page.waitForTimeout(400);

if (mode === "shot") {
  await page.screenshot({ path: out, fullPage: flags.includes("full") });
} else {
  if (watch) await page.waitForTimeout(watch * 1000);
  const report = await page.evaluate(() => {
    const vis = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
                       return r.width > 0 && r.height > 0 && s.visibility !== "hidden" && s.display !== "none" && !e.closest("details:not([open]) > :not(summary)"); };
    const box = e => { const r = e.getBoundingClientRect(); return { x: Math.round(r.x), y: Math.round(r.y + scrollY), w: Math.round(r.width), h: Math.round(r.height) }; };
    const sizes = {};
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n; (n = walker.nextNode());) {
      const e = n.parentElement, text = n.textContent.trim();
      if (!text || !vis(e) || ["SCRIPT", "STYLE"].includes(e.tagName)) continue;
      const px = parseFloat(getComputedStyle(e).fontSize);
      (sizes[px] ||= []).push(text.slice(0, 24));
    }
    return {
      title: document.title, theme: matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light",
      viewport: { w: innerWidth, h: innerHeight }, page: { w: document.documentElement.scrollWidth, h: document.documentElement.scrollHeight },
      horizontalOverflow: document.documentElement.scrollWidth > innerWidth,
      testids: Object.fromEntries([...document.querySelectorAll("[data-testid]")].map(e =>
        [e.dataset.testid, { ...box(e), visible: vis(e), aboveFold: e.getBoundingClientRect().bottom <= innerHeight,
                             font: parseFloat(getComputedStyle(e).fontSize), text: e.textContent.trim().slice(0, 80) }])),
      fontSizes: Object.fromEntries(Object.entries(sizes).sort((a, b) => a[0] - b[0]).map(([k, v]) => [k, { count: v.length, sample: v.slice(0, 3) }])),
      minFont: Math.min(...Object.keys(sizes).map(Number)),
      pageBackground: getComputedStyle(document.body).backgroundColor,
      logo: (() => { const i = document.querySelector('[data-testid="logo"]'); return i && { natural: [i.naturalWidth, i.naturalHeight], src: i.src.slice(0, 40) }; })(),
    };
  });
  report.consoleErrors = errors;
  report.dataJsonRequests = fetches.map(t => Math.round((t - t0) / 100) / 10);
  console.log(JSON.stringify(report, null, 1));
}
await browser.close();
