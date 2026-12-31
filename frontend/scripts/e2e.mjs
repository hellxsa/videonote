#!/usr/bin/env node
/**
 * VideoNote WP-8 live e2e (Playwright, gateway-independent).
 *
 * Prereqs: the compose stack on :8000 AND the vite dev server on :5173
 * (`npm run dev` from frontend/). Run: `npm run e2e`.
 *
 * Flow A (fresh user, via UI): register random user -> empty state -> create
 * a YouTube URL job -> it appears in the list -> SSE progress on the job
 * page -> cancel via UI -> cancelled state.
 * Flow B (corpus job, real data): log in as e2e@test.dev -> open the DONE
 * job d660cd98... -> all four tabs against real artifacts -> timestamp click
 * seeks the video player.
 * Plus: LCP measurement on the authenticated home page (< 2.5s target) and
 * screenshots (desktop + 375px mobile) for the operator review gate.
 */
import { mkdirSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

import { chromium } from "playwright";

const HERE = dirname(fileURLToPath(import.meta.url));
const BASE = process.env.E2E_BASE_URL ?? "http://localhost:5173";
const SHOTS = join(HERE, "..", "screenshots");

const CORPUS_JOB = "d660cd981ebc494c9907da59383a0477"; // "Master Predicate Logic", DONE
const CORPUS_EMAIL = "e2e@test.dev";
const CORPUS_PASSWORD = "e2epassword123";
const NEW_URL = "https://youtu.be/jNQXAC9IVRw"; // YouTube short link, 19s video

const results = [];
let shotIndex = 0;

function check(name, ok, detail = "") {
  results.push({ name, ok, detail });
  console.log(`${ok ? "  ✓" : "  ✗"} ${name}${detail ? ` — ${detail}` : ""}`);
}

async function shot(page, name) {
  const file = join(SHOTS, `${String(++shotIndex).padStart(2, "0")}-${name}.png`);
  await page.screenshot({ path: file, fullPage: false });
  console.log(`  📸 ${file}`);
}

/** Poll `fn` until truthy or timeout. Returns the value. */
async function waitFor(fn, timeoutMs, label) {
  const start = Date.now();
  let lastError;
  for (;;) {
    try {
      const value = await fn();
      if (value) return value;
      lastError = new Error("falsy");
    } catch (err) {
      lastError = err;
    }
    if (Date.now() - start > timeoutMs) {
      throw new Error(`timeout (${timeoutMs}ms) waiting for ${label}${lastError ? `: ${lastError.message}` : ""}`);
    }
    await new Promise((r) => setTimeout(r, 250));
  }
}

/** Fill and submit the login form; does not wait for the outcome. */
async function submitLogin(page, email, password) {
  await page.goto(`${BASE}/login`, { waitUntil: "domcontentloaded" });
  await page.locator('[data-testid="email-input"]').fill(email);
  await page.locator('[data-testid="password-input"]').fill(password);
  await page.locator('[data-testid="auth-submit"]').click();
}

/** Successful login: wait until the guard has left /login behind. */
async function login(page, email, password) {
  await submitLogin(page, email, password);
  await waitFor(
    () => (page.url().endsWith("/login") ? null : true),
    15_000,
    "login redirect away from /login",
  );
}

/** Launch Chromium: bundled download first, system Chrome as fallback. */
async function launchBrowser() {
  try {
    return await chromium.launch();
  } catch (err) {
    const firstLine = String(err.message).split("\n")[0];
    console.log(`  (bundled chromium unavailable: ${firstLine}; trying system Chrome)`);
    return await chromium.launch({ channel: "chrome" });
  }
}

async function main() {
  mkdirSync(SHOTS, { recursive: true });
  const browser = await launchBrowser();
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  page.setDefaultTimeout(15_000);

  // ---------------------------------------------------------------- flow A
  console.log("\n== Flow A: fresh user via UI ==");
  const freshEmail = `wp8-e2e-${Date.now()}@test.dev`;
  const freshPassword = "e2epassword123";

  try {
    // A1: register a NEW random user through the register form.
    await page.goto(`${BASE}/login`, { waitUntil: "domcontentloaded" });
    await page.getByRole("tab", { name: "注册" }).click();
    await page.locator('[data-testid="email-input"]').fill(freshEmail);
    await page.locator('[data-testid="password-input"]').fill(freshPassword);
    await page.locator('[data-testid="confirm-input"]').fill(freshPassword);
    await shot(page, "login-register");
    await page.locator('[data-testid="auth-submit"]').click();

    // A2: auto-login lands on home with the empty task list.
    await waitFor(
      () => page.locator('[data-testid="url-input"]').isVisible(),
      10_000,
      "home after register",
    );
    check("A1 register random user -> home", true, freshEmail);
    const emptyOk = await page
      .locator('[data-testid="empty-state"]')
      .innerText()
      .then((t) => t.includes("还没有任务"))
      .catch(() => false);
    check("A2 empty task-list state for new user", emptyOk);
    await shot(page, "home-empty");

    // A3: create a URL job through the form.
    await page.locator('[data-testid="url-input"]').fill(NEW_URL);
    await page.locator('[data-testid="url-submit"]').click();
    await waitFor(
      () => page.url().match(/\/jobs\/[0-9a-f]{32}$/),
      15_000,
      "navigation to new job page",
    );
    check("A3 URL job created via form -> job page", true, page.url());

    // A4: it appears in the task list (newest first).
    await page.getByRole("link", { name: /返回任务列表/ }).click();
    const firstRow = page.locator('[data-testid="job-row"]').first();
    await waitFor(() => firstRow.isVisible(), 10_000, "new job in list");
    const rowText = await firstRow.innerText();
    check(
      "A4 new job appears in list (newest first)",
      rowText.includes("youtu.be") || rowText.includes("YouTube"),
      rowText.replace(/\n/g, " | ").slice(0, 80),
    );

    // A5: open it, SSE progress visible.
    await firstRow.click();
    await waitFor(() => page.locator('[data-testid="job-title"]').isVisible(), 10_000, "job detail");
    const sseOk = await waitFor(
      () => page.getByText("实时连接").isVisible().then((v) => (v ? true : null)),
      12_000,
      "SSE connected indicator",
    );
    check("A5 SSE progress stream connected on job page", Boolean(sseOk));
    const timelineOk = await page.getByText("处理进度").isVisible();
    check("A5b pipeline timeline rendered", timelineOk);
    await shot(page, "job-progress");

    // A6: cancel via UI -> cancelled state.
    await page.locator('[data-testid="cancel-button"]').click();
    await waitFor(
      () => page.locator('[data-testid="cancelled-banner"]').isVisible(),
      15_000,
      "cancelled banner",
    );
    check("A6 cancel via UI -> cancelled state", true);
    await shot(page, "job-cancelled");
  } catch (err) {
    check("Flow A", false, err.message);
    await shot(page, "flow-a-failure").catch(() => {});
  }

  // ---------------------------------------------------------------- flow B
  console.log("\n== Flow B: corpus job (e2e@test.dev, real artifacts) ==");
  const ctxB = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  const pageB = await ctxB.newPage();
  pageB.setDefaultTimeout(15_000);

  try {
    // B0: wrong password surfaces the API message (error-state requirement).
    await submitLogin(pageB, CORPUS_EMAIL, "wrong-password-xx");
    await waitFor(
      () => pageB.locator('[data-testid="auth-error"]').isVisible(),
      10_000,
      "login error message",
    );
    const errText = await pageB.locator('[data-testid="auth-error"]').innerText();
    check("B0 login error shows API message", errText.length > 0, errText.slice(0, 60));

    // B1: real login -> open the corpus job directly.
    await login(pageB, CORPUS_EMAIL, CORPUS_PASSWORD);
    await pageB.goto(`${BASE}/jobs/${CORPUS_JOB}`, { waitUntil: "domcontentloaded" });
    await waitFor(
      () => pageB.locator('[data-testid="results-tabs"]').isVisible(),
      15_000,
      "results tabs on DONE job",
    );
    const title = await pageB.locator('[data-testid="job-title"]').innerText();
    check("B1 corpus job opened", title.includes("Master Predicate Logic"), title);

    // B2: transcript tab — segments > 0, video player, seek linkage.
    await waitFor(
      () => pageB.locator('[data-testid="transcript-segment"]').first().isVisible(),
      20_000,
      "transcript segments",
    );
    const segCount = await pageB.locator('[data-testid="transcript-segment"]').count();
    check("B2 transcript segments > 0", segCount > 0, `${segCount} segments`);

    await waitFor(
      () => pageB.locator('[data-testid="video-player"]').isVisible(),
      60_000,
      "video player (blob load)",
    );
    await pageB.waitForFunction(
      () => {
        const v = document.querySelector('[data-testid="video-player"]');
        return v && v.readyState >= 1 && v.duration > 0;
      },
      undefined,
      { timeout: 60_000 },
    );
    const videoInfo = await pageB.evaluate(() => {
      const v = document.querySelector('[data-testid="video-player"]');
      return {
        duration: v.duration,
        width: v.videoWidth,
        height: v.videoHeight,
        canPlay: v.canPlayType('video/mp4; codecs="avc1.42E01E"') || "(none)",
      };
    });
    check("B2b video metadata loaded", videoInfo.duration > 0, JSON.stringify(videoInfo));

    // Click a mid-list timestamp -> player seeks (时间轴播放器联动).
    await pageB.locator('[data-testid="transcript-segment"]').nth(9).click();
    await pageB.waitForTimeout(600);
    const seeked = await pageB.evaluate(
      () => document.querySelector('[data-testid="video-player"]').currentTime,
    );
    check("B2c timestamp click seeks the player", seeked > 0, `currentTime=${seeked.toFixed(2)}s`);
    await shot(pageB, "tab-transcript");

    // B3: frames tab — 60 thumbnails, lightbox with decoded timestamp.
    await pageB.locator('[data-testid="tab-frames"]').click();
    await waitFor(
      () => pageB.locator('[data-testid="frame-thumb"]').count().then((n) => (n === 60 ? true : null)),
      90_000,
      "60 frame thumbnails",
    );
    const frameCount = await pageB.locator('[data-testid="frame-thumb"]').count();
    check("B3 frame grid shows 60 thumbnails", frameCount === 60, `${frameCount} thumbs`);
    await pageB.locator('[data-testid="frame-thumb"]').first().click();
    await waitFor(
      () => pageB.locator('[data-testid="frame-lightbox"]').isVisible(),
      10_000,
      "frame lightbox",
    );
    const lightboxText = await pageB.locator('[data-testid="frame-lightbox"]').innerText();
    check("B3b lightbox shows decoded timestamp", /\[\d{2,}:\d{2}\]/.test(lightboxText), lightboxText.split("\n")[0]);
    await shot(pageB, "frames-lightbox");
    await pageB.keyboard.press("Escape");
    await shot(pageB, "tab-frames");

    // B4: note tab — markdown renders headings.
    await pageB.locator('[data-testid="tab-note"]').click();
    await waitFor(
      () => pageB.locator('[data-testid="note-markdown"]').isVisible(),
      15_000,
      "note markdown",
    );
    const headings = await pageB.evaluate(() => {
      const root = document.querySelector('[data-testid="note-markdown"]');
      return root ? root.querySelectorAll("h1,h2,h3").length : 0;
    });
    check("B4 note markdown renders headings", headings > 0, `${headings} headings`);
    await shot(pageB, "tab-note");

    // B5: PPT tab — honest empty state (corpus job has no deck).
    await pageB.locator('[data-testid="tab-ppt"]').click();
    await waitFor(
      () => pageB.locator('[data-testid="empty-state"]').isVisible(),
      10_000,
      "PPT empty state",
    );
    const pptText = await pageB.locator('[data-testid="empty-state"]').innerText();
    check("B5 PPT tab shows empty state", pptText.includes("PPT 尚未生成"), pptText.split("\n")[0]);
    await shot(pageB, "tab-ppt");
  } catch (err) {
    check("Flow B", false, err.message);
    await shot(pageB, "flow-b-failure").catch(() => {});
  }

  // ------------------------------------------------------------ mobile + LCP
  console.log("\n== Mobile width (375px) + LCP ==");
  try {
    const ctxM = await browser.newContext({ viewport: { width: 375, height: 812 } });
    const pageM = await ctxM.newPage();
    await login(pageM, CORPUS_EMAIL, CORPUS_PASSWORD);
    await waitFor(() => pageM.locator('[data-testid="url-input"]').isVisible(), 10_000, "mobile home");
    await shot(pageM, "mobile-home");
    await pageM.goto(`${BASE}/jobs/${CORPUS_JOB}`, { waitUntil: "domcontentloaded" });
    await waitFor(
      () => pageM.locator('[data-testid="results-tabs"]').isVisible(),
      15_000,
      "mobile results",
    );
    await shot(pageM, "mobile-job-transcript");
    check("Mobile 375px pages render", true);
  } catch (err) {
    check("Mobile 375px", false, err.message);
  }

  try {
    const ctxL = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    const pageL = await ctxL.newPage();
    await login(pageL, CORPUS_EMAIL, CORPUS_PASSWORD);
    await pageL.goto(`${BASE}/`, { waitUntil: "domcontentloaded" });
    await waitFor(
      () =>
        pageL
          .locator('[data-testid="job-row"], [data-testid="empty-state"]')
          .first()
          .isVisible(),
      15_000,
      "home content painted",
    );
    await pageL.waitForTimeout(500);
    const lcp = await pageL.evaluate(
      () =>
        new Promise((resolve) => {
          const entries = performance.getEntriesByType("largest-contentful-paint");
          if (entries.length) resolve(entries[entries.length - 1].startTime);
          else {
            // LCP fires late; give it a moment via the observer.
            const obs = new PerformanceObserver((list) => {
              const items = list.getEntries();
              resolve(items[items.length - 1].startTime);
              obs.disconnect();
            });
            obs.observe({ type: "largest-contentful-paint", buffered: true });
            setTimeout(() => resolve(-1), 4000);
          }
        }),
    );
    check("LCP on home < 2500ms", lcp > 0 && lcp < 2500, `${Math.round(lcp)}ms`);
  } catch (err) {
    check("LCP measurement", false, err.message);
  }

  await browser.close();

  // ---------------------------------------------------------------- summary
  const failed = results.filter((r) => !r.ok);
  console.log(`\n== Summary: ${results.length - failed.length}/${results.length} checks passed ==`);
  for (const f of failed) console.log(`  FAILED: ${f.name} — ${f.detail}`);
  process.exit(failed.length ? 1 : 0);
}

main().catch((err) => {
  console.error("e2e crashed:", err);
  process.exit(1);
});
