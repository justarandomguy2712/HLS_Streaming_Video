import { requestSignal } from "./request-signal.js";
import { badge, notice } from "./online-ui.js";

const LOOPBACK = "http://127.0.0.1:8765";
const PHASES = {
  QUEUED: "Đang chờ", ANALYZING: "Đang phân tích video", PROCESSING: "Đang xử lý FFmpeg",
  UPLOADING: "Đang upload lên R2", VERIFYING: "Đang xác minh dữ liệu",
  PUBLISHING: "Đang cập nhật danh sách video", CLEANING_UP: "Đang giải phóng ổ cứng",
  READY: "Video đã sẵn sàng", FAILED: "Xử lý thất bại", CANCELLED: "Đã hủy", TRANSFERRING: "Đang truyền MP4",
};
function size(value) {
  if (value >= 1e9) return `${(value / 1e9).toFixed(2)} GB`;
  if (value >= 1e6) return `${(value / 1e6).toFixed(2)} MB`;
  if (value >= 1e3) return `${(value / 1e3).toFixed(2)} KB`;
  return `${value} B`;
}
const clock = seconds => {
  const rounded = Math.max(0, Math.round(seconds));
  return [Math.floor(rounded / 3600), Math.floor(rounded / 60) % 60, rounded % 60]
    .map(part => String(part).padStart(2, "0")).join(":");
};
const percentage = (value, total) => Math.max(0, Math.min(100, 100 * value / total));

function progressLine(label) {
  const row = document.createElement("div");
  const title = document.createElement("strong");
  const bar = document.createElement("progress");
  const status = document.createElement("span");
  row.className = "progress-row";
  title.textContent = label;
  bar.max = 100;
  bar.setAttribute("aria-label", label);
  row.append(title, bar, status);
  return {row, bar, status};
}

function renderProgress(line, percent, description = "") {
  if (Number.isFinite(percent)) {
    line.bar.value = percent;
  } else {
    line.bar.removeAttribute("value");
  }
  line.status.textContent = Number.isFinite(percent) ? `${percent.toFixed(1)}% ${description}` : description;
}

function renderSystem(metrics, encodingOnGpu) {
  return [
    encodingOnGpu && metrics.gpu_name,
    encodingOnGpu && metrics.encode_percent != null && `GPU encode ${metrics.encode_percent}%`,
    encodingOnGpu && metrics.decode_percent != null && `GPU decode ${metrics.decode_percent}%`,
    encodingOnGpu && metrics.vram_used_mib != null && (metrics.vram_total_mib != null
      ? `VRAM ${metrics.vram_used_mib}/${metrics.vram_total_mib} MiB` : `VRAM ${metrics.vram_used_mib} MiB`),
    metrics.cpu_percent != null && `CPU ${metrics.cpu_percent.toFixed(1)}%`,
    metrics.ram_used_bytes != null && `RAM ${size(metrics.ram_used_bytes)}/${size(metrics.ram_total_bytes)}`,
  ].filter(Boolean).join(" · ");
}

