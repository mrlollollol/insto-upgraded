(() => {
  "use strict";

  const state = {
    csrf: "",
    activeTarget: "",
    activeSubtab: "posts",
    confirmAction: null,
  };

  const FA_DIGITS = "۰۱۲۳۴۵۶۷۸۹";
  function faNum(val) {
    return String(val).replace(/\d/g, (d) => FA_DIGITS[Number(d)]);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function showGlobalAlert(msg, kind = "error") {
    const box = document.getElementById("global-alert");
    if (!msg) {
      box.classList.add("hidden");
      return;
    }
    box.textContent = msg;
    box.className = `alert ${kind === "ok" ? "alert-ok" : "alert-error"}`;
  }

  async function apiFetch(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (opts.body && !headers["Content-Type"]) {
      headers["Content-Type"] = "application/json";
    }
    if (opts.method && opts.method !== "GET" && state.csrf) {
      headers["X-CSRF-Token"] = state.csrf;
    }
    const resp = await fetch(`./${path.replace(/^\//, "")}`, {
      ...opts,
      headers,
      credentials: "same-origin",
    });
    const isJson = (resp.headers.get("content-type") || "").includes("application/json");
    const data = isJson ? await resp.json() : null;
    if (!resp.ok) {
      const errMsg = (data && data.detail) || `خطا (${faNum(resp.status)})`;
      const err = new Error(errMsg);
      err.status = resp.status;
      throw err;
    }
    return data;
  }

  function setLoggedIn(authenticated) {
    document.getElementById("login-view").classList.toggle("hidden", authenticated);
    document.getElementById("dashboard-view").classList.toggle("hidden", !authenticated);
  }

  async function loadStatus() {
    try {
      const st = await apiFetch("api/status");
      const badge = document.getElementById("status-badge");
      if (st.backend_ready) {
        badge.textContent = `متصل (${st.backend})`;
        badge.className = "badge badge-ok";
      } else {
        badge.textContent = "نیاز به تنظیم توکن";
        badge.className = "badge badge-warn";
      }
      document.getElementById("quota-pill").textContent =
        st.quota_remaining !== null ? `سهمیه: ${faNum(st.quota_remaining)}` : "سهمیه: —";
      document.getElementById("disk-pill").textContent = `دیسک آزاد: ${faNum(st.disk_free_mb)} MB`;
      document.getElementById("cfg-backend").value = st.backend || "hikerapi";
      document.getElementById("cfg-hq").checked = Boolean(st.hq_media_upgrade);
      toggleBackendFields();
    } catch (_) {
      // ignore non-critical status error
    }
  }

  async function bootstrap() {
    try {
      const me = await apiFetch("api/me");
      state.csrf = me.csrf;
      setLoggedIn(true);
      await loadStatus();
    } catch (_) {
      setLoggedIn(false);
    }
  }

  function openConfirm(title, body, onConfirm) {
    document.getElementById("confirm-title").textContent = title;
    document.getElementById("confirm-body").textContent = body;
    state.confirmAction = onConfirm;
    document.getElementById("confirm-modal").classList.remove("hidden");
  }

  function closeConfirm() {
    state.confirmAction = null;
    document.getElementById("confirm-modal").classList.add("hidden");
  }

  document.getElementById("confirm-cancel").addEventListener("click", closeConfirm);
  document.getElementById("confirm-ok").addEventListener("click", async () => {
    const fn = state.confirmAction;
    closeConfirm();
    if (fn) await fn();
  });

  document.getElementById("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const errBox = document.getElementById("login-error");
    errBox.classList.add("hidden");
    const password = document.getElementById("login-password").value;
    try {
      const res = await apiFetch("api/login", {
        method: "POST",
        body: JSON.stringify({ password }),
      });
      state.csrf = res.csrf;
      document.getElementById("login-password").value = "";
      setLoggedIn(true);
      await loadStatus();
    } catch (err) {
      errBox.textContent = err.message;
      errBox.classList.remove("hidden");
    }
  });

  document.getElementById("logout-btn").addEventListener("click", async () => {
    try {
      await apiFetch("api/logout", { method: "POST" });
    } catch (_) {
      // ignore
    }
    state.csrf = "";
    setLoggedIn(false);
  });

  // Main tabs
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const tab = btn.dataset.tab;
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".tab-panel").forEach((panel) => {
        panel.classList.toggle("hidden", panel.id !== `tab-${tab}`);
      });
      showGlobalAlert("");
      if (tab === "watches") await loadWatches();
    });
  });

  function renderProfileCard(p) {
    const card = document.getElementById("profile-card");
    card.replaceChildren();

    const header = el("div", "profile-header");
    if (p.avatar_dl) {
      const img = el("img", "avatar-img");
      img.src = `./${p.avatar_dl}`;
      img.alt = p.username;
      header.appendChild(img);
    }

    const meta = el("div", "profile-meta");
    const uname = el("span", "profile-username", `@${p.username}`);
    meta.appendChild(uname);
    if (p.is_verified) meta.appendChild(el("span", "badge badge-ok", "تاییدشده"));
    if (p.is_private) meta.appendChild(el("span", "badge badge-warn", "خصوصی"));

    if (p.full_name) meta.appendChild(el("div", "", p.full_name));
    if (p.biography) meta.appendChild(el("p", "bio-text", p.biography));
    if (p.about && (p.about.country || p.about.date)) {
      const infoTxt = [p.about.country, p.about.date].filter(Boolean).join(" · ");
      meta.appendChild(el("p", "muted-text", infoTxt));
    }
    header.appendChild(meta);

    if (p.avatar_dl) {
      const dlBtn = el("a", "btn btn-outline btn-sm", "دانلود آواتار HD");
      dlBtn.href = `./${p.avatar_dl}?download=1`;
      header.appendChild(dlBtn);
    }

    const stats = el("div", "stats-row");
    [
      ["پست", p.media_count],
      ["دنبال‌کننده", p.follower_count],
      ["دنبال‌شونده", p.following_count],
    ].forEach(([lbl, val]) => {
      const box = el("div", "stat-box");
      box.appendChild(el("span", "stat-val", faNum(Number(val || 0).toLocaleString("en-US"))));
      box.appendChild(el("span", "stat-lbl", lbl));
      stats.appendChild(box);
    });

    card.appendChild(header);
    card.appendChild(stats);
  }

  function renderMediaCards(items, container, kind = "post") {
    container.replaceChildren();
    if (!items.length) {
      container.appendChild(el("div", "empty-box", "موردی یافت نشد."));
      return;
    }

    items.forEach((item) => {
      const card = el("article", "media-card");
      const thumbSrc = item.thumb_dl || item.cover_dl || item.dl_url;
      if (thumbSrc) {
        const img = el("img", "media-thumb");
        img.loading = "lazy";
        img.src = `./${thumbSrc}`;
        img.alt = item.code || item.title || item.pk;
        card.appendChild(img);
      }

      const body = el("div", "media-body");
      const topMeta = el("div", "media-meta");
      if (kind === "highlight") {
        topMeta.appendChild(el("span", "", item.title || "بدون عنوان"));
        topMeta.appendChild(el("span", "", `${faNum(item.item_count || 0)} مورد`));
        body.appendChild(topMeta);
        const openBtn = el("button", "btn btn-outline btn-sm", "مشاهده و دانلود آیتم‌ها");
        openBtn.type = "button";
        openBtn.addEventListener("click", () => loadHighlightItems(item.pk));
        body.appendChild(openBtn);
      } else {
        const typeLabel =
          item.media_type === "video"
            ? "ویدئو"
            : item.media_type === "carousel"
            ? "آلبوم"
            : "تصویر";
        topMeta.appendChild(el("span", "", typeLabel));
        topMeta.appendChild(el("span", "", item.taken_at_jalali || ""));
        body.appendChild(topMeta);

        if (item.caption) {
          body.appendChild(el("p", "media-caption", item.caption));
        }

        if (item.like_count !== undefined) {
          const statsLine = el("div", "media-meta");
          statsLine.appendChild(el("span", "", `لایک: ${faNum(item.like_count)}`));
          statsLine.appendChild(el("span", "", `کامنت: ${faNum(item.comment_count || 0)}`));
          body.appendChild(statsLine);
        }

        const dlWrap = el("div", "dl-list");
        if (item.media_items && item.media_items.length) {
          item.media_items.forEach((m, idx) => {
            const label =
              item.media_items.length > 1 ? `دانلود اسلاید ${faNum(idx + 1)}` : "دانلود کیفیت اصلی";
            const a = el("a", "btn btn-primary btn-sm", label);
            a.href = `./${m.dl_url}?download=1`;
            dlWrap.appendChild(a);
          });
        } else if (item.dl_url) {
          const a = el("a", "btn btn-primary btn-sm", "دانلود کیفیت اصلی");
          a.href = `./${item.dl_url}?download=1`;
          dlWrap.appendChild(a);
        }
        body.appendChild(dlWrap);
      }
      card.appendChild(body);
      container.appendChild(card);
    });
  }

  async function loadSubtab(subtab) {
    if (!state.activeTarget) return;
    state.activeSubtab = subtab;
    document
      .querySelectorAll(".subtab-btn")
      .forEach((b) => b.classList.toggle("active", b.dataset.subtab === subtab));
    const loading = document.getElementById("media-loading");
    const grid = document.getElementById("media-grid");
    grid.replaceChildren();
    loading.classList.remove("hidden");
    try {
      const hq = document.getElementById("hq-toggle").checked ? "true" : "false";
      if (subtab === "posts") {
        const res = await apiFetch(
          `api/posts?username=${encodeURIComponent(state.activeTarget)}&limit=12&hq=${hq}`
        );
        renderMediaCards(res.items || [], grid, "post");
      } else if (subtab === "stories") {
        const res = await apiFetch(
          `api/stories?username=${encodeURIComponent(state.activeTarget)}`
        );
        renderMediaCards(res.items || [], grid, "story");
      } else {
        const res = await apiFetch(
          `api/highlights?username=${encodeURIComponent(state.activeTarget)}`
        );
        renderMediaCards(res.items || [], grid, "highlight");
      }
      await loadStatus();
    } catch (err) {
      showGlobalAlert(err.message);
    } finally {
      loading.classList.add("hidden");
    }
  }

  async function loadHighlightItems(pk) {
    const loading = document.getElementById("media-loading");
    const grid = document.getElementById("media-grid");
    grid.replaceChildren();
    loading.classList.remove("hidden");
    try {
      const res = await apiFetch(`api/highlights/${encodeURIComponent(pk)}`);
      renderMediaCards(res.items || [], grid, "story");
    } catch (err) {
      showGlobalAlert(err.message);
    } finally {
      loading.classList.add("hidden");
    }
  }

  document.querySelectorAll(".subtab-btn").forEach((btn) => {
    btn.addEventListener("click", () => loadSubtab(btn.dataset.subtab));
  });

  document.getElementById("profile-search-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    showGlobalAlert("");
    const username = document.getElementById("target-username").value.trim().replace(/^@/, "");
    if (!username) return;
    document.getElementById("profile-empty").classList.add("hidden");
    document.getElementById("profile-result").classList.add("hidden");
    document.getElementById("profile-loading").classList.remove("hidden");
    try {
      const profile = await apiFetch(`api/profile?username=${encodeURIComponent(username)}`);
      state.activeTarget = profile.username;
      renderProfileCard(profile);
      document.getElementById("profile-result").classList.remove("hidden");
      await loadSubtab("posts");
    } catch (err) {
      showGlobalAlert(err.message);
      document.getElementById("profile-empty").classList.remove("hidden");
    } finally {
      document.getElementById("profile-loading").classList.add("hidden");
    }
  });

  document.querySelectorAll(".export-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (!state.activeTarget) return;
      const kind = btn.dataset.kind;
      window.location.href = `./api/export/${kind}?username=${encodeURIComponent(state.activeTarget)}&limit=25`;
    });
  });

  document.getElementById("post-link-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    showGlobalAlert("");
    const ref = document.getElementById("post-ref-input").value.trim();
    if (!ref) return;
    const grid = document.getElementById("link-result");
    const loading = document.getElementById("link-loading");
    grid.replaceChildren();
    loading.classList.remove("hidden");
    try {
      const post = await apiFetch(`api/post?ref=${encodeURIComponent(ref)}&hq=true`);
      renderMediaCards([post], grid, "post");
      await loadStatus();
    } catch (err) {
      showGlobalAlert(err.message);
    } finally {
      loading.classList.add("hidden");
    }
  });

  async function loadWatches() {
    const list = document.getElementById("watches-list");
    list.replaceChildren();
    try {
      const res = await apiFetch("api/watches");
      const items = res.items || [];
      if (!items.length) {
        list.appendChild(el("div", "empty-box", "هنوز هیچ پیجی برای پایش ثبت نشده است."));
        return;
      }
      items.forEach((w) => {
        const row = el("div", "watch-row");
        const left = el("div", "stack");
        left.style.gap = "4px";
        left.appendChild(el("strong", "ltr-input", `@${w.user}`));
        const metaTxt = `بازه: ${faNum(Math.round(w.interval_seconds / 60))} دقیقه · وضعیت: ${
          w.status === "active" ? "فعال" : "متوقف"
        } · آخرین بررسی: ${w.last_ok_jalali || "—"}`;
        left.appendChild(el("span", "muted-text", metaTxt));
        if (w.last_error) left.appendChild(el("span", "alert-error", w.last_error));

        const delBtn = el("button", "btn btn-danger btn-sm", "حذف");
        delBtn.type = "button";
        delBtn.addEventListener("click", () => {
          openConfirm("حذف پایش", `آیا از حذف @${w.user} از فهرست پایش مطمئن هستید؟`, async () => {
            await apiFetch(`api/watches/${encodeURIComponent(w.user)}`, { method: "DELETE" });
            showGlobalAlert(`@${w.user} حذف شد.`, "ok");
            await loadWatches();
            await loadStatus();
          });
        });
        row.appendChild(left);
        row.appendChild(delBtn);
        list.appendChild(row);
      });
    } catch (err) {
      showGlobalAlert(err.message);
    }
  }

  document.getElementById("watch-add-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    showGlobalAlert("");
    const username = document.getElementById("watch-username").value.trim().replace(/^@/, "");
    const interval = Number(document.getElementById("watch-interval").value || 300);
    try {
      await apiFetch("api/watches", {
        method: "POST",
        body: JSON.stringify({ username, interval_seconds: interval }),
      });
      document.getElementById("watch-username").value = "";
      showGlobalAlert(`@${username} به فهرست پایش اضافه شد.`, "ok");
      await loadWatches();
      await loadStatus();
    } catch (err) {
      showGlobalAlert(err.message);
    }
  });

  function toggleBackendFields() {
    const val = document.getElementById("cfg-backend").value;
    document.getElementById("hiker-fields").classList.toggle("hidden", val !== "hikerapi" && val !== "hybrid");
    document.getElementById("websession-fields").classList.toggle("hidden", val !== "websession" && val !== "hybrid");
    document.getElementById("aio-fields").classList.toggle("hidden", val !== "aiograpi" && val !== "hybrid");
  }

  document.getElementById("cfg-backend").addEventListener("change", toggleBackendFields);

  document.getElementById("settings-form").addEventListener("submit", (e) => {
    e.preventDefault();
    showGlobalAlert("");
    const payload = {
      backend: document.getElementById("cfg-backend").value,
      hiker_token: document.getElementById("cfg-hiker-token").value || null,
      hiker_proxy: document.getElementById("cfg-hiker-proxy").value || null,
      websession_cookie: document.getElementById("cfg-ws-cookie").value || null,
      aiograpi_username: document.getElementById("cfg-aio-user").value || null,
      aiograpi_password: document.getElementById("cfg-aio-pass").value || null,
      aiograpi_totp_seed: document.getElementById("cfg-aio-totp").value || null,
      hq_media_upgrade: document.getElementById("cfg-hq").checked,
    };
    openConfirm(
      "ذخیره تنظیمات",
      "تنظیمات اتصال ذخیره و بک‌اند مجدداً راه‌اندازی شود؟",
      async () => {
        try {
          const res = await apiFetch("api/settings", {
            method: "POST",
            body: JSON.stringify(payload),
          });
          document.getElementById("cfg-hiker-token").value = "";
          document.getElementById("cfg-ws-cookie").value = "";
          document.getElementById("cfg-aio-pass").value = "";
          document.getElementById("cfg-aio-totp").value = "";
          if (res.backend_ready) {
            showGlobalAlert("تنظیمات با موفقیت ذخیره و اتصال برقرار شد.", "ok");
          } else {
            showGlobalAlert(res.backend_error || "تنظیمات ذخیره شد اما اتصال برقرار نشد.");
          }
          await loadStatus();
        } catch (err) {
          showGlobalAlert(err.message);
        }
      }
    );
  });

  bootstrap();
})();
