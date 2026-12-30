document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll("[data-provider-select]").forEach((select) => {
    select.addEventListener("change", () => {
      const option = select.selectedOptions[0];
      const form = select.closest("form");
      if (form.elements.base_url) form.elements.base_url.value = option.dataset.base || "";
      if (form.elements.model) form.elements.model.value = option.dataset.model || "";
    });
  });

  const predicate = document.querySelector("#add-fact [name=predicate]");
  if (predicate) {
    const describe = () => {
      const hint = {"规格":"主体与对象须相同，参数需填写 field、value","兼容设备":"参数需填写验证依据 level","参与方":"参数需填写角色 role","发布版本":"主体为软件，目标为已发布版本","关联版本":"参数 role 填写版本用途，例如最低版本、开发分支或测试版本"};
      document.querySelector("#add-fact [data-required]").textContent = hint[predicate.value] || "请填写关系双方、片段编号、引文和核对说明";
    };
    predicate.addEventListener("change",describe);
    describe();
  }
  const owners = document.querySelector("[data-owner-query]");
  if (owners) {
    owners.oninput = () => document.querySelectorAll("[data-owner]").forEach(row=>{
      row.hidden = !row.textContent.toLowerCase().includes(owners.value.trim().toLowerCase());
    });
    for (const button of document.querySelectorAll("[data-choose]")) button.onclick = () => {
      document.querySelectorAll("input[list=entity-targets]").forEach(input=>{ input.value=button.dataset.choose; });
      button.textContent="已选择 #"+button.dataset.choose;
    };
  }
  const cliRoot = document.querySelector("[data-cli-workbench]");
  const cliDataTag = document.getElementById("cli-workbench-data");
  if (cliRoot && cliDataTag) {
    const state = JSON.parse(cliDataTag.textContent);
    const searchInput = cliRoot.querySelector("[data-cli-search]");
    const refreshBtn = cliRoot.querySelector("[data-cli-refresh]");
    const scanStatus = cliRoot.querySelector("[data-cli-status]");
    const rail = cliRoot.querySelector("[data-cli-rail]");
    const modelsBox = cliRoot.querySelector("[data-cli-models]");
    const effortsBox = cliRoot.querySelector("[data-cli-efforts]");
    const summaryBox = cliRoot.querySelector("[data-cli-summary]");
    const verifyBox = cliRoot.querySelector("[data-cli-verifications]");
    const inputId = cliRoot.querySelector("[data-cli-input-id]");
    const inputProvider = cliRoot.querySelector("[data-cli-input-provider]");
    const inputModel = cliRoot.querySelector("[data-cli-input-model]");
    const inputEffort = cliRoot.querySelector("[data-cli-input-effort]");
    const inputPath = cliRoot.querySelector("[data-cli-input-path]");
    const submitBtn = cliRoot.querySelector("[data-cli-submit]");
    const testPids = [...cliRoot.querySelectorAll("[data-cli-test-pid]")];
    const testBtns = [...cliRoot.querySelectorAll("[data-cli-test-btn]")];

    let selectedProvider = state.active_cli_provider || Object.keys(state.catalogs)[0] || "cli_codex";
    let selectedModel = "";
    let selectedEffort = "default";

    const findMatchingModel = (catalog, rawModel, rawEffort) => {
      const models = (catalog && catalog.models) || [];
      if (!rawModel) return {modelId: "", effort: rawEffort || "default"};
      const needle = rawModel.toLowerCase();
      for (const m of models) {
        if (m.id && (m.id.toLowerCase() === needle || (m.label && m.label.toLowerCase() === needle))) {
          return {modelId: m.id, effort: rawEffort || "default"};
        }
        const variants = m.variants || {};
        for (const [eff, varId] of Object.entries(variants)) {
          if (varId.toLowerCase() === needle) {
            return {modelId: m.id, effort: eff};
          }
        }
      }
      return {modelId: rawModel, effort: rawEffort || "default"};
    };

    const loadSavedSelection = (provider) => {
      const saved = (state.profiles || {})[provider];
      const catalog = state.catalogs[provider];
      if (saved) {
        const matched = findMatchingModel(catalog, saved.model || "", saved.reasoning_effort || "default");
        selectedModel = matched.modelId;
        selectedEffort = matched.effort;
        inputPath.value = saved.cli_path || "";
      } else {
        selectedModel = "";
        selectedEffort = "default";
        inputPath.value = "";
      }
      inputPath.placeholder = (catalog && catalog.path) ? `自动探测：${catalog.path}` : "留空自动探测本机路径";
    };

    const currentModelEntry = (catalog) => {
      const models = (catalog && catalog.models) || [];
      return models.find((m) => m.id === selectedModel) ||
        {id: selectedModel, label: selectedModel ? "已保存的模型" : "CLI 默认模型", efforts: [selectedEffort]};
    };

    const renderRail = () => {
      rail.querySelectorAll("[data-cli-tab]").forEach((btn) => {
        const key = btn.dataset.cliTab;
        const cat = state.catalogs[key] || {};
        btn.classList.toggle("is-selected", key === selectedProvider);
        btn.setAttribute("aria-selected", String(key === selectedProvider));
        const dot = btn.querySelector(".cli-rail-dot");
        if (dot) dot.classList.toggle("is-online", Boolean(cat.available));
        const small = btn.querySelector("small");
        if (small) small.textContent = cat.pending ? "待检测" : cat.version || (cat.available ? cat.command : "未检测到");
      });
    };

    const renderEfforts = (catalog) => {
      const modelEntry = currentModelEntry(catalog);
      const efforts = (modelEntry.efforts && modelEntry.efforts.length) ? modelEntry.efforts : ["default"];
      if (!efforts.includes(selectedEffort)) {
        selectedEffort = efforts[0];
      }
      effortsBox.textContent = "";
      for (const eff of efforts) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "cli-option" + (eff === selectedEffort ? " is-selected" : "");
        btn.setAttribute("role", "option");
        btn.setAttribute("aria-selected", String(eff === selectedEffort));
        const labelSpan = document.createElement("span");
        labelSpan.className = "cli-option-label";
        labelSpan.textContent = (state.effort_labels && state.effort_labels[eff]) || eff;
        btn.append(labelSpan);
        if (eff === selectedEffort) {
          const check = document.createElement("span");
          check.className = "cli-option-check";
          check.textContent = "✓";
          btn.append(check);
        }
        btn.addEventListener("click", () => {
          selectedEffort = eff;
          render();
        });
        effortsBox.append(btn);
      }
    };

    const renderModels = () => {
      const term = (searchInput.value || "").trim().toLowerCase();
      modelsBox.textContent = "";
      let items = [];
      if (term) {
        for (const [provKey, cat] of Object.entries(state.catalogs)) {
          for (const m of (cat.models || [])) {
            const hay = `${cat.name} ${m.label} ${m.id} ${m.subtitle || ""}`.toLowerCase();
            if (hay.includes(term)) {
              items.push({provider: provKey, catalog: cat, model: m});
            }
          }
        }
      } else {
        const cat = state.catalogs[selectedProvider] || {};
        items = (cat.models || []).map((m) => ({provider: selectedProvider, catalog: cat, model: m}));
      }

      if (!items.length) {
        const empty = document.createElement("div");
        empty.className = "cli-empty";
        empty.textContent = state.catalogs[selectedProvider].pending ? "等待本机模型目录" :
          term ? "未找到匹配的 CLI 模型" : "未读取到可选模型，请确认本机已安装并登录该 CLI";
        modelsBox.append(empty);
        return;
      }

      for (const entry of items) {
        const isSelected = entry.provider === selectedProvider && entry.model.id === selectedModel;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "cli-option" + (isSelected ? " is-selected" : "");
        btn.setAttribute("role", "option");
        btn.setAttribute("aria-selected", String(isSelected));
        const main = document.createElement("span");
        main.className = "cli-option-main";
        const label = document.createElement("span");
        label.className = "cli-option-label";
        label.textContent = entry.model.label;
        main.append(label);
        const subText = term
          ? `${entry.catalog.name}${entry.model.id ? " · " + entry.model.id : ""}`
          : (entry.model.subtitle && entry.model.subtitle !== entry.model.label ? entry.model.subtitle : "");
        if (subText) {
          const sub = document.createElement("span");
          sub.className = "cli-option-sub";
          sub.textContent = subText;
          main.append(sub);
        }
        btn.append(main);
        if (isSelected) {
          const check = document.createElement("span");
          check.className = "cli-option-check";
          check.textContent = "✓";
          btn.append(check);
        }
        btn.addEventListener("click", () => {
          if (entry.provider !== selectedProvider) {
            selectedProvider = entry.provider;
            const saved = (state.profiles || {})[selectedProvider];
            inputPath.value = saved ? (saved.cli_path || "") : "";
          }
          selectedModel = entry.model.id;
          render();
        });
        modelsBox.append(btn);
      }
    };

    const renderFooter = (catalog) => {
      const saved = (state.profiles || {})[selectedProvider];
      const modelEntry = currentModelEntry(catalog);
      const effortText = (state.effort_labels && state.effort_labels[selectedEffort]) || selectedEffort;
      summaryBox.textContent = "";
      const titleStrong = document.createElement("strong");
      titleStrong.textContent = (catalog && catalog.name) || selectedProvider;
      const sep1 = document.createTextNode(" · ");
      const modelSpan = document.createElement("span");
      modelSpan.className = "mono";
      modelSpan.textContent = modelEntry.id ? `${modelEntry.label} (${modelEntry.id})` : modelEntry.label;
      const sep2 = document.createTextNode(" · 推理强度 ");
      const effortBadge = document.createElement("span");
      effortBadge.className = "badge";
      effortBadge.textContent = effortText;
      summaryBox.append(titleStrong, sep1, modelSpan, sep2, effortBadge);

      verifyBox.textContent = "";
      if (saved) {
        const flags = [
          ["连接", saved.chat_verified],
          ["联网", saved.search_verified],
          ["工具调用", saved.tools_verified],
        ];
        for (const [name, verified] of flags) {
          const pill = document.createElement("span");
          pill.className = `verification tone-${verified ? "success" : "neutral"}`;
          pill.textContent = verified ? `${name}已验证` : `${name}待验证`;
          verifyBox.append(pill);
        }
      } else {
        const hint = document.createElement("span");
        hint.className = "muted";
        hint.textContent = catalog.pending ? "尚未检测" :
          catalog.available ? "尚未保存，点击下方按钮即可保存并启用" : "未检测到该 CLI 可执行文件";
        verifyBox.append(hint);
      }

      inputId.value = saved ? saved.id : "";
      inputProvider.value = selectedProvider;
      inputModel.value = selectedModel;
      inputEffort.value = selectedEffort;
      const isCurrentActive = Boolean(saved && saved.id === state.active_profile_id);
      const savedMatch = saved ? findMatchingModel(catalog, saved.model || "", saved.reasoning_effort || "default") : null;
      const dirty = !saved || savedMatch.modelId !== selectedModel || savedMatch.effort !== selectedEffort || (saved.cli_path || "") !== (inputPath.value || "").trim();
      submitBtn.textContent = isCurrentActive && !dirty ? "已启用当前配置（重新保存）" : "保存并启用该 CLI（全部模型步骤）";
      submitBtn.disabled = Boolean(catalog.pending);

      if (testPids.length) {
        for (const hidden of testPids) hidden.value = saved ? saved.id : "";
        for (const btn of testBtns) {
          btn.disabled = !saved || dirty;
          btn.title = !saved ? "请先保存该 CLI 配置" : dirty ? "配置已修改，请先点击保存后再测试" : "";
        }
      }
    };

    const render = () => {
      const catalog = state.catalogs[selectedProvider] || {};
      renderRail();
      renderModels();
      renderEfforts(catalog);
      renderFooter(catalog);
    };

    rail.querySelectorAll("[data-cli-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        selectedProvider = btn.dataset.cliTab;
        loadSavedSelection(selectedProvider);
        render();
      });
    });
    searchInput.addEventListener("input", renderModels);
    inputPath.addEventListener("input", () => renderFooter(state.catalogs[selectedProvider] || {}));

    const refreshCatalogs = async (force) => {
      if (refreshBtn.disabled) return;
      refreshBtn.disabled = true;
      refreshBtn.classList.add("is-loading");
      scanStatus.hidden = false;
      scanStatus.textContent = "正在检测本机 CLI 和可用模型，其他设置可继续使用。";
      try {
        const resp = await fetch(force ? "/api/cli/catalog?refresh=1" : "/api/cli/catalog");
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        const payload = await resp.json();
        state.catalogs = payload.catalogs;
        state.effort_labels = payload.effort_labels;
        const catalog = state.catalogs[selectedProvider];
        const match = findMatchingModel(catalog, selectedModel, selectedEffort);
        selectedModel = match.modelId;
        selectedEffort = match.effort;
        inputPath.placeholder = catalog.path ? "自动探测路径 " + catalog.path : "留空自动探测本机路径";
        render();
        scanStatus.hidden = true;
      } catch (error) {
        scanStatus.textContent = "无法读取模型目录，请点击刷新重试（" + error.message + "）。";
      } finally {
        refreshBtn.disabled = false;
        refreshBtn.classList.remove("is-loading");
      }
    };

    refreshBtn.addEventListener("click", () => refreshCatalogs(true));
    loadSavedSelection(selectedProvider);
    render();
    refreshCatalogs(false);
  }
  document.querySelectorAll("form[method='post']:not([data-download])").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (form.dataset.submitting) {
        event.preventDefault();
        return;
      }
      form.dataset.submitting = "true";
      form.addEventListener("formdata", () => {
        form.querySelectorAll("button[type='submit']").forEach((button) => {
          button.disabled = true;
          button.setAttribute("aria-busy", "true");
        });
      }, {once: true});
    });
  });
  // 浏览器后退恢复缓存页面时，提交中的按钮需要重新可用
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    document.querySelectorAll("form[data-submitting]").forEach((form) => delete form.dataset.submitting);
    document.querySelectorAll("button[aria-busy='true']").forEach((button) => {
      button.disabled = false;
      button.removeAttribute("aria-busy");
    });
  });
  const panel = document.querySelector("[data-task-events]");
  if (panel) {
    const events = new EventSource(panel.dataset.taskEvents);
    let completed = false;
    events.addEventListener("task", (event) => {
      const task = JSON.parse(event.data);
      document.getElementById("task-progress").textContent = task.progress;
      if (!["queued", "running"].includes(task.status) && !completed) {
        completed = true;
        events.close();
        window.location.reload();
      }
    });
    window.addEventListener("pagehide", () => events.close());
  }

  const root = document.documentElement;
  document.querySelectorAll("[data-sidebar-toggle]").forEach((button) => {
    const sync = () => {
      const collapsed = root.classList.contains("sidebar-collapsed");
      const label = collapsed ? "展开侧边栏" : "收起侧边栏";
      button.setAttribute("aria-label", label);
      button.setAttribute("aria-expanded", String(!collapsed));
      button.title = label;
    };
    sync();
    button.addEventListener("click", () => {
      const collapsed = root.classList.toggle("sidebar-collapsed");
      localStorage.setItem("researcher.sidebar", collapsed ? "collapsed" : "expanded");
      sync();
    });
  });

  const palette = document.getElementById("command-palette");
  if (palette) {
    const input = palette.querySelector("[data-command-input]");
    const pages = [...palette.querySelectorAll("[data-command-item]")];
    const scopes = [...palette.querySelectorAll("[data-command-search]")];
    const pageSection = palette.querySelector("[data-command-section='pages']");
    const scopeSection = palette.querySelector("[data-command-section='scopes']");
    const emptyMessage = palette.querySelector("[data-command-empty]");
    let active = null;
    const visibleItems = () => [...palette.querySelectorAll(".command-item:not([hidden])")];
    const setActive = (item, reveal) => {
      active?.classList.remove("is-active");
      active = item || null;
      if (!active) return;
      active.classList.add("is-active");
      if (reveal) active.scrollIntoView({block: "nearest"});
    };
    const update = () => {
      const term = input.value.trim();
      const needle = term.toLowerCase();
      let matches = 0;
      for (const item of pages) {
        const show = !needle || item.dataset.keywords.toLowerCase().includes(needle);
        item.hidden = !show;
        if (show) matches += 1;
      }
      pageSection.hidden = matches === 0;
      for (const item of scopes) {
        item.hidden = !term;
        item.href = `${item.dataset.commandSearch}?q=${encodeURIComponent(term)}`;
        item.querySelector("[data-command-term]").textContent = term;
      }
      scopeSection.hidden = !term;
      const items = visibleItems();
      emptyMessage.hidden = items.length > 0;
      setActive(items[0], true);
    };
    const open = () => {
      if (palette.open) return;
      input.value = "";
      update();
      palette.showModal();
      input.focus();
    };
    document.querySelectorAll("[data-command-open]").forEach((button) => button.addEventListener("click", open));
    document.addEventListener("keydown", (event) => {
      if (event.isComposing) return;
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        if (palette.open) palette.close();
        else open();
        return;
      }
      const target = event.target;
      const typing = target instanceof Element && target.closest("input, textarea, select, [contenteditable='true']");
      if (event.key === "/" && !palette.open && !typing && !event.ctrlKey && !event.metaKey && !event.altKey) {
        event.preventDefault();
        open();
      }
    });
    input.addEventListener("input", update);
    input.addEventListener("keydown", (event) => {
      if (event.isComposing) return;
      const items = visibleItems();
      if ((event.key === "ArrowDown" || event.key === "ArrowUp") && items.length) {
        event.preventDefault();
        const step = event.key === "ArrowDown" ? 1 : -1;
        setActive(items[(items.indexOf(active) + step + items.length) % items.length], true);
      } else if (event.key === "Enter" && active) {
        event.preventDefault();
        active.click();
      }
    });
    palette.addEventListener("pointermove", (event) => {
      const item = event.target.closest(".command-item");
      if (item && item !== active) setActive(item, false);
    });
    palette.addEventListener("click", (event) => {
      if (event.target === palette) palette.close();
    });
  }

  document.querySelectorAll("table[data-sortable]").forEach((table) => {
    const body = table.tBodies[0];
    table.querySelectorAll("th[data-sort]").forEach((header) => {
      const index = header.cellIndex;
      const numeric = header.dataset.sort === "number";
      const button = document.createElement("button");
      button.type = "button";
      button.className = "th-sort";
      button.append(...header.childNodes);
      header.append(button);
      const value = (row) => {
        const cell = row.cells[index];
        return cell.dataset.value ?? cell.textContent.trim();
      };
      button.addEventListener("click", () => {
        const direction = header.getAttribute("aria-sort") === "ascending" ? "descending" : "ascending";
        table.querySelectorAll("th[aria-sort]").forEach((other) => other.removeAttribute("aria-sort"));
        header.setAttribute("aria-sort", direction);
        const factor = direction === "ascending" ? 1 : -1;
        const rows = [...body.rows].filter((row) => row.cells.length > index);
        rows.sort((a, b) => factor * (numeric ? Number(value(a)) - Number(value(b)) : value(a).localeCompare(value(b), "zh-CN")));
        body.append(...rows);
      });
    });
  });

  function revealTarget() {
    const target = document.getElementById(location.hash.slice(1));
    const details = target?.closest("details");
    if (details && !details.open) {
      details.open = true;
      target.scrollIntoView({ block: "center" });
    }
  }
  revealTarget();
  window.addEventListener("hashchange", revealTarget);

  document.querySelectorAll("[data-compare-picker]").forEach((form) => {
    const boxes = [...form.querySelectorAll("input[name='id']")];
    const counter = form.querySelector("[data-compare-count]");
    const sync = () => {
      const count = boxes.filter((box) => box.checked).length;
      counter.textContent = `已选择 ${count} / 3`;
      for (const box of boxes) box.disabled = !box.checked && count >= 3;
    };
    boxes.forEach((box) => box.addEventListener("change", sync));
    sync();
  });
});