export function attachCompanion(reloadVideos) {
  const byId = id => document.getElementById(id);
  const form = byId("companion-upload");
  const fields = byId("companion-inputs");
  const dropzone = byId("dropzone");
  const input = byId("companion-file");
  const title = byId("companion-title");
  const info = byId("companion-file-info");
  const submit = byId("companion-submit");
  const status = byId("companion-status");
  const connection = byId("connection-state");
  const connectButton = byId("companion-connect");
  const transfer = byId("companion-transfer");
  const system = byId("companion-system");
  const jobs = byId("companion-jobs");
  const processingView = byId("processing-view");
  const cards = new Map();
  const published = new Set();
  const pendingTransfers = [];
  const transferCards = new Set();
  let access, timer, polling = false, pollAgain = false, connected = false;
  let selection = [], transferLimit = 1, activeTransfers = 0;
  const isLocal = location.origin === LOOPBACK;
  byId("companion-local").hidden = isLocal;

  async function request(path, auth, method = "GET") {
    const scope = requestSignal([auth.abort.signal], 10_000);
    try {
      const response = await fetch(LOOPBACK + path, {
        method, redirect: "error", credentials: "omit", cache: "no-store",
        headers: {Authorization: `Bearer ${auth.token}`}, signal: scope.signal,
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
      return data;
    } finally {
      scope.close();
    }
  }

  async function jobAction(id, button, action) {
    const auth = access;
    button.disabled = true;
    try {
      await request(`/api/companion/jobs/${id}/${action}`, auth, "POST");
      if (access === auth) {
        notice(status, action === "retry" ? "Đã đưa tác vụ vào hàng đợi." : "Đã hủy tác vụ đang chờ.");
        void poll();
      }
    } catch (error) {
      if (access === auth) notice(status, error.message, "error");
    } finally {
      button.disabled = false;
    }
  }

  function renderJobs(items) {
    processingView.hidden = !items.length;
    const ids = new Set(items.map(item => item.id));
    for (const [id, card] of cards) {
      if (!ids.has(id)) {
        card.row.remove();
        cards.delete(id);
      }
    }
    let publication = false;
    for (const job of items) {
      if (!cards.has(job.id)) {
        const row = document.createElement("article");
        row.className = "panel job-card";
        const heading = document.createElement("div");
        heading.className = "job-heading";
        const name = document.createElement("h3");
        const state = badge("");
        const details = document.createElement("p");
        details.className = "job-summary";
        const checks = document.createElement("div");
        checks.className = "actions job-checks";
        const verified = badge("");
        const cleanup = badge("");
        const error = document.createElement("p");
        error.className = "notice";
        const bars = document.createElement("div");
        bars.className = "job-bars";
        const processing = progressLine("FFmpeg");
        const uploading = progressLine("Upload R2");
        const button = document.createElement("button");
        button.className = "button";
        button.type = "button";
        button.textContent = "Thử lại";
        button.addEventListener("click", () => void jobAction(job.id, button, "retry"));
        const cancel = document.createElement("button");
        cancel.className = "button quiet";
        cancel.type = "button";
        cancel.textContent = "Hủy tác vụ đang chờ";
        cancel.addEventListener("click", () => void jobAction(job.id, cancel, "cancel"));
        const audit = document.createElement("p");
        audit.className = "job-summary";
        heading.append(name, state);
        checks.append(verified, cleanup);
        bars.append(processing.row, uploading.row);
        row.append(heading, details, checks, bars, audit, error, button, cancel);
        jobs.append(row);
        cards.set(job.id, {row, name, state, details, checks, verified, cleanup, error,
          bars, processing, uploading, button, cancel, audit});
      }
      const card = cards.get(job.id);
      card.name.textContent = job.title;
      const tone = job.phase === "READY" ? "success" : job.phase === "FAILED" ? "error" : "info";
      card.row.dataset.tone = tone;
      notice(card.state, PHASES[job.phase] ?? job.phase, tone);
      const details = [job.original_size != null && `MP4 ${size(job.original_size)}`,
        job.input_received_bytes > 0 && "Windows đã nhận MP4 100%", job.mode?.toUpperCase(), job.encoder,
        job.hardware_decode && "giải mã CUDA",
        job.elapsed_seconds != null && `Đã chạy ${clock(job.elapsed_seconds)}`,
        job.segments_created != null && `Segment tạo ${job.segments_created}, upload ${job.segments_uploaded}, xác minh ${job.segments_verified ?? job.segments_uploaded}`,
      ];
      card.details.textContent = details.filter(Boolean).join(" · ");
      card.details.hidden = !card.details.textContent;
      const verification = {running: "Đang kiểm tra SHA-256", verified: "Đã xác minh SHA-256",
        incomplete: "Xác minh chưa hoàn tất"}[job.verification];
      const cleanupState = {CLEANUP_PENDING: "Chờ dọn tệp tạm", CLEANUP_IN_PROGRESS: "Đang dọn tệp tạm",
        CLEANUP_COMPLETED: "Đã dọn tệp tạm", CLEANUP_PARTIAL: "Dọn tệp tạm một phần",
        CLEANUP_FAILED: "Dọn tệp tạm còn chờ", running: "Đang dọn tệp tạm",
        CLEANUP_SKIPPED: "Không có tệp tạm cần dọn theo cấu hình",
        done: "Đã dọn tệp tạm", failed: "Dọn tệp tạm còn chờ"}[job.cleanup];
      const cleanupDone = ["CLEANUP_COMPLETED", "done"].includes(job.cleanup);
      notice(card.verified, verification ?? "", job.verification === "verified" ? "success" : "warning");
      notice(card.cleanup, cleanupState ?? "", cleanupDone ? "success" : "warning");
      card.verified.hidden = !verification;
      card.cleanup.hidden = !cleanupState;
      card.checks.hidden = !verification && !cleanupState;
      notice(card.error, job.error ?? "", "error");
      const cleanupFailed = ["CLEANUP_PARTIAL", "CLEANUP_FAILED", "failed"].includes(job.cleanup);
      card.button.hidden = !["FAILED", "CANCELLED"].includes(job.phase) && !cleanupFailed;
      card.button.textContent = cleanupFailed && job.phase === "READY" ? "Thử dọn tệp lại" : "Thử lại";
      card.cancel.hidden = job.phase !== "QUEUED";
      card.bars.hidden = ["QUEUED", "ANALYZING", "CANCELLED"].includes(job.phase);
      const result = job.cleanup_audit || {};
      const early = job.early_cleanup || {};
      card.audit.textContent = [
        (early.files || result.checked_at) && `Đã xóa ${(early.segments || 0) + (result.segments_deleted || 0)} segment · Giải phóng ${size((early.bytes || 0) + (result.freed_bytes || 0))}`,
        result.checked_at && `Còn ${result.remaining_segments} segment · ${size(result.remaining_bytes)} media/tệp tạm`,
      ].filter(Boolean).join(" · ");
      card.audit.hidden = !card.audit.textContent;
      if (result.remaining?.length) {
        const remaining = result.remaining.map(item => `${item.path} — ${item.reason}`).join(" · ");
        notice(card.error, [job.error, remaining].filter(Boolean).join(" · "), "error");
      }
      const processingEta = !job.ffmpeg_done && job.duration && job.speed
        ? clock((job.duration - job.media_seconds) / job.speed) : null;
      const uploadEta = job.total_bytes && job.bytes_per_second > 0 && job.transfer_bytes < job.total_bytes
        ? clock((job.total_bytes - job.transfer_bytes) / job.bytes_per_second) : null;
      renderProgress(card.processing, job.ffmpeg_done ? 100 :
        job.duration ? Math.min(99.9, percentage(job.media_seconds, job.duration)) : null,
        [!job.ffmpeg_done && job.speed && `${job.speed.toFixed(2)}×`, processingEta && `ETA ${processingEta}`]
          .filter(Boolean).join(" · "));
      renderProgress(card.uploading, job.total_bytes ? percentage(job.uploaded_bytes, job.total_bytes) : null,
        job.transfer_bytes == null ? "" : [
          `R2 xác nhận ${size(job.uploaded_bytes)}` + (job.total_bytes ? ` / ${size(job.total_bytes)}` : " · Chưa biết tổng"),
          job.transfer_bytes > job.uploaded_bytes && `Đã gửi ${size(job.transfer_bytes)}`,
          job.bytes_per_second != null && `${(job.bytes_per_second / 1e6).toFixed(2)} MB/s trung bình`,
          uploadEta && `ETA ${uploadEta}`,
        ].filter(Boolean).join(" · "));
      if ((job.phase === "READY" || job.published) && !published.has(job.id)) {
        published.add(job.id);
        publication = true;
      }
    }
    if (publication) void reloadVideos();
  }

  async function poll() {
    if (!access) return;
    if (polling) {
      pollAgain = true;
      return;
    }
    clearTimeout(timer);
    const auth = access;
    polling = true;
    try {
      const data = await request("/api/companion/jobs", auth);
      if (access !== auth) return;
      if (!connected) notice(status, "");
      connected = true;
      notice(connection, "Đã kết nối", "success");
      input.multiple = data.multiple === true;
      transferLimit = data.transfer_limit ?? 1;
      form.hidden = false;
      renderJobs(data.jobs);
      system.textContent = renderSystem(data.system, data.jobs.some(job => job.encoder === "h264_nvenc" &&
        job.phase === "PROCESSING" && !job.ffmpeg_done));
      if (activeTransfers || data.jobs.some(job => !["READY", "FAILED", "CANCELLED"].includes(job.phase))) {
        timer = setTimeout(() => void poll(), Math.max(100, data.interval_ms));
      }
    } catch (error) {
      if (access !== auth) return;
      connected = false;
      notice(connection, "Mất kết nối", "error");
      notice(status, error instanceof TypeError
        ? "Không kết nối được companion. Kiểm tra ứng dụng Windows và quyền mạng cục bộ, hoặc mở companion cục bộ."
        : error.message, "error");
    } finally {
      if (access === auth) {
        polling = false;
        if (pollAgain) {
          pollAgain = false;
          void poll();
        }
      }
    }
  }

  function select(files) {
    const chosen = Array.from(files);
    selection = chosen.filter(file => /\.mp4$/i.test(file.name) && file.size);
    if (!input.multiple) selection = selection.slice(0, 1);
    if (selection.length) {
      info.textContent = selection.map(file => `${file.name} · ${size(file.size)}`).join(" | ");
    } else {
      info.textContent = "Chọn một tệp MP4 có dữ liệu.";
    }
    title.disabled = selection.length > 1;
    submit.disabled = !selection.length;
  }

  function send(auth, transferJob) {
    const {file, title: sendTitle, line} = transferJob;
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      transferJob.xhr = xhr;
      xhr.open("POST", LOOPBACK + "/api/companion/jobs");
      xhr.responseType = "json";
      xhr.setRequestHeader("Authorization", `Bearer ${auth.token}`);
      xhr.setRequestHeader("Content-Type", "video/mp4");
      xhr.setRequestHeader("X-Filename", encodeURIComponent(file.name));
      xhr.setRequestHeader("X-Video-Title", encodeURIComponent(sendTitle));
      renderProgress(line, 0, PHASES.TRANSFERRING);
      const abort = () => xhr.abort();
      auth.abort.signal.addEventListener("abort", abort, {once: true});
      xhr.upload.onprogress = event => {
        const percent = percentage(event.loaded, file.size);
        renderProgress(line, percent, `· ${size(event.loaded)} / ${size(file.size)}`);
      };
      xhr.onload = () => xhr.status === 202 ? resolve(xhr.response) :
        reject(new Error(xhr.response?.detail || `HTTP ${xhr.status}`));
      xhr.onerror = () => reject(new Error("Gửi MP4 thất bại. Kiểm tra kết nối hoặc quyền mạng cục bộ."));
      xhr.onabort = () => reject(new DOMException("Đã hủy gửi MP4.", "AbortError"));
      xhr.onloadend = () => {
        auth.abort.signal.removeEventListener("abort", abort);
        transferJob.xhr = null;
      };
      xhr.send(file);
    });
  }

  async function uploadOne(entry, auth) {
    activeTransfers++;
    entry.row.dataset.phase = "TRANSFERRING";
    try {
      await send(auth, entry);
      if (auth !== access) return;
      entry.row.dataset.phase = "ACCEPTED";
      renderProgress(entry.line, 100, "· Windows đã tiếp nhận MP4");
      entry.cancel.hidden = true;
      entry.file = null;
      void poll();
    } catch (error) {
      if (auth !== access) return;
      entry.row.dataset.phase = error.name === "AbortError" ? "CANCELLED" : "FAILED";
      renderProgress(entry.line, entry.line.bar.value, `· ${error.message}`);
      entry.cancel.hidden = true;
      entry.retry.hidden = false;
    } finally {
      if (auth === access) {
        activeTransfers--;
        startTransfers();
      }
    }
  }

  function startTransfers() {
    while (access && activeTransfers < transferLimit && pendingTransfers.length) {
      void uploadOne(pendingTransfers.shift(), access);
    }
  }

  function enqueue(file, sendTitle) {
    const row = document.createElement("article");
    row.className = "panel job-card";
    const line = progressLine(`${file.name} · ${size(file.size)} · Truyền MP4`);
    const retry = document.createElement("button");
    const cancel = document.createElement("button");
    retry.type = cancel.type = "button";
    retry.className = "button";
    cancel.className = "button quiet";
    retry.textContent = "Thử gửi lại";
    cancel.textContent = "Hủy truyền";
    const entry = {file, title: sendTitle, row, line, retry, cancel};
    const queue = () => {
      row.dataset.phase = "QUEUED";
      retry.hidden = true;
      cancel.hidden = false;
      renderProgress(line, 0, "· Đang chờ truyền");
      pendingTransfers.push(entry);
      startTransfers();
    };
    retry.addEventListener("click", queue);
    cancel.addEventListener("click", () => {
      if (entry.xhr) {
        entry.xhr.abort();
        return;
      }
      const index = pendingTransfers.indexOf(entry);
      if (index < 0) return;
      pendingTransfers.splice(index, 1);
      row.dataset.phase = "CANCELLED";
      renderProgress(line, 0, "· Đã hủy");
      cancel.hidden = true;
      retry.hidden = false;
    });
    row.append(line.row, retry, cancel);
    transfer.append(row);
    transferCards.add(entry);
    transfer.hidden = false;
    queue();
  }

  connectButton.addEventListener("click", () => {
    if (!connected) notice(connection, "Đang kết nối…", "info");
    void poll();
  });
  input.addEventListener("change", () => select(input.files));
  fields.addEventListener("dragover", event => {
    event.preventDefault();
    if (dropzone.contains(event.target)) dropzone.classList.add("is-dragging");
  });
  dropzone.addEventListener("dragleave", event => {
    if (!dropzone.contains(event.relatedTarget)) dropzone.classList.remove("is-dragging");
  });
  fields.addEventListener("drop", event => {
    event.preventDefault();
    dropzone.classList.remove("is-dragging");
    select(event.dataTransfer.files);
  });
  form.addEventListener("submit", event => {
    event.preventDefault();
    if (!selection.length || !access) return;
    for (const entry of transferCards) {
      if (entry.file === null) {
        entry.row.remove();
        transferCards.delete(entry);
      }
    }
    const sendTitle = selection.length === 1 ? title.value.trim() : "";
    for (const file of selection) enqueue(file, sendTitle);
    notice(status, `Đã thêm ${selection.length} video vào hàng đợi truyền.`);
    form.reset();
    select([]);
    info.textContent = "";
  });

  return {
    async login(auth) {
      access = auth;
      if (isLocal) {
        void poll();
        return;
      }
      try {
        const permission = await navigator.permissions.query({name: "loopback-network"});
        if (access === auth && permission.state === "granted") void poll();
      } catch {
        // Trình duyệt có thể hỗ trợ kết nối qua nút mà không có tên quyền này.
      }
    },
    reset() {
      access = null;
      activeTransfers = 0;
      pendingTransfers.length = 0;
      transferCards.clear();
      clearTimeout(timer);
      connected = polling = pollAgain = false;
      form.hidden = transfer.hidden = true;
      form.reset();
      select([]);
      transfer.replaceChildren();
      notice(connection, "Chưa kết nối");
      notice(status, "");
      info.textContent = system.textContent = "";
      dropzone.classList.remove("is-dragging");
      processingView.hidden = true;
      jobs.replaceChildren();
      cards.clear();
      published.clear();
    },
  };
}
