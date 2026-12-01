import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { readFile } from "node:fs/promises";
import { join } from "node:path";

const require = createRequire(import.meta.url);
const { chromium } = require(process.env.PHASE05_PLAYWRIGHT || "playwright");
const [website, worker, local, source, scenario] = process.argv.slice(2);
const publicPorts = [website, worker].map(url => `${new URL(url).host}=public`);
const browser = await chromium.launch({ channel: "msedge", headless: true,
  args: [`--ip-address-space-overrides=${publicPorts.join(",")}`] });

async function login(page, url) {
  await page.goto(url);
  await page.locator("#username").fill("lab-admin");
  await page.locator("#password").fill("fixture-password");
  await page.getByRole("button", {name: "Đăng nhập"}).click();
  await page.getByRole("navigation").getByRole("button", {name: "Upload video", exact: true}).click();
  await page.locator("#companion-connect").waitFor();
}

try {
  const context = await browser.newContext();
  // Giữ nguyên cổng companion thực tế và dùng cổng riêng cho trình duyệt kiểm thử.
  await context.route("**/js/companion-upload.js", async route => {
    const response = await route.fetch();
    const body = (await response.text()).replace("http://127.0.0.1:8765", local);
    await route.fulfill({response, body});
  });
  const page = await context.newPage();
  const snapshots = [];
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("response", async response => {
    if (response.url() === local + "/api/companion/jobs" && response.request().method() === "GET" && response.ok()) {
      try { snapshots.push(...(await response.json()).jobs); } catch { /* Navigation may abort polling. */ }
    }
  });
  if (scenario === "play") {
    await page.goto(website);
    await page.locator("#username").fill("lab-viewer");
    await page.locator("#password").fill("fixture-password");
    await page.getByRole("button", {name: "Đăng nhập"}).click();
    const library = page.getByRole("navigation").getByRole("button", {name: "Thư viện video", exact: true});
    for (const title of ["restart-one", "restart-two", "extra-one", "extra-two", "extra-three",
      "picker-1", "picker-2", "picker-3", "picker-4", "picker-5"]) {
      await library.click();
      await page.getByRole("button", {name: `Phát ${title}`, exact: true}).click();
      const video = page.locator("#player-video");
      await page.waitForFunction(() => {
        const player = document.querySelector("video");
        return player.currentTime > 0.2 && !player.paused;
      });
      await video.evaluate(player => { player.pause(); player.currentTime = 8; });
      await page.waitForFunction(() => {
        const player = document.querySelector("video");
        return !player.seeking && player.readyState >= 2 && Math.abs(player.currentTime - 8) < 0.15;
      });
    }
    assert.deepEqual(errors, []);
    console.log("PASS User played and sought all ten videos after companion stopped and media was cleaned.");
  } else {
  await login(page, website);
  // Cấp quyền cho origin kiểm thử như người dùng bấm Allow đã cấp quyền.
  await context.grantPermissions(["local-network-access"], {origin: website});
  await page.locator("#companion-connect").click();
  await page.locator("#companion-upload").waitFor();
  assert.equal(await page.locator("#companion-submit").isDisabled(), true);
  if (scenario === "multiple") {
    const buffer = await readFile(source);
    const files = Array.from({length: 5}, (_, index) => ({
      name: `picker-${index + 1}.mp4`, mimeType: "video/mp4", buffer,
    }));
    await page.locator("#companion-file").setInputFiles(files);
    assert.ok(await page.locator("#companion-title").isDisabled());
    await page.locator("#companion-file").evaluate(input => {
      const dropped = new DataTransfer();
      for (const file of input.files) dropped.items.add(file);
      input.value = "";
      input.dispatchEvent(new Event("change", {bubbles: true}));
      document.getElementById("dropzone").dispatchEvent(new DragEvent("drop", {dataTransfer: dropped, bubbles: true}));
    });
    assert.ok(await page.locator("#companion-title").isDisabled());
    await page.locator("#companion-submit").click();
    for (const file of files) {
      await page.locator("#companion-jobs article").filter({hasText: file.name.replace(".mp4", "")})
        .getByText("Đã dọn tệp tạm", {exact: false}).waitFor({timeout: 90_000});
    }
    assert.deepEqual(errors, []);
    console.log("PASS Edge selected and dropped five MP4 files and saw all five cleanup results.");
  } else {
  await page.locator("#companion-file").setInputFiles(source);
  assert.equal(await page.locator("#companion-submit").isEnabled(), true);
  await page.locator("#companion-file").evaluate(input => {
    const dropped = new DataTransfer();
    dropped.items.add(input.files[0]);
    input.value = "";
    input.dispatchEvent(new Event("change", {bubbles: true}));
    document.getElementById("dropzone").dispatchEvent(new DragEvent("drop", {dataTransfer: dropped, bubbles: true}));
  });
  assert.equal(await page.locator("#companion-submit").isEnabled(), true);
  await page.locator("#companion-title").fill("Video trình duyệt");
  const uploading = page.waitForResponse(response =>
    response.url() === local + "/api/companion/jobs" && response.request().method() === "POST", {timeout: 180_000});
  await page.locator("#companion-submit").click();
  assert.equal((await uploading).status(), 202);
  await page.locator("#companion-transfer progress[value='100']").waitFor({state: "attached"});
  await login(page, website);
  await page.locator("#companion-connect").click();
  const card = page.locator("#companion-jobs article").filter({hasText: "Video trình duyệt"});
  await card.getByText("Xử lý thất bại", {exact: false}).waitFor({timeout: 180_000});
  assert.equal(await page.locator("#video-library .video-select").count(), 0);
  await card.getByText("Đã xác minh SHA-256", {exact: false}).waitFor();
  await card.getByRole("button", {name: "Thử lại"}).click();
  await card.getByText("Video đã sẵn sàng", {exact: false}).waitFor();
  await card.getByText("Đã dọn tệp tạm", {exact: false}).waitFor();
  if (process.env.PHASE10_SCREENSHOTS) {
    await page.screenshot({path: join(process.env.PHASE10_SCREENSHOTS, "upload.png"), fullPage: true, animations: "disabled"});
  }
  await page.getByRole("navigation").getByRole("button", {name: "Thư viện video", exact: true}).click();
  await page.getByRole("button", {name: "Phát Video trình duyệt", exact: true}).waitFor();
  const failed = snapshots.findLast(job => job.phase === "FAILED");
  assert.ok(failed?.ffmpeg_done && failed.segments_uploaded === failed.segments_created);
  assert.ok(failed.media_seconds > 0 && failed.duration > 0 && failed.speed > 0);
  assert.ok(failed.total_bytes > 0 && failed.total_bytes === failed.transfer_bytes);
  assert.ok(failed.total_bytes === failed.uploaded_bytes && failed.total_bytes === failed.verified_bytes &&
    failed.bytes_per_second > 0);
  const localPage = await context.newPage();
  await login(localPage, local);
  await localPage.locator("#companion-upload").waitFor();
  await localPage.locator("#companion-jobs").getByText("Video trình duyệt", {exact: true}).waitFor();
  assert.deepEqual(errors, []);
  console.log("PASS Edge cross-origin LNA, file picker and drag-and-drop, progress counters, refresh, retry, library update and loopback UI.");
  }
  }
} finally {
  await browser.close();
}
