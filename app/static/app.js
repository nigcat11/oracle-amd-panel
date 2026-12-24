(function () {
  "use strict";

  const CSRF = (document.querySelector('meta[name="csrf-token"]') || {}).content || "";

  function esc(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function setMsg(el, text, ok) {
    if (!el) return;
    el.textContent = text || "";
    el.className = "msg " + (ok === true ? "ok" : ok === false ? "error" : "");
  }

  async function api(path, options) {
    const opts = Object.assign({}, options || {});
    opts.headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
    if (opts.method && opts.method !== "GET") opts.headers["X-CSRF-Token"] = CSRF;
    const res = await fetch(path, opts);
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (res.status === 401 && data && (data.detail === "not_authenticated" || data.detail === "not_initialized")) {
      window.location.href = data.detail === "not_initialized" ? "/setup" : "/login";
      throw new Error("unauthorized");
    }
    return { status: res.status, ok: res.ok, data: data };
  }

  function fmtTime(value) {
    if (!value) return "-";
    return String(value).replace("T", " ").replace("Z", "").slice(0, 19);
  }

  // ---------------- setup ----------------
  function initSetup() {
    const form = document.getElementById("setup-form");
    const msgEl = document.getElementById("msg");
    form.addEventListener("submit", async function (e) {
      e.preventDefault();
      const data = new FormData(form);
      const password = data.get("password") || "";
      const confirm = data.get("confirm") || "";
      if (password.length < 8) { setMsg(msgEl, "密码长度不得少于 8 位", false); return; }
      if (password !== confirm) { setMsg(msgEl, "两次输入的密码不一致", false); return; }
      const r = await api("/api/setup", {
        method: "POST",
        body: JSON.stringify({ username: data.get("username") || "admin", password: password, confirm: confirm }),
      });
      if (r.ok) { setMsg(msgEl, "设置成功，正在进入面板…", true); window.location.href = "/"; }
      else { setMsg(msgEl, (r.data && r.data.message) || "设置失败", false); }
    });
  }

  // ---------------- login ----------------
  function initLogin() {
    const form = document.getElementById("login-form");
    const msgEl = document.getElementById("msg");
    form.addEventListener("submit", async function (e) {
      e.preventDefault();
      const data = new FormData(form);
      const r = await api("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ username: data.get("username") || "admin", password: data.get("password") || "" }),
      });
      if (r.ok) { window.location.href = "/"; }
      else { setMsg(msgEl, (r.data && r.data.message) || "登录失败", false); }
    });
  }

  // ---------------- profiles ----------------
  async function initProfiles() {
    const form = document.getElementById("profile-form");
    const msgEl = document.getElementById("profile-msg");
    const tbody = document.querySelector("#profiles-table tbody");
    const pemFileInput = document.getElementById("pem-file");
    const pemArea = form.querySelector('textarea[name="pem"]');
    const pemStatus = document.getElementById("pem-file-status");

    function looksLikePem(text) {
      return text.indexOf("-----BEGIN") !== -1 && text.indexOf("PRIVATE KEY") !== -1;
    }

    function applyPemFile(file) {
      if (!file || !pemArea) return;
      const reader = new FileReader();
      reader.onload = function (ev) {
        const text = String((ev && ev.target && ev.target.result) || "");
        if (looksLikePem(text)) {
          pemArea.value = text;
          setMsg(pemStatus, "已载入文件：" + file.name, true);
        } else {
          setMsg(pemStatus, "所选文件不是有效的 PEM 私钥", false);
        }
      };
      reader.onerror = function () {
        setMsg(pemStatus, "读取文件失败，请重试", false);
      };
      reader.readAsText(file);
    }

    if (pemFileInput) {
      pemFileInput.addEventListener("change", function () {
        applyPemFile(pemFileInput.files && pemFileInput.files[0]);
      });
      const dropZone = pemFileInput.closest(".pem-upload");
      if (dropZone) {
        ["dragenter", "dragover"].forEach(function (evt) {
          dropZone.addEventListener(evt, function (e) {
            e.preventDefault();
            dropZone.classList.add("dragover");
          });
        });
        ["dragleave", "dragend"].forEach(function (evt) {
          dropZone.addEventListener(evt, function () {
            dropZone.classList.remove("dragover");
          });
        });
        dropZone.addEventListener("drop", function (e) {
          e.preventDefault();
          dropZone.classList.remove("dragover");
          const files = e.dataTransfer && e.dataTransfer.files;
          if (files && files[0]) applyPemFile(files[0]);
        });
      }
    }

    async function load() {
      const r = await api("/api/profiles");
      if (!r.ok) return;
      const rows = (r.data && r.data.profiles) || [];
      tbody.innerHTML = rows.map(function (p) {
        return "<tr><td>" + p.id + "</td><td>" + esc(p.name) + "</td><td>" + esc(p.region) +
          "</td><td>" + esc(p.home_region) + "</td><td>" + (p.ssh_public_key ? "已设置" : "未设置") +
          "</td><td>" + esc(p.validation_status) + "</td><td>" + p.task_count + "</td></tr>";
      }).join("") || '<tr><td colspan="7" class="muted">暂无 Profile</td></tr>';
    }

    form.addEventListener("submit", async function (e) {
      e.preventDefault();
      const data = new FormData(form);
      const payload = {};
      ["name", "user_ocid", "tenancy_ocid", "fingerprint", "region", "pem", "ssh_public_key"].forEach(function (k) {
        payload[k] = data.get(k);
      });
      const r = await api("/api/profiles", { method: "POST", body: JSON.stringify(payload) });
      if (r.ok) {
        setMsg(msgEl, "保存成功", true);
        form.reset();
        setMsg(pemStatus, "", null);
        load();
      } else {
        let text = (r.data && r.data.message) || "保存失败";
        if (r.data && r.data.home_region) text += "（home region：" + r.data.home_region + "）";
        setMsg(msgEl, text, false);
      }
    });
    load();
  }

  // ---------------- tasks list ----------------
  function initTasks() {
    const tbody = document.querySelector("#tasks-table tbody");
    async function load() {
      const r = await api("/api/tasks");
      if (!r.ok) return;
      const rows = (r.data && r.data.tasks) || [];
      tbody.innerHTML = rows.map(function (t) {
        const last = t.last_attempt ? (fmtTime(t.last_attempt.attempted_at) + " · " + esc(t.last_attempt.result)) : "-";
        return "<tr><td>" + t.id + "</td><td>" + esc(t.display_name) + "</td><td>" + t.profile_id +
          "</td><td><b>" + esc(t.state) + "</b></td><td>" + fmtTime(t.created_at) +
          "</td><td>" + last + "</td><td>" + esc(t.last_error || "-") +
          '</td><td><a href="/tasks/' + t.id + '">详情</a></td></tr>';
      }).join("") || '<tr><td colspan="8" class="muted">暂无任务</td></tr>';
    }
    load();
    setInterval(load, 10000);
  }

  // ---------------- task detail ----------------
  function initTaskDetail() {
    const taskId = window.location.pathname.split("/").pop();
    const attemptBody = document.querySelector("#attempts-table tbody");
    const hintEl = document.getElementById("volume-hint");
    const msgEl = document.getElementById("detail-msg");

    async function load() {
      const r = await api("/api/tasks/" + taskId);
      if (!r.ok || !r.data || !r.data.task) return;
      const t = r.data.task;
      document.getElementById("t-state").textContent = t.state;
      document.getElementById("t-name").textContent = t.display_name;
      document.getElementById("t-ocid").textContent = t.instance_ocid || "-";
      document.getElementById("t-profile").textContent = t.profile_id;
      document.getElementById("t-ad").textContent = t.availability_domain;
      document.getElementById("t-image").textContent = t.image_id;
      document.getElementById("t-boot").textContent = t.boot_volume_gb + " GB";
      document.getElementById("t-error").textContent = t.last_error || "-";
      if (t.volume_hint) { hintEl.textContent = t.volume_hint; hintEl.classList.remove("hidden"); }
      else { hintEl.classList.add("hidden"); }
      const attempts = t.attempts || [];
      attemptBody.innerHTML = attempts.map(function (a) {
        return "<tr><td>" + fmtTime(a.attempted_at) + "</td><td>" + esc(a.result) +
          "</td><td>" + esc(a.oci_code || "-") + "</td><td>" + esc(a.message || "-") + "</td></tr>";
      }).join("") || '<tr><td colspan="4" class="muted">暂无尝试记录</td></tr>';
    }

    async function action(name) {
      const r = await api("/api/tasks/" + taskId + "/" + name, { method: "POST", body: "{}" });
      if (r.ok) { setMsg(msgEl, "操作成功", true); load(); }
      else { setMsg(msgEl, (r.data && r.data.message) || "操作失败", false); }
    }
    document.getElementById("btn-pause").addEventListener("click", function () { action("pause"); });
    document.getElementById("btn-resume").addEventListener("click", function () { action("resume"); });
    document.getElementById("btn-cancel").addEventListener("click", function () { action("cancel"); });
    load();
    setInterval(load, 5000);
  }

  // ---------------- wizard ----------------
  function initWizard() {
    const SHAPE_AMD = "VM.Standard.E2.1.Micro";
    const SHAPE_ARM = "VM.Standard.A1.Flex";
    const state = {
      profiles: [], selectedProfile: null, ads: [], images: [], image: null,
      storage: null, boot: null, instanceType: "amd", armOcpus: 1, armMem: 6, vpus: 10,
    };

    function shapeForType(t) { return t === "arm" ? SHAPE_ARM : SHAPE_AMD; }

    function goto(step) {
      document.querySelectorAll(".step-panel").forEach(function (p) {
        p.classList.toggle("hidden", p.getAttribute("data-panel") !== String(step));
      });
      document.querySelectorAll(".wizard-steps .step").forEach(function (s) {
        s.classList.toggle("active", s.getAttribute("data-step") === String(step));
      });
    }

    const profileSel = document.getElementById("w-profile");
    const adSel = document.getElementById("w-ad");
    const noProfile = document.getElementById("no-profile");
    const typeSel = document.getElementById("w-instance-type");
    const armTip = document.getElementById("w-arm-tip");
    const armConfig = document.getElementById("w-arm-config");
    const ocpusInput = document.getElementById("w-ocpus");
    const memInput = document.getElementById("w-mem");
    const armQuotaEl = document.getElementById("w-arm-quota");
    const vpusSel = document.getElementById("w-vpus");
    const vpusCustom = document.getElementById("w-vpus-custom");
    const vpusHint = document.getElementById("w-vpus-hint");

    function vpusLabel(value) {
      return value === 10 ? "Balanced" : (value === 20 ? "Higher Performance" : "Ultra High");
    }

    function chosenVpus() {
      if (vpusCustom && String(vpusCustom.value).trim() !== "") {
        const custom = Number(vpusCustom.value);
        if (Number.isInteger(custom) && custom >= 30 && custom <= 120) return custom;
      }
      return parseInt(vpusSel && vpusSel.value, 10) || 10;
    }

    function syncVpus() {
      state.vpus = chosenVpus();
      if (vpusHint) {
        vpusHint.textContent = state.vpus === 10
          ? "保持默认 10 即可，通常为免费基线。"
          : "当前选择 " + state.vpus + " VPUs/GB（" + vpusLabel(state.vpus) + "，更高性能档可能计费，请设消费预警）。";
      }
    }

    function validVpus() {
      if (vpusCustom && String(vpusCustom.value).trim() !== "") {
        const custom = Number(vpusCustom.value);
        if (!Number.isInteger(custom) || custom < 30 || custom > 120) {
          return "自定义 VPU 必须为 30–120 的整数（或留空使用下拉档位）";
        }
      }
      const v = chosenVpus();
      if (!(v === 10 || v === 20 || (v >= 30 && v <= 120))) {
        return "VPU 性能档非法：仅支持 10、20 或 30–120";
      }
      return null;
    }

    if (vpusSel) vpusSel.addEventListener("change", syncVpus);
    if (vpusCustom) vpusCustom.addEventListener("input", syncVpus);

    function updateArmQuota(data) {
      if (!armQuotaEl) return;
      if (state.instanceType !== "arm") { armQuotaEl.textContent = ""; return; }
      if (!data) { armQuotaEl.textContent = "进入下一步后将展示 ARM 免费额度使用情况。"; return; }
      armQuotaEl.textContent = "ARM 免费额度：已用 OCPU " + data.arm_ocpus_used + " / " + data.arm_ocpu_limit +
        "，已用内存 " + data.arm_mem_used + " / " + data.arm_mem_limit + " GB；本次申请 " +
        state.armOcpus + " OCPU / " + state.armMem + " GB。";
    }

    function syncType() {
      state.instanceType = typeSel && typeSel.value === "arm" ? "arm" : "amd";
      state.armOcpus = parseInt(ocpusInput && ocpusInput.value, 10) || 1;
      state.armMem = parseInt(memInput && memInput.value, 10) || 6;
      const arm = state.instanceType === "arm";
      if (armTip) armTip.classList.toggle("hidden", !arm);
      if (armConfig) armConfig.classList.toggle("hidden", !arm);
      updateArmQuota(state.storage);
    }

    if (typeSel) {
      typeSel.addEventListener("change", function () {
        syncType();
        const p2 = document.querySelector('.step-panel[data-panel="2"]');
        if (p2 && !p2.classList.contains("hidden")) { loadImages(); }
      });
    }
    if (ocpusInput) ocpusInput.addEventListener("input", syncType);
    if (memInput) memInput.addEventListener("input", syncType);

    function validArmSpecs() {
      if (state.instanceType !== "arm") return null;
      const oc = Number(state.armOcpus);
      const mem = Number(state.armMem);
      if (!Number.isInteger(oc) || oc < 1 || oc > 4) return "ARM OCPU 必须为 1–4 的整数";
      if (!Number.isInteger(mem) || mem < 1 || mem > 24) return "ARM 内存必须为 1–24 的整数";
      return null;
    }

    async function loadProfiles() {
      const r = await api("/api/profiles");
      if (!r.ok) return;
      state.profiles = ((r.data && r.data.profiles) || []).filter(function (p) {
        return p.validation_status === "validated";
      });
      if (!state.profiles.length) {
        profileSel.innerHTML = "";
        noProfile.classList.remove("hidden");
        document.getElementById("w-next-1").disabled = true;
        return;
      }
      noProfile.classList.add("hidden");
      profileSel.innerHTML = '<option value="">请选择 Profile</option>' + state.profiles.map(function (p) {
        return '<option value="' + p.id + '">' + esc(p.name) + " (" + esc(p.region) + ")</option>";
      }).join("");
    }

    profileSel.addEventListener("change", async function () {
      const id = profileSel.value;
      state.selectedProfile = id ? Number(id) : null;
      adSel.innerHTML = "";
      if (!id) return;
      const r = await api("/api/profiles/" + id + "/availability-domains");
      if (!r.ok) { setMsg(document.getElementById("w-msg-1"), (r.data && r.data.message) || "加载可用域失败", false); return; }
      state.ads = (r.data && r.data.availability_domains) || [];
      adSel.innerHTML = state.ads.map(function (a) { return '<option value="' + esc(a.name) + '">' + esc(a.name) + "</option>"; }).join("");
      const prof = state.profiles.find(function (p) { return p.id === Number(id); });
      const sshEl = document.getElementById("w-ssh-pub");
      if (sshEl && prof && prof.ssh_public_key) { sshEl.value = prof.ssh_public_key; }
    });

    document.getElementById("w-next-1").addEventListener("click", async function () {
      const m = document.getElementById("w-msg-1");
      if (!state.selectedProfile) { setMsg(m, "请选择 Profile", false); return; }
      if (!adSel.value) { setMsg(m, "请选择可用域", false); return; }
      syncType();
      const armErr = validArmSpecs();
      if (armErr) { setMsg(m, armErr, false); return; }
      setMsg(m, "");
      goto(2);
      await loadImages();
    });

    async function loadImages() {
      const box = document.getElementById("w-images");
      box.innerHTML = "加载中…";
      state.image = null;
      const shape = shapeForType(state.instanceType);
      const r = await api("/api/profiles/" + state.selectedProfile + "/images?shape=" + encodeURIComponent(shape));
      if (!r.ok) { box.innerHTML = ""; setMsg(document.getElementById("w-msg-2"), (r.data && r.data.message) || "加载镜像失败", false); return; }
      const images = (r.data && r.data.images) || [];
      state.images = images;
      if (!images.length) { box.innerHTML = '<p class="muted">没有可用的免费合格镜像</p>'; return; }
      document.getElementById("image-filter-note").textContent =
        "共 " + images.length + " 个符合免费条件的镜像（已按架构适配）";
      box.innerHTML = images.map(function (im, idx) {
        return '<div class="image-item" data-idx="' + idx + '"><b>' + esc(im.display_name) + "</b><br>" +
          '<span class="muted">' + esc(im.operating_system) + " " + esc(im.operating_system_version) +
          " · 默认 " + im.default_boot_gb + " GB</span></div>";
      }).join("");
      box.querySelectorAll(".image-item").forEach(function (el) {
        el.addEventListener("click", function () {
          box.querySelectorAll(".image-item").forEach(function (x) { x.classList.remove("selected"); });
          el.classList.add("selected");
          state.image = state.images[Number(el.getAttribute("data-idx"))];
        });
      });
    }

    document.getElementById("w-prev-2").addEventListener("click", function () { goto(1); });
    document.getElementById("w-next-2").addEventListener("click", async function () {
      const m = document.getElementById("w-msg-2");
      if (!state.image) { setMsg(m, "请选择镜像", false); return; }
      setMsg(m, "");
      goto(3);
      syncVpus();
      await loadStorage(false);
    });

    function renderStorage(data) {
      state.storage = data;
      const box = document.getElementById("w-storage");
      const usedText = data.used_gb == null ? "未知" : data.used_gb + " GB";
      const remainText = data.remaining_gb == null ? "未知" : data.remaining_gb + " GB";
      box.innerHTML =
        "<div><span>已用存储</span><b>" + usedText + "</b></div>" +
        "<div><span>剩余免费存储</span><b>" + remainText + "</b></div>" +
        "<div><span>统计范围</span><b>" + esc(data.scope) + "</b></div>" +
        "<div><span>AMD 实例</span><b>" + data.amd_count + " / " + data.amd_limit + "</b></div>" +
        "<div><span>ARM 已用</span><b>OCPU " + (data.arm_ocpus_used != null ? data.arm_ocpus_used : 0) +
          " / " + (data.arm_ocpu_limit != null ? data.arm_ocpu_limit : 4) +
          "，内存 " + (data.arm_mem_used != null ? data.arm_mem_used : 0) +
          " / " + (data.arm_mem_limit != null ? data.arm_mem_limit : 24) + " GB</b></div>" +
        (data.cached ? '<div><span>数据来源</span><b>缓存（' + fmtTime(data.cached_at) + "）</b></div>" : "");
      updateArmQuota(data);
      const warn = document.getElementById("w-tighten");
      if (data.scope === "single_compartment") {
        warn.textContent = (data.scope_warning || "") + " 统计范围不完整，已收紧可分配额度至 50 GB；如需更大启动卷，请在控制台确认总占用后手动调整。";
        warn.classList.remove("hidden");
      } else if (data.scope === "unknown" || data.remaining_gb == null) {
        warn.textContent = "无法自动获取存储配额（" + (data.scope_warning || "未知原因") +
          "），请到 OCI 控制台确认总占用后手动设置启动卷大小。";
        warn.classList.remove("hidden");
      } else { warn.classList.add("hidden"); }
      const boot = document.getElementById("w-boot");
      const maxGb = data.max_boot_gb != null ? data.max_boot_gb
        : (data.remaining_gb != null ? data.remaining_gb : 50);
      boot.min = state.image ? state.image.default_boot_gb : 1;
      boot.max = Math.max(boot.min, maxGb);
      if (!boot.value) boot.value = boot.min;
    }

    async function loadStorage(refresh) {
      const m = document.getElementById("w-msg-3");
      setMsg(m, "");
      const url = "/api/profiles/" + state.selectedProfile + "/free-storage" + (refresh ? "?refresh=1" : "");
      const r = await api(url);
      if (r.status === 429) { setMsg(m, "操作过于频繁，请稍后再试（Retry-After " + (r.data ? "" : "") + "）", false); return; }
      if (!r.ok) {
        setMsg(m, (r.data && (r.data.message || r.data.detail || r.data.error)) || "加载剩余额度失败", false);
        return;
      }
      renderStorage(r.data);
    }

    document.getElementById("w-refresh").addEventListener("click", function () { loadStorage(true); });
    document.getElementById("w-prev-3").addEventListener("click", function () { goto(2); });
    document.getElementById("w-next-3").addEventListener("click", function () {
      const m = document.getElementById("w-msg-3");
      const boot = document.getElementById("w-boot");
      const val = Number(boot.value);
      const min = Number(boot.min);
      const max = Number(boot.max);
      if (!val || val < min) { setMsg(m, "启动卷不得低于镜像默认值 " + min + " GB", false); return; }
      if (val > max) { setMsg(m, "启动卷不得超过允许上限 " + max + " GB", false); return; }
      syncType();
      const armErr = validArmSpecs();
      if (armErr) { setMsg(m, armErr, false); return; }
      const vpusErr = validVpus();
      if (vpusErr) { setMsg(m, vpusErr, false); return; }
      state.vpus = chosenVpus();
      state.boot = val;
      setMsg(m, "");
      const typeLabel = state.instanceType === "arm"
        ? "ARM · VM.Standard.A1.Flex" : "AMD · VM.Standard.E2.1.Micro";
      document.getElementById("w-summary").innerHTML =
        "<div><span>实例类型</span><b>" + esc(typeLabel) + "</b></div>" +
        (state.instanceType === "arm"
          ? "<div><span>ARM 规格</span><b>" + state.armOcpus + " OCPU / " + state.armMem + " GB</b></div>" : "") +
        "<div><span>Profile</span><b>" + esc(profileSel.options[profileSel.selectedIndex].text) + "</b></div>" +
        "<div><span>可用域</span><b>" + esc(adSel.value) + "</b></div>" +
        "<div><span>镜像</span><b>" + esc(state.image.display_name) + "</b></div>" +
        "<div><span>启动卷</span><b>" + val + " GB</b></div>" +
        "<div><span>启动卷 VPU</span><b>" + state.vpus + "（" + vpusLabel(state.vpus) + "）</b></div>";
      goto(4);
    });

    document.getElementById("w-prev-4").addEventListener("click", function () { goto(3); });
    document.getElementById("w-ssh-keygen").addEventListener("click", async function () {
      const msg = document.getElementById("w-ssh-msg");
      setMsg(msg, "正在生成 ed25519 密钥对…", null);
      const r = await api("/api/profiles/ssh-keygen", { method: "POST", body: "{}" });
      if (!r.ok || !r.data) {
        setMsg(msg, (r.data && r.data.message) || "生成密钥对失败", false);
        return;
      }
      document.getElementById("w-ssh-pub").value = r.data.public_key;
      try {
        const blob = new Blob([r.data.private_key], { type: "application/x-pem-file" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = "id_ed25519";
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
      } catch (e) { /* 下载失败不影响公钥已填入 */ }
      setMsg(msg, "已生成并填入公钥；私钥只下载一次，请妥善保存，丢失无法找回。", true);
    });

    document.getElementById("w-submit").addEventListener("click", async function () {
      const m = document.getElementById("w-msg-4");
      syncType();
      syncVpus();
      if (state.instanceType === "amd" && state.storage &&
          state.storage.amd_count >= state.storage.amd_limit) {
        setMsg(m, "AMD 免费实例配额已满（" + state.storage.amd_limit + "/" + state.storage.amd_limit + "）", false); return;
      }
      if (state.instanceType === "arm" && state.storage) {
        const usedO = Number(state.storage.arm_ocpus_used || 0);
        const usedM = Number(state.storage.arm_mem_used || 0);
        if (usedO + state.armOcpus > (state.storage.arm_ocpu_limit || 4) ||
            usedM + state.armMem > (state.storage.arm_mem_limit || 24)) {
          setMsg(m, "ARM 免费额度不足：已用 OCPU " + usedO + "/" + (state.storage.arm_ocpu_limit || 4) +
            "、内存 " + usedM + "/" + (state.storage.arm_mem_limit || 24) + " GB", false); return;
        }
      }
      const sshPub = (document.getElementById("w-ssh-pub").value || "").trim();
      if (!sshPub) { setMsg(m, "请填写或生成 SSH 公钥", false); return; }
      const payload = {
        profile_id: state.selectedProfile,
        display_name: document.getElementById("w-name").value || "free-instance-1",
        availability_domain: adSel.value,
        image_id: state.image.id,
        boot_volume_gb: state.boot,
        vpus_per_gb: state.vpus,
        subnet_id: document.getElementById("w-subnet").value,
        retry_interval_secs: Number(document.getElementById("w-retry").value || 60),
        notify_on_success: document.getElementById("w-notify").checked,
        assign_public_ip: document.getElementById("w-publicip").checked,
        assign_ipv6: document.getElementById("w-ipv6").checked,
        instance_type: state.instanceType,
        ssh_public_key: sshPub,
      };
      if (state.instanceType === "arm") {
        payload.ocpus = state.armOcpus;
        payload.memory_gb = state.armMem;
      }
      if (!payload.subnet_id) { setMsg(m, "请填写 Subnet OCID", false); return; }
      const r = await api("/api/tasks", { method: "POST", body: JSON.stringify(payload) });
      if (r.ok && r.data && r.data.task) {
        const task = r.data.task;
        const osName = ((state.image && state.image.operating_system) || "").toLowerCase();
        const loginUser = osName.indexOf("ubuntu") >= 0 ? "ubuntu" : "opc";
        const connect = task.public_ip
          ? ("ssh -i <你的私钥路径> " + loginUser + "@" + task.public_ip)
          : ("任务已创建（#" + task.id + "），公网 IP 将在实例创建完成后可用；请到 OCI 控制台或任务详情查看，然后执行 ssh -i <你的私钥路径> " + loginUser + "@<公网IP>");
        m.innerHTML = "<div class='ok'>任务已创建（#" + task.id + "）。</div>" +
          "<div>连接方式：<code>" + esc(connect) + "</code></div>" +
          "<div><a href='/tasks/" + task.id + "'>查看任务详情</a></div>";
      } else {
        setMsg(m, (r.data && r.data.message) || "提交失败", false);
      }
    });

    syncType();
    syncVpus();
    loadProfiles();
  }

  // ---------------- notifications ----------------
  function initNotifications() {
    const form = document.getElementById("smtp-form");
    const msgEl = document.getElementById("smtp-msg");
    const tbody = document.querySelector("#logs-table tbody");
    const authSel = document.getElementById("smtp-auth-method");
    const basicBox = document.getElementById("smtp-basic");
    const oauthBox = document.getElementById("smtp-oauth");
    const deliverySel = document.getElementById("smtp-delivery-method");
    const smtpFields = document.getElementById("smtp-smtp-fields");
    const graphNote = document.getElementById("smtp-graph-note");
    const tokenUrlInput = form.querySelector('input[name="oauth_token_url"]');
    const currentEl = document.getElementById("smtp-current");
    const saveBtn = document.getElementById("smtp-save");
    const errForm = document.getElementById("err-form");
    const errEnabled = document.getElementById("err-enabled");
    const errMin = document.getElementById("err-min");
    const errInterval = document.getElementById("err-interval");
    const errMsg = document.getElementById("err-msg");

    function setField(name, value) {
      const el = form.querySelector('[name="' + name + '"]');
      if (!el) return;
      if (el.type === "checkbox") { el.checked = !!value; }
      else if (value !== undefined && value !== null) { el.value = value; }
    }

    async function loadConfig() {
      const r = await api("/api/notifications/smtp");
      if (!r.ok) return;
      const cfg = (r.data && r.data.configs && r.data.configs[0]) || null;
      if (!cfg) {
        if (currentEl) currentEl.textContent = "尚未配置";
        if (saveBtn) saveBtn.textContent = "新建配置";
        return;
      }
      setField("name", cfg.name);
      setField("delivery_method", cfg.delivery_method || "smtp");
      setField("host", cfg.host);
      setField("port", cfg.port);
      setField("encryption", cfg.encryption);
      setField("username", cfg.username);
      setField("auth_method", cfg.auth_method || "password");
      setField("oauth_client_id", cfg.oauth_client_id);
      setField("oauth_token_url", cfg.oauth_token_url);
      setField("from_addr", cfg.from_addr);
      setField("to_addrs", cfg.to_addrs);
      setField("enabled", cfg.enabled);
      // 密码 / Client Secret / Refresh Token 一律留空（占位“留空表示不修改”），不回显
      syncDelivery();
      if (saveBtn) saveBtn.textContent = "保存修改";
      if (currentEl) {
        const dm = cfg.delivery_method === "graph" ? "Microsoft Graph" : "SMTP";
        const hostText = cfg.delivery_method === "graph" ? "Graph (graph.microsoft.com)" : (cfg.host || "-");
        currentEl.innerHTML = "当前配置：" + esc(cfg.name) + " ｜ 发送方式 " + esc(dm) +
          " ｜ " + esc(hostText) + " ｜ 发件人 " + esc(cfg.from_addr || "-") +
          " ｜ 收件人 " + esc(cfg.to_addrs || "-") + " ｜ " + (cfg.enabled ? "已启用" : "未启用") +
          " ｜ 上次结果 " + esc(cfg.last_result || "-") +
          (cfg.updated_at ? (" @ " + esc(cfg.updated_at)) : "");
      }
    }

    async function loadErrSettings() {
      const r = await api("/api/notifications/settings");
      if (!r.ok) return;
      const d = r.data || {};
      if (errEnabled) errEnabled.checked = !!d.enabled;
      if (errMin) errMin.value = d.min_errors || 3;
      if (errInterval) errInterval.value = d.interval || 30;
    }

    if (errForm) {
      errForm.addEventListener("submit", async function (e) {
        e.preventDefault();
        const payload = {
          error_notify_enabled: !!errEnabled.checked,
          error_notify_min_errors: Number(errMin.value),
          error_notify_interval_minutes: Number(errInterval.value),
        };
        const r = await api("/api/notifications/settings", {
          method: "POST", body: JSON.stringify(payload),
        });
        if (r.ok) { setMsg(errMsg, "错误通知设置已保存", true); loadErrSettings(); }
        else { setMsg(errMsg, (r.data && r.data.message) || "保存失败", false); }
      });
    }

    function syncAuth() {
      const graph = deliverySel && deliverySel.value === "graph";
      const oauth = graph || (authSel && authSel.value === "oauth2");
      if (basicBox) basicBox.classList.toggle("hidden", oauth);
      if (oauthBox) oauthBox.classList.toggle("hidden", !oauth);
    }

    function syncDelivery() {
      const graph = deliverySel && deliverySel.value === "graph";
      if (smtpFields) smtpFields.classList.toggle("hidden", graph);
      if (graphNote) graphNote.classList.toggle("hidden", !graph);
      if (graph && tokenUrlInput && !tokenUrlInput.value) {
        tokenUrlInput.value = "https://login.microsoftonline.com/common/oauth2/v2.0/token";
      }
      syncAuth();
    }
    if (authSel) authSel.addEventListener("change", syncAuth);
    if (deliverySel) deliverySel.addEventListener("change", syncDelivery);
    syncDelivery();

    function payloadFromForm() {
      const data = new FormData(form);
      return {
        name: data.get("name") || "default",
        delivery_method: data.get("delivery_method") || "smtp",
        host: data.get("host"),
        port: Number(data.get("port") || 587),
        encryption: data.get("encryption"),
        username: data.get("username"),
        password: data.get("password"),
        auth_method: data.get("auth_method") || "password",
        oauth_client_id: data.get("oauth_client_id"),
        oauth_client_secret: data.get("oauth_client_secret"),
        oauth_refresh_token: data.get("oauth_refresh_token"),
        oauth_token_url: data.get("oauth_token_url"),
        from_addr: data.get("from_addr"),
        to_addrs: data.get("to_addrs"),
        enabled: data.get("enabled") === "on",
      };
    }

    form.addEventListener("submit", async function (e) {
      e.preventDefault();
      const r = await api("/api/notifications/smtp", { method: "POST", body: JSON.stringify(payloadFromForm()) });
      if (r.ok) { setMsg(msgEl, "配置已保存/已更新", true); loadConfig(); loadLogs(); }
      else { setMsg(msgEl, (r.data && r.data.message) || "保存失败", false); }
    });

    document.getElementById("smtp-test").addEventListener("click", async function () {
      setMsg(msgEl, "正在发送测试邮件…", null);
      const r = await api("/api/notifications/smtp/test", { method: "POST", body: JSON.stringify(payloadFromForm()) });
      if (r.ok && r.data && r.data.ok) { setMsg(msgEl, "发送成功", true); }
      else {
        const d = (r.data || {});
        setMsg(msgEl, "失败阶段 [" + (d.stage || "send") + "]：" + (d.message || "未知错误"), false);
      }
    });

    async function loadLogs() {
      const r = await api("/api/notifications/logs");
      if (!r.ok) return;
      const logs = (r.data && r.data.logs) || [];
      tbody.innerHTML = logs.map(function (l) {
        return "<tr><td>" + fmtTime(l.created_at) + "</td><td>" + (l.task_id == null ? "-" : l.task_id) +
          "</td><td>" + esc(l.event_type) + "</td><td>" + esc(l.status) + "</td><td>" + l.retry_count +
          "</td><td>" + esc(l.last_error || "-") + "</td></tr>";
      }).join("") || '<tr><td colspan="6" class="muted">暂无记录</td></tr>';
    }
    loadErrSettings();
    loadConfig();
    loadLogs();
  }

  // ---------------- OAuth2 授权助手 ----------------
  function initOAuthHelper() {
    const form = document.getElementById("oauth-form");
    const msgEl = document.getElementById("oauth-msg");
    const providerSel = document.getElementById("oauth-provider");
    const redirectInput = document.getElementById("oauth-redirect-uri");
    const scopeInput = document.getElementById("oauth-scope");
    const authUrlInput = document.getElementById("oauth-authorize-url");
    const tokenUrlInput = document.getElementById("oauth-token-url");

    const presets = {
      outlook: {
        authorize_url: "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        token_url: "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        scope: "https://outlook.office.com/SMTP.Send offline_access",
      },
      graph: {
        authorize_url: "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        token_url: "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        scope: "https://graph.microsoft.com/Mail.Send offline_access",
      },
      gmail: {
        authorize_url: "https://accounts.google.com/o/oauth2/v2/auth",
        token_url: "https://oauth2.googleapis.com/token",
        scope: "https://mail.google.com/",
      },
      custom: {},
    };

    if (redirectInput && !redirectInput.value) {
      redirectInput.value = window.location.origin + "/notifications/oauth/callback";
    }

    function applyPreset() {
      const preset = presets[providerSel && providerSel.value] || {};
      if (scopeInput && preset.scope !== undefined) scopeInput.value = preset.scope;
      if (authUrlInput && preset.authorize_url !== undefined) authUrlInput.value = preset.authorize_url;
      if (tokenUrlInput && preset.token_url !== undefined) tokenUrlInput.value = preset.token_url;
    }
    if (providerSel) providerSel.addEventListener("change", applyPreset);
    applyPreset();

    form.addEventListener("submit", async function (e) {
      e.preventDefault();
      const data = new FormData(form);
      const payload = {
        provider: data.get("provider") || "custom",
        client_id: data.get("client_id"),
        client_secret: data.get("client_secret"),
        redirect_uri: data.get("redirect_uri"),
        scope: data.get("scope"),
        authorize_url: data.get("authorize_url"),
        token_url: data.get("token_url"),
      };
      if (!payload.client_id || !payload.client_secret || !payload.redirect_uri) {
        setMsg(msgEl, "请填写 Client ID、Client Secret 与 redirect_uri", false);
        return;
      }
      setMsg(msgEl, "正在生成授权链接…", null);
      const r = await api("/api/notifications/oauth/authorize-url", {
        method: "POST", body: JSON.stringify(payload),
      });
      if (r.ok && r.data && r.data.authorize_url) {
        window.location.href = r.data.authorize_url;
      } else {
        setMsg(msgEl, (r.data && r.data.message) || "生成授权链接失败", false);
      }
    });
  }

  function initOAuthResult() {
    const msgEl = document.getElementById("oauth-result-msg");
    document.querySelectorAll(".copy-btn").forEach(function (btn) {
      btn.addEventListener("click", async function () {
        const target = document.getElementById(btn.getAttribute("data-target"));
        if (!target) return;
        try {
          await navigator.clipboard.writeText(target.textContent || "");
          setMsg(msgEl, "已复制到剪贴板", true);
        } catch (e) {
          setMsg(msgEl, "复制失败，请手动选择并复制", false);
        }
      });
    });
    const saveBtn = document.getElementById("save-refresh-btn");
    if (saveBtn) {
      saveBtn.addEventListener("click", async function () {
        setMsg(msgEl, "正在保存 refresh_token…", null);
        const provider = saveBtn.getAttribute("data-provider") || "";
        const payload = {
          refresh_token: saveBtn.getAttribute("data-refresh-token"),
          provider: provider,
          oauth_client_id: saveBtn.getAttribute("data-client-id"),
          oauth_token_url: saveBtn.getAttribute("data-token-url"),
          delivery_method: provider === "graph" ? "graph" : undefined,
        };
        const r = await api("/api/notifications/oauth/save-refresh-token", {
          method: "POST", body: JSON.stringify(payload),
        });
        if (r.ok) { setMsg(msgEl, "已保存到当前 SMTP 配置（OAuth2）。", true); }
        else { setMsg(msgEl, (r.data && r.data.message) || "保存失败", false); }
      });
    }
  }

  const inits = {
    setup: initSetup,
    login: initLogin,
    profiles: initProfiles,
    tasks: initTasks,
    task_detail: initTaskDetail,
    wizard: initWizard,
    notifications: initNotifications,
    oauth_helper: initOAuthHelper,
    oauth_result: initOAuthResult,
  };

  document.addEventListener("DOMContentLoaded", function () {
    const page = document.body.getAttribute("data-page");
    if (inits[page]) {
      try { inits[page](); } catch (e) { console.error(e); }
    }
  });
})();
