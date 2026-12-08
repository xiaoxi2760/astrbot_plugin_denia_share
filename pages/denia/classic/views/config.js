/* 配置页：把 CONFIG_META 描述的全部配置项按「大类 → 分组 → 子组」三级渲染成表单。
 *
 * 原生插件配置面板展示部分常用项；这里仍完整覆盖所有配置，
 * 并提供前端校验、凭据管理和脏值跟踪。
 *
 * 三级数据都来自 GET config：
 * - sections（大类）：顶部导航条，选中后只显示该大类下的分组；搜索时跨全部大类
 * - groups（分组）：可折叠卡片，卡头显示组内未保存数
 * - subgroup（子组）：组内第三级小标题（可选字段，没有就整组平铺）
 */

import {
  h,
  clear,
  card,
  toast,
  confirmDialog,
  withBusy,
  switchControl,
  secretInput,
} from "../ui.js";

import { createCredentialsPanel } from "../credentials.js";
import { createCookieCloudPanel } from "../cookiecloud.js";
import { createGroupConfigPanel } from "../group-config.js";
import { createWebUIThemesPanel } from "../webui-themes.js";
import { STYLE_KEY, planStyleSwitch, applyStyleSwitch } from "../style-switch.js";

/* 名单兼容逗号分隔字符串，禁用平台同时支持原生面板保存的数组。
   拆分规则与后端 core/permissions.py 的 _ID_SPLIT_RE 对齐：
   逗号 / 中文逗号 / 顿号 / 任意空白都当分隔符。 */
const LIST_SPLIT_RE = /[,，、\s]+/;
const OUTPUT_KEYS = new Set(["OUTPUT_TEXT_ENABLED", "OUTPUT_CARD_ENABLED", "OUTPUT_MEDIA_ENABLED"]);

/** 把逗号 / 空白分隔的串解析成去重后的条目数组（保序）。 */
function parseListValue(raw) {
  const seen = new Set();
  for (const part of (Array.isArray(raw) ? raw : String(raw ?? "").split(LIST_SPLIT_RE))) {
    const text = part.trim();
    if (text) seen.add(text);
  }
  return [...seen];
}

const CONFIG_LANGUAGE_KEY = "denia-share.config-language";

function initialConfigLanguage(ctx) {
  const requested = new URLSearchParams(globalThis.location?.search || "").get("lang");
  if (requested) return requested;
  try {
    const saved = globalThis.window?.localStorage?.getItem(CONFIG_LANGUAGE_KEY);
    if (saved) return saved;
  } catch {
    // A sandboxed iframe may not have access to localStorage.
  }
  if (ctx.locale) return ctx.locale;
  if (globalThis.window) {
    try {
      const hostLanguage = window.parent !== window && window.parent.document.documentElement.lang;
      if (hostLanguage) return hostLanguage;
    } catch {
      // The host document may be on a different origin.
    }
    return globalThis.navigator?.language || "";
  }
  return "";
}

export function createConfigView(ctx, { showAccountPanels = true, collapsedByDefault = false } = {}) {
  let english = /^en(?:-|$)/i.test(initialConfigLanguage(ctx));
  const tr = (chinese, translation) => english ? translation : chinese;
  let container = null;
  let meta = { sections: [], groups: [], items: [], platforms: [], problems: [] };
  let values = {};
  let draft = {};
  /** GET config 的 secret_status：{KEY: {configured}}。旧后端没有这个字段，
   *  缺了就按「状态未知」处理，不能因此崩，也不能当成「未配置」。 */
  let secretStatus = {};
  const pendingSecretClears = new Set();
  /** 统一凭据卡片。后端未实现时 supported=false，整块不渲染，
   *  页面继续用下面各配置项自己的 secret 输入框。 */
  const credentials = createCredentialsPanel(ctx, {
    onChange: () => {
      // 凭据状态就地更新即可：这里**不**触发整页 render —— 用户很可能正填着别的
      // 配置项的草稿，重绘会把输入焦点和未保存改动一起冲掉。
      if (container) syncSecretHints();
    },
  });
  let filter = "";
  const cookiecloud = createCookieCloudPanel(ctx, async () => {
    await credentials.load();
    syncSecretHints();
  });
  const groupConfig = createGroupConfigPanel(ctx, {
    getLanguage: () => (english ? "en" : ""),
  });
  let activeSection = null;
  let collapsed = new Set();
  let initializedGroups = false;
  /** 底部保存栏里几个需要跟着改动数走的节点，见 syncSaveBar。 */
  let saveBar = null;
  const webuiThemes = createWebUIThemesPanel(ctx, { onInstalled: render });

  function applyConfigMeta(payload) {
    meta = {
      sections: Array.isArray(payload.sections) ? payload.sections : [],
      groups: payload.groups || [],
      items: payload.items || [],
      platforms: payload.platforms || [],
      problems: payload.problems || [],
    };
  }

  async function switchLanguage(button) {
    const next = !english;
    button.disabled = true;
    try {
      const payload = await ctx.api.get("config", next ? { lang: "en" } : undefined);
      applyConfigMeta(payload);
      english = next;
      try {
        globalThis.window?.localStorage?.setItem(CONFIG_LANGUAGE_KEY, english ? "en" : "zh-CN");
      } catch {
        // Keep the in-memory selection if local storage is unavailable.
      }
      render();
    } catch (error) {
      toast(tr("无法切换语言", "Unable to change language") + " · " + error.message, "err");
    } finally {
      button.disabled = false;
    }
  }

  async function load() {
    ctx.setHead(tr("加载中…", "Loading…"));
    const payload = await ctx.api.get("config", english ? { lang: "en" } : undefined);
    applyConfigMeta(payload);
    values = payload.values || {};
    secretStatus = payload.secret_status || {};
    draft = {};
    pendingSecretClears.clear();
    if (collapsedByDefault && !initializedGroups) {
      collapsed = new Set(meta.groups.map((group) => group.name));
      initializedGroups = true;
    }
    if (activeSection === null) activeSection = meta.sections[0]?.key || "all";
    // 凭据状态拿不到就走回退路径，绝不让配置页整体加载失败
    await credentials.load().catch(() => false);
    if (showAccountPanels) await cookiecloud.load();
    await groupConfig.load().catch(() => false);
    await webuiThemes.load();
    const overview = await ctx.api.get("overview").catch(() => null);
    if (overview && overview.version) ctx.setVersion(`v${overview.version}`);
    ctx.setHead("");
  }

  function itemOf(key) {
    return meta.items.find((item) => item.key === key);
  }

  function groupOf(name) {
    return meta.groups.find((group) => group.name === name);
  }

  function hasDraft(key) {
    return Object.prototype.hasOwnProperty.call(draft, key);
  }

  function currentValue(key) {
    return hasDraft(key) ? draft[key] : values[key];
  }

  function setDraft(key, value) {
    if (value === values[key] && !pendingSecretClears.has(key)) {
      delete draft[key];
    } else {
      draft[key] = value;
    }
  }

  function dirtyKeys() {
    return Object.keys(draft);
  }

  /* ---------------- 值变化：改 draft 后**只同步界面**，不重建 DOM ----------------

     所有控件的值变化都必须走这里，别各写各的。两件事各自都很容易写错：

     1. 值变了却不刷新界面 —— 底部保存按钮的禁用状态是渲染时算好的，改动后
        不同步，它就停在「上一次渲染时没有改动」的禁用态：用户填完 Token 点保存
        毫无反应，只有去拨一下某个开关（那条路径顺带触发了整页 render）才生效。
        徽标、字段旁的「已改」同理，不刷就等于在骗人。
     2. 顺手调 render() 整页重建 —— container 被 clear 后重建整棵子树，正在输入的
        <input> 每按一个键就被换成新节点，焦点与光标全丢，根本没法连续输入。

     所以同步只做「改文本 / 改 hidden / 改 disabled」，一个节点都不重建。 */
  function onValueChanged(key, value) {
    if (value) pendingSecretClears.delete(key);
    setDraft(key, value);
    syncDirtyUI();
  }

  /** 某个脏计数范围当前的数值。scope 形如 all / section:xxx / group:yyy。 */
  function dirtyCountFor(scope) {
    const keys = dirtyKeys();
    if (scope === "all") return keys.length;
    const [kind, name] = scope.split(":", 2);
    if (kind === "section") {
      const section = meta.sections.find((s) => s.key === name);
      return section ? sectionDirtyCount(section) : 0;
    }
    if (kind === "group") {
      return keys.filter((key) => {
        const item = itemOf(key);
        return item && item.group === name;
      }).length;
    }
    return 0;
  }

  /* 同步所有随脏状态变化的节点。渲染时给它们打了标记：
     - data-dirty-scope：大类标签 / 组头的「N 项未保存」徽标（附 data-dirty-suffix 后缀）
     - data-dirty-mark：字段旁的「已改」标记（值是配置键）
     用 hidden 属性控制显隐 —— style.css 里有 [hidden]{display:none!important} 兜底，
     不会被 .seg-badge / .cfg-dirty 自己的 display 盖掉。 */
  function syncDirtyUI() {
    if (!container) return;
    for (const node of container.querySelectorAll("[data-dirty-scope]")) {
      const count = dirtyCountFor(node.dataset.dirtyScope);
      node.textContent = String(count) + (node.dataset.dirtySuffix || "");
      node.hidden = count === 0;
    }
    for (const node of container.querySelectorAll("[data-dirty-mark]")) {
      node.hidden = !hasDraft(node.dataset.dirtyMark);
    }
    for (const button of container.querySelectorAll("[data-secret-clear]")) {
      const pending = pendingSecretClears.has(button.dataset.secretClear);
      button.textContent = pending ? tr("取消清除", "Cancel clearing") : tr("清除已保存值", "Clear saved value");
      button.disabled = !pending && secretConfigured(button.dataset.secretClear) !== true;
    }
    syncSaveBar();
  }

  /** 某个 secret 配置键是否已配置。
   *
   * GET config 现在把 secret 字段的值一律返回空串（明文不再下发），改由
   * secret_status 告知「配没配」。没有这个字段的旧后端只能拿 values 里的空串
   * 推断 —— 宁可显示「状态未知」也不要谎报「未配置」。 */
  function secretConfigured(key) {
    const entry = secretStatus[key];
    if (entry && typeof entry.configured === "boolean") return entry.configured;
    const raw = values[key];
    return typeof raw === "string" && raw.length > 0 ? true : null;
  }

  /** 就地刷新各 secret 字段旁的「已配置 / 留空保持」提示，不重建任何输入框。 */
  function syncSecretHints() {
    if (!container) return;
    for (const node of container.querySelectorAll("[data-secret-hint]")) {
      const key = node.dataset.secretHint;
      const platform = credentials.platformOfKey(key);
      if (credentials.supported && platform) {
        const state = credentials.platforms().find((item) => item.id === platform);
        const label = state
          ? state.configured
            ? tr("已由凭据管理配置", "Configured in account credentials")
            : tr("尚未配置", "Not configured")
          : tr("尚未配置", "Not configured");
        node.textContent = label;
        node.hidden = false;
        continue;
      }
      const configured = secretConfigured(key);
      node.textContent = configured === true ? tr("已配置，留空则保持不变", "Configured. Leave blank to keep the saved value.") : "";
      node.hidden = configured !== true;
    }
  }

  function matchesFilter(item) {
    if (!filter) return true;
    const haystack = [item.key, item.label, item.hint, item.group, groupOf(item.group)?.label]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return haystack.includes(filter.toLowerCase());
  }

  /** 当前应该展示的分组：选中某个大类时收窄到它；搜索时始终跨全部大类。 */
  function visibleGroups() {
    if (!meta.sections.length || filter || activeSection === "all") {
      return meta.groups;
    }
    const section = meta.sections.find((s) => s.key === activeSection);
    if (!section) return meta.groups;
    const allowed = new Set(section.groups);
    return meta.groups.filter((group) => allowed.has(group.name));
  }

  function sectionDirtyCount(section) {
    const groups = new Set(section.groups);
    return dirtyKeys().filter((key) => {
      const item = itemOf(key);
      return item && groups.has(item.group);
    }).length;
  }

  function render() {
    if (!container) return;
    clear(container);

    if (meta.problems && meta.problems.length) {
      container.appendChild(
        card(tr("配置契约有问题", "Configuration schema mismatch"), tr("请先把下面这些改好，否则保存的值可能被丢弃", "Resolve these issues so saved values can be retained."), [
          ...meta.problems.map((text) =>
            h("p", { class: "card-note", style: { color: "var(--err)" }, text }),
          ),
        ]),
      );
    }

    if (showAccountPanels && credentials.supported) {
      // 凭据卡片节点是常驻的：整页重绘时重新挂同一个节点，内部状态不丢
      container.appendChild(credentials.node);
    }
    if (showAccountPanels && cookiecloud.supported) container.appendChild(cookiecloud.node);
    if (showAccountPanels && groupConfig.supported && (activeSection === "basic" || activeSection === "all")) {
      container.appendChild(groupConfig.node);
    }

    container.appendChild(renderToolbar());
    if (webuiThemes.supported && visibleGroups().some((group) =>
      group.name === "界面设置" && group.keys.map(itemOf).some((item) => item && matchesFilter(item)))) {
      container.appendChild(webuiThemes.node);
    }

    let rendered = 0;
    for (const group of visibleGroups()) {
      const items = group.keys.map(itemOf).filter((item) => item && matchesFilter(item));
      if (!items.length) continue;
      rendered += items.length;
      container.appendChild(renderGroup(group, items));
    }

    if (rendered === 0) {
      container.appendChild(
        card(tr("没有匹配的配置项", "No matching settings"), null, [
          h("p", { class: "card-note", text: tr(`没有找到包含「${filter}」的配置项。`, `No settings match “${filter}”.`) }),
        ]),
      );
    }

    container.appendChild(renderSaveBar());
    syncSecretHints();
  }

  /* ---------------- 工具条（搜索 + 折叠 + 大类导航） ---------------- */

  function collapseAllState() {
    const names = visibleGroups().map((group) => group.name);
    return names.length > 0 && names.every((name) => collapsed.has(name));
  }

  function renderToolbar() {
    const search = h("input", {
      class: "input",
      type: "search",
      value: filter,
      "aria-label": tr("搜索配置项", "Search settings"),
      dataset: { configSearch: "1" },
      placeholder: tr("搜索配置项（名称 / 键 / 说明），跨全部大类", "Search all sections by name, key, or description"),
      onInput: (event) => {
        // 保留用户输入的大小写，匹配时再统一转小写；避免每次输入后搜索框文字跳变。
        filter = event.target.value.trim();
        // render() 会重建工具条；把焦点和光标还给新搜索框，避免每输入一个字就失焦。
        const start = event.target.selectionStart;
        const end = event.target.selectionEnd;
        render();
        const nextSearch = container.querySelector("[data-config-search]");
        if (nextSearch) {
          nextSearch.focus();
          if (typeof nextSearch.setSelectionRange === "function" && start !== null && end !== null) {
            nextSearch.setSelectionRange(start, end);
          }
        }
      },
    });

    const section = meta.sections.find((s) => s.key === activeSection);
    const matchCount = filter
      ? meta.items.filter(matchesFilter).length
      : meta.items.length;
    const subtitle = filter
      ? tr(`跨全部大类 · ${matchCount} 项匹配`, `${matchCount} matches across all sections`)
      : section
        ? `${section.label} · ${section.description}`
        : tr(`${meta.items.length} 项，保存后立即生效`, `${meta.items.length} settings. Saved changes apply immediately.`);

    const toolbar = card(tr("配置项", "Settings"), subtitle, [
      h("div", { class: "toolbar" }, [
        h("div", { class: "grow" }, [search]),
        h("button", {
          class: "btn",
          type: "button",
          dataset: { configLanguage: "1" },
          onClick: (event) => switchLanguage(event.currentTarget),
        }, english ? "中文" : "English"),
        h(
          "button",
          {
            class: "btn",
            type: "button",
            onClick: () => {
              const names = visibleGroups().map((group) => group.name);
              if (collapseAllState()) {
                names.forEach((name) => collapsed.delete(name));
              } else {
                names.forEach((name) => collapsed.add(name));
              }
              render();
            },
          },
          collapseAllState() ? tr("展开全部", "Expand all") : tr("收起全部", "Collapse all"),
        ),
      ]),
      renderSectionTabs(),
    ]);
    // 吸顶：翻长列表时搜索与大类导航始终在手边（stage-body 是滚动容器）
    toolbar.classList.add("cfg-toolbar");
    return toolbar;
  }

  function renderSectionTabs() {
    if (!meta.sections.length) return null;

    const tab = (key, label, count, dirty) =>
      h(
        "button",
        {
          type: "button",
          class: activeSection === key ? "is-active" : "",
          onClick: () => {
            if (activeSection === key) return;
            activeSection = key;
            render();
          },
        },
        [
          `${label} ${count}`,
          // 徽标节点始终建出来（靠 hidden 控制显隐），syncDirtyUI 才有节点可更新；
          // 条件渲染的话，首次渲染时没有改动 → 节点不存在 → 后面也没法让它出现。
          h("span", {
            class: "seg-badge",
            title: tr("未保存项数", "Unsaved changes"),
            text: String(dirty),
            hidden: dirty === 0 ? true : null,
            dataset: { dirtyScope: key === "all" ? "all" : `section:${key}` },
          }),
        ],
      );

    const tabs = [tab("all", tr("全部", "All"), meta.items.length, dirtyKeys().length)];
    for (const section of meta.sections) {
      const count = section.groups.reduce((sum, name) => {
        const group = groupOf(name);
        return sum + (group ? group.keys.length : 0);
      }, 0);
      tabs.push(tab(section.key, section.label, count, sectionDirtyCount(section)));
    }
    return h("div", { class: "cfg-tabs-row" }, [h("div", { class: "seg cfg-tabs" }, tabs)]);
  }

  /* ---------------- 分组卡片（第二级） ---------------- */

  function renderGroup(group, items) {
    const isCollapsed = collapsed.has(group.name) && !filter;
    const dirtyCount = group.keys.filter(hasDraft).length;
    const section = meta.sections.find((s) => s.groups.includes(group.name));

    const subParts = [tr(`${items.length} 项`, `${items.length} settings`)];
    // 搜索时跨大类展示，卡头标出归属大类，免得找完不知道改的是哪一类
    if (filter && section) subParts.push(section.label);
    if (group.description) subParts.push(group.description);

    const head = h(
      "button",
      {
        class: "card-head cfg-group-head",
        type: "button",
        onClick: () => {
          if (isCollapsed) collapsed.delete(group.name);
          else collapsed.add(group.name);
          render();
        },
      },
      [
        h("h2", {}, [
          h("span", { class: `chev${isCollapsed ? " closed" : ""}` }),
          group.label || group.name,
        ]),
        h("span", { class: "sub", text: subParts.join(" · ") }),
        h("span", {
          class: "cfg-dirty",
          text: tr(`${dirtyCount} 项未保存`, `${dirtyCount} unsaved`),
          hidden: dirtyCount === 0 ? true : null,
          dataset: { dirtyScope: `group:${group.name}`, dirtySuffix: tr(" 项未保存", " unsaved") },
        }),
      ],
    );

    const sectionNode = h("section", { class: "card" }, [head]);
    if (!isCollapsed) {
      sectionNode.appendChild(renderGroupBody(items));
    }
    return sectionNode;
  }

  /** 组内渲染：带 subgroup 的按子组（第三级）分段，没有子组的项排在最前。

  连续的 widget="switch-grid" 项（分解析器代理开关这类「一排小开关」）
  合并进一个网格渲染，不再一行一个大开关 —— 十来个 bool 逐行摆太占地。 */
  function renderGroupBody(items) {
    const body = h("div");
    if (!items.some((item) => item.subgroup)) {
      appendFieldSequence(body, items);
      return body;
    }
    const order = [];
    const buckets = new Map();
    for (const item of items) {
      const sub = item.subgroup || "";
      if (!buckets.has(sub)) {
        buckets.set(sub, []);
        order.push(sub);
      }
      buckets.get(sub).push(item);
    }
    for (const sub of order) {
      if (sub) body.appendChild(h("div", { class: "cfg-subhead", text: sub }));
      appendFieldSequence(body, buckets.get(sub));
    }
    return body;
  }

  /** 按顺序铺一组字段行，途中把连续的 switch-grid 项收拢成开关网格。 */
  function appendFieldSequence(host, items) {
    let index = 0;
    while (index < items.length) {
      if (OUTPUT_KEYS.has(items[index].key)) {
        let end = index;
        while (end < items.length && OUTPUT_KEYS.has(items[end].key)) end += 1;
        host.appendChild(renderOutputChoices(items.slice(index, end)));
        index = end;
        continue;
      }
      if (items[index].widget !== "switch-grid") {
        host.appendChild(renderField(items[index]));
        index += 1;
        continue;
      }
      let end = index;
      while (end < items.length && items[end].widget === "switch-grid") end += 1;
      host.appendChild(renderSwitchGrid(items.slice(index, end)));
      index = end;
    }
  }

  function renderOutputChoices(items) {
    return h("div", { class: "field" }, [
      h("div", { class: "cfg-output-choices", role: "group", "aria-label": tr("输出模式", "Output modes") }, items.map((item) => {
        const input = h("input", {
          type: "checkbox",
          dataset: { outputKey: item.key },
          onChange: (event) => onValueChanged(item.key, event.target.checked),
        });
        input.checked = Boolean(currentValue(item.key));
        return h("label", { class: "cfg-output-choice", title: item.hint || "" }, [
          input,
          h("span", { text: item.label }),
          h("span", {
            class: "cfg-dirty", text: tr("已改", "Edited"), hidden: hasDraft(item.key) ? null : true,
            dataset: { dirtyMark: item.key },
          }),
        ]);
      })),
      h("p", { class: "field-hint", text: tr("可任意组合，也可全部关闭。卡片还需开启「启用卡片渲染」；富媒体包含原图、视频、动图和音频。", "Choose any combination. Cards also require card rendering. Rich media includes images, video, animations, and audio.") }),
    ]);
  }

  /** 开关网格：一排紧凑 tile，宽度不够自动换行。

  每格是 平台名 + 小开关（自带直连/走代理文案）+ 已改标记，详细说明收进
  title 悬浮提示 —— 逐行展开时 12 段 hint 会把页面撑到看不见底。 */
  function renderSwitchGrid(items) {
    const tiles = items.map((item) => {
      const control = switchControl(
        Boolean(currentValue(item.key)),
        (next) => onValueChanged(item.key, next),
        tr("使用插件代理", "Use plugin proxy"),
        tr("不走插件代理", "Skip plugin proxy"),
      );
      // 外层**不能用 label**：switchControl 自己就是 label，嵌套后点一下
      // 会被两层 label 各转发一次、开关来回切两次等于没切。用 div + 点击转发：
      // 点到开关本体时交给它自己的 label，点到其余区域由这里替用户拨开关。
      const tile = h("div", { class: "cfg-switch-tile", title: item.hint || "" }, [
        h("span", { class: "cfg-switch-tile-name", text: item.label }),
        control,
        h("span", {
          class: "cfg-dirty",
          text: tr("已改", "Edited"),
          hidden: hasDraft(item.key) ? null : true,
          dataset: { dirtyMark: item.key },
        }),
      ]);
      tile.addEventListener("click", (event) => {
        if (control.contains(event.target)) return;
        const box = control.querySelector("input");
        if (!box) return;
        box.checked = !box.checked;
        box.dispatchEvent(new Event("change"));
      });
      return tile;
    });
    const hasScreenshot = items.some((item) => item.key === "PROXY_SCREENSHOT");
    return h("div", { class: "field" }, [
      h("div", { class: "cfg-switch-grid" }, tiles),
      h("div", {
        class: "field-hint",
        text: hasScreenshot
          ? tr("这些开关只控制本插件的请求是否使用上方代理地址；关闭时仍可能受运行环境代理设置影响。悬停查看各项说明", "These switches control the plugin proxy above. Environment proxies may still apply. Hover for details.")
          : tr("这些开关只控制本插件该平台的接口请求与媒体下载是否使用上方代理地址；关闭时仍可能受运行环境代理设置影响。悬停查看各项说明", "These switches control the plugin proxy for platform requests and downloads. Environment proxies may still apply. Hover for details."),
      }),
    ]);
  }

  /* ---------------- 配置项（字段行） ---------------- */

  function renderField(item) {
    const control = buildControl(item);
    const parts = [h("div", { class: "field-label" }, [
      item.label,
      h("code", { text: item.key }),
      h("span", {
        class: "cfg-dirty",
        text: tr("已改", "Edited"),
        hidden: hasDraft(item.key) ? null : true,
        dataset: { dirtyMark: item.key },
      }),
    ])];

    const body = h("div", { class: "field-body" }, [control]);
    if (item.secret && !credentials.managesKey(item.key)) {
      const configured = secretConfigured(item.key);
      body.prepend(
        h("span", {
          class: "cfg-dirty cred-secret-hint",
          dataset: { secretHint: item.key },
          hidden: configured ? true : null,
          text: tr("已配置，留空则保持不变", "Configured. Leave blank to keep the saved value."),
        }),
      );
    }
    if (item.hint) {
      const hint = item.key === "PROXY"
        ? item.hint.replace(
            "留空 = 全部直连。",
            "留空 = 本插件不使用此代理地址；运行环境的代理设置仍可能生效。",
          )
        : item.hint;
      body.appendChild(h("div", { class: "field-hint", text: hint }));
    }
    parts.push(body);

    return h("div", { class: "field" }, parts);
  }

  /* ---------------- 列表型控件（名单编辑器 / 平台勾选） ----------------

     回写时与已存值做**集合级**比较：语义没变就回传已存的原串。
     不这么做的话，"123, 456" 解析再拼回 "123,456" 这种纯格式差异
     也会被标成「已改」（setDraft 是精确字符串比较）。 */

  function emitListValue(key, entries) {
    const joined = entries.join(",");
    const saved = values[key];
    const nextSet = parseListValue(joined);
    const savedSet = parseListValue(saved);
    const same =
      nextSet.length === savedSet.length &&
      nextSet.every((entry) => savedSet.includes(entry));
    onValueChanged(key, same ? saved : joined);
  }

  /* 名单编辑器：默认紧凑单行 —— [输入框+添加] [自绘下拉面板]；
     条目超过 CHIPS_THRESHOLD 个时面板一行一条也扫不动了，自动展开成
     标签平铺（每个条目一个 chip，点 × 删单个）。两种形态共用同一份 entries。 */
  function listEditor(item) {
    let entries = parseListValue(currentValue(item.key));
    const CHIPS_THRESHOLD = 6;

    // input 节点全程不重建：它要保住焦点（与 onValueChanged 不整页
    // render 是同一个坑 —— 节点被移出 DOM 焦点就没了）
    const input = h("input", {
      class: "input",
      type: "text",
      placeholder: item.placeholder || tr("输入后回车添加", "Enter a value and press Enter"),
      spellcheck: "false",
    });
    const addButton = h(
      "button",
      {
        class: "btn",
        type: "button",
        onClick: () => {
          absorbInput();
          input.focus();
        },
      },
      tr("添加", "Add"),
    );
    // listHost 里不含 input，每次 commit 整体重建它是安全的
    const listHost = h("div", { class: "list-editor-host" });
    // 下拉面板的关闭函数：挂在 document 上的外部点击 / Esc 监听靠它摘掉。
    // syncList 重建 listHost 之前必须调一次，否则旧面板的监听会越攒越多。
    let dropClose = null;

    function countText() {
      return entries.length ? tr(`共 ${entries.length} 项`, `${entries.length} entries`) : tr("还没有条目", "No entries yet");
    }

    function removeEntry(entry) {
      entries = entries.filter((current) => current !== entry);
      commit();
      input.focus();
    }

    function chipNode(entry) {
      return h("span", { class: "tag-chip" }, [
        h("span", { text: entry }),
        h(
          "button",
          {
            class: "tag-x",
            type: "button",
            title: tr("移除", "Remove"),
            onClick: () => removeEntry(entry),
          },
          "×",
        ),
      ]);
    }

    /* 紧凑形态的自绘下拉：触发器显示条目预览与总数，面板里每条目一行、
       行尾 × 一键删除。原生 <select> 删一个条目要「展开 → 找到 → 点删除选中」
       三步，删完面板还收起、看不到剩了什么；这里删除是就地更新（只摘行、改计数），
       面板不收起，可以连续清理。Esc / 点面板外关闭。 */
    function listDropdown() {
      const triggerText = h("span", { class: "list-drop-text" });
      const rowsHost = h("div", { class: "list-drop-rows" });
      const countNode = h("span", { class: "tag-count" });
      const panel = h("div", { class: "list-drop-panel", hidden: true });
      const wrap = h("div", { class: "list-drop" });

      function setOpen(open) {
        panel.hidden = !open;
        wrap.classList.toggle("is-open", open);
        if (open) {
          document.addEventListener("pointerdown", onOutside, true);
          document.addEventListener("keydown", onKey, true);
        } else {
          document.removeEventListener("pointerdown", onOutside, true);
          document.removeEventListener("keydown", onKey, true);
        }
      }

      function onOutside(event) {
        // 整页 render 会把 wrap 移出 DOM，但 document 监听还在 ——
        // 靠 isConnected 发现并自清，不然每重建一次就漏一对监听
        if (!wrap.isConnected || !wrap.contains(event.target)) setOpen(false);
      }

      function onKey(event) {
        if (event.key === "Escape") {
          event.stopPropagation();
          setOpen(false);
          trigger.focus();
        }
      }

      function syncMeta() {
        const preview = entries.slice(0, 2).join("、");
        triggerText.textContent =
          entries.length > 2 ? tr(`${preview} 等 ${entries.length} 项`, `${preview} · ${entries.length} entries`) : preview;
        trigger.title = entries.join("、");
        countNode.textContent = countText();
      }

      function rowNode(entry) {
        const row = h("div", { class: "list-drop-row" }, [
          h("span", { class: "list-drop-entry", text: entry, title: entry }),
          h(
            "button",
            {
              class: "tag-x",
              type: "button",
              title: tr("移除该条目", "Remove entry"),
              onClick: () => {
                entries = entries.filter((current) => current !== entry);
                emitListValue(item.key, entries);
                if (!entries.length) {
                  // 删空了：回到「还没有条目」占位，面板一起收掉
                  setOpen(false);
                  syncList();
                  input.focus();
                  return;
                }
                row.remove();
                syncMeta();
              },
            },
            "×",
          ),
        ]);
        return row;
      }

      async function clearAll() {
        const ok = await confirmDialog({
          title: tr("清空名单", "Clear list"),
          body: tr(`将移除全部 ${entries.length} 个条目（保存后生效）。`, `Saving will remove all ${entries.length} entries.`),
          confirmText: tr("清空", "Clear"),
          danger: true,
        });
        if (!ok) return;
        entries = [];
        emitListValue(item.key, entries);
        setOpen(false);
        syncList();
        input.focus();
      }

      const trigger = h(
        "button",
        {
          class: "list-drop-trigger",
          type: "button",
          "aria-haspopup": "true",
          onClick: () => setOpen(panel.hidden),
        },
        [triggerText, h("span", { class: "chev" })],
      );
      panel.appendChild(rowsHost);
      panel.appendChild(
        h("div", { class: "list-drop-foot" }, [
          countNode,
          h(
            "button",
            { class: "btn tiny danger", type: "button", onClick: clearAll },
            tr("清空", "Clear"),
          ),
        ]),
      );
      wrap.appendChild(trigger);
      wrap.appendChild(panel);

      for (const entry of entries) rowsHost.appendChild(rowNode(entry));
      syncMeta();
      dropClose = () => setOpen(false);
      return wrap;
    }

    function syncList() {
      if (dropClose) {
        dropClose();
        dropClose = null;
      }
      clear(listHost);
      if (!entries.length) {
        listHost.appendChild(h("div", { class: "tag-count", text: countText() }));
        return;
      }
      if (entries.length <= CHIPS_THRESHOLD) {
        listHost.appendChild(listDropdown());
      } else {
        listHost.appendChild(
          h("div", { class: "tag-editor" }, [
            ...entries.map(chipNode),
            h("span", { class: "tag-count", text: countText() }),
          ]),
        );
      }
    }

    function commit() {
      emitListValue(item.key, entries);
      syncList();
    }

    /** 把输入框里的内容（可以是粘贴的一整串）拆分吸收成条目。 */
    function absorbInput() {
      const parts = parseListValue(input.value);
      input.value = "";
      if (!parts.length) return;
      const known = new Set(entries);
      let added = false;
      for (const part of parts) {
        if (!known.has(part)) {
          entries.push(part);
          known.add(part);
          added = true;
        }
      }
      if (added) commit();
    }

    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === ",") {
        event.preventDefault();
        absorbInput();
      } else if (event.key === "Backspace" && !input.value && entries.length) {
        entries.pop();
        commit();
      }
    });
    // 中文逗号 / 顿号在 keydown 里拦不稳（IME 场景 key 不可靠），
    // 看到分隔符出现在值里就当场吸收，顺手覆盖了整串粘贴的场景
    input.addEventListener("input", () => {
      if (/[,，、]/.test(input.value)) absorbInput();
    });
    input.addEventListener("blur", absorbInput);

    syncList();
    return h("div", { class: "list-editor" }, [
      h("div", { class: "list-editor-row" }, [input, addButton]),
      listHost,
    ]);
  }

  /** 平台勾选网格：勾选 = 禁用（DISABLED_PLATFORMS 专用，选项来自 meta.platforms）。 */
  function platformPicker(item) {
    const platforms = meta.platforms || [];
    const known = new Set(platforms.map((platform) => platform.name));
    const picked = new Set(
      parseListValue(currentValue(item.key)),
    );

    function emit() {
      // 输出顺序跟平台列表走，已存但不在列表里的旧值排在最后（不静默丢弃）
      const ordered = platforms
        .filter((platform) => picked.has(platform.name))
        .map((platform) => platform.name);
      emitListValue(
        item.key,
        ordered.concat([...picked].filter((name) => !known.has(name))),
      );
    }

    const grid = h(
      "div",
      { class: "pick-grid" },
      platforms.map((platform) => {
        const box = h("input", {
          type: "checkbox",
          checked: picked.has(platform.name) ? true : null,
        });
        const chip = h(
          "label",
          {
            class: `pick-chip${picked.has(platform.name) ? " is-picked" : ""}`,
            title: platform.name,
          },
          [box, h("span", { text: platform.label || platform.name })],
        );
        box.addEventListener("change", () => {
          if (box.checked) picked.add(platform.name);
          else picked.delete(platform.name);
          chip.classList.toggle("is-picked", box.checked);
          emit();
        });
        return chip;
      }),
    );

    const parts = [grid];
    const unknown = [...picked].filter((name) => !known.has(name));
    if (unknown.length) {
      // 旧配置里可能留着已下架 / 改名的平台：后端会忽略它们，
      // 但界面上要看得见、删得掉，不能悄悄丢
      parts.push(
        h("div", { class: "tag-editor", style: { marginTop: "8px" } }, [
          h("span", { class: "tag-count", text: tr("不在平台列表里的旧值：", "Previously saved entries outside the platform list:") }),
          ...unknown.map((name) => {
            const chip = h("span", { class: "tag-chip" }, [
              h("span", { text: name }),
              h(
                "button",
                {
                  class: "tag-x",
                  type: "button",
                  title: tr("移除", "Remove"),
                  onClick: () => {
                    picked.delete(name);
                    chip.remove();
                    emit();
                  },
                },
                "×",
              ),
            ]);
            return chip;
          }),
        ]),
      );
    }
    return h("div", {}, parts);
  }

  function buildControl(item) {
    if (item.key === "AGGREGATION_MODE") {
      const previousMode = currentValue(item.key);
      return switchControl(
        previousMode === "all" || previousMode === "conditional",
        (enabled) => onValueChanged(item.key, enabled ? (previousMode === "conditional" ? "conditional" : "all") : "none"),
        tr("已启用", "Enabled"),
        tr("已关闭", "Disabled"),
      );
    }
    if (item.key === "AGGREGATION_CONTENTS") {
      const picked = new Set(parseListValue(currentValue(item.key)));
      return h("div", { class: "cfg-output-choices", role: "group", "aria-label": item.label }, item.options.map((value, index) => {
        const input = h("input", { type: "checkbox" });
        input.checked = picked.has(value);
        input.addEventListener("change", () => {
          if (input.checked) picked.add(value);
          else picked.delete(value);
          emitListValue(item.key, item.options.filter((option) => picked.has(option)));
        });
        return h("label", { class: "cfg-output-choice" }, [
          input, h("span", { text: item.labels[index] }),
        ]);
      }));
    }

    const value = currentValue(item.key);

    if (item.type === "bool") {
      // 开关的开/关文案在 switchControl 内部自己维护，这里只同步脏状态。
      // 不再整页 render：重建 DOM 会打断别处正在进行的输入，而本页没有任何
      // 依赖布尔值的条件渲染，syncDirtyUI 的就地更新已经足够。
      return switchControl(Boolean(value), (next) =>
        onValueChanged(item.key, next),
      );
    }

    if (item.type === "int") {
      // 值缺失时**显示默认值**，不是空框。
      //
      // 之前这里是 `"" ? "" : String(value)`：一旦这个值拿不到（配置项是新增的、
      // 文件里还没有），输入框就是空的；而空的数字框在 `.field-body` 的 flex 里
      // 会被旁边那段长提示文字挤成**只剩微调箭头的小方块**，用户看到的就是
      // 「既没有默认值、也点不进去」。加上 placeholder + minWidth 双保险。
      const fallback = item.default !== undefined && item.default !== null
        ? item.default
        : value;
      const input = h("input", {
        class: "input",
        type: "number",
        value: value === null || value === undefined ? "" : String(value),
        placeholder: fallback === null || fallback === undefined
          ? ""
          : String(fallback),
        min: item.min !== undefined ? String(item.min) : null,
        max: item.max !== undefined ? String(item.max) : null,
        // 必须给下限：flex 里 <input> 的 min-content 宽度是 0，会被同排的长
        // 提示文字挤扁到只剩微调箭头（表现成「控件坏了」）。
        style: { maxWidth: "160px", minWidth: "130px" },
        onInput: (event) => {
          const raw = event.target.value;
          // 清空 / 只输入了负号：**不当成改动**，把框里的字恢复成当前值。
          //
          // 数字框被清空过一次就会永久停在「空 + 塌陷」状态，而「已改」还亮着 ——
          // 看着就像插件坏了，而且用户没法从界面自救（框太小，点不进去）。
          // 整数项本来也没有「空」这个合法状态（后端 coerce_value 会拒），所以
          // 这里回落是安全的。
          if (raw === "" || raw === "-") {
            const back = currentValue(item.key);
            event.target.value =
              back === null || back === undefined ? String(fallback ?? "") : String(back);
            return;
          }
          const n = Number(raw);
          if (Number.isNaN(n)) return;
          onValueChanged(item.key, n);
        },
      });
      return h("div", { class: "inline" }, [
        input,
        item.unit ? h("span", { class: "unit", text: item.unit }) : null,
      ]);
    }

    if (item.type === "select") {
      const options = item.options || [];
      const labels = item.labels || [];
      const choices = new Map(options.map((option, index) => [option, labels[index] || option]));
      if (item.key === STYLE_KEY) {
        for (const theme of webuiThemes.installed) {
          if (theme.installed) choices.set(theme.id, theme.name || theme.id);
        }
        if (value && !choices.has(value)) choices.set(value, value);
      }
      return h(
        "select",
        {
          class: "select",
          style: { maxWidth: "320px" },
          onChange: (event) => onValueChanged(item.key, event.target.value),
        },
        Array.from(choices, ([option, label]) =>
          h("option", {
            value: option,
            text: label,
            selected: option === value ? true : null,
          }),
        ),
      );
    }

    // 列表型分支放在 secret / text 之前：名单项都是 type="string"，
    // 不在这里拦截就会掉进末尾的单行输入框，回到手打逗号的老路。
    // （secret 判断之所以也必须在 text 之前，见下面那段注释）
    if (item.list) {
      return item.list_source === "platforms"
        ? platformPicker(item)
        : listEditor(item);
    }

    // secret 判断必须放在 text 之前：BILI_CK / XHS_CK / PIXIV_CK 都是
    // type="text" + secret=true（长 Cookie 想要多行输入框），原先会先命中下面的
    // textarea 分支 → 遮罩与「显示/隐藏」按钮对它们完全失效，Cookie 明文显示在页面上。
    if (item.secret) {
      // 已被凭据管理器接管的键不再手填：BILI_CK / XHS_CK / PIXIV_CK / GITHUB_TOKEN
      // 只有一个入口，避免两边各存一份互相覆盖。配置项本身仍留在 meta 里，
      // 搜索「大类/键名」照样能定位到这里。
      if (credentials.managesKey(item.key)) {
        const platform = credentials.platformOfKey(item.key);
        const state = credentials.platforms().find((entry) => entry.id === platform);
        return h("div", { class: "cred-managed" }, [
          h("span", {
            class: "cfg-dirty cred-managed-note",
            dataset: { secretHint: item.key },
            text: state && state.configured ? tr("已由凭据管理配置", "Configured in account credentials") : tr("尚未配置", "Not configured"),
          }),
          h("span", {
            class: "field-hint",
            text: showAccountPanels
              ? tr("请在上方「账号凭据」卡片里导入或检查。", "Import or check this credential in Account credentials above.")
              : tr("请前往「平台与账号」导入或检查。", "Open Platforms and accounts to import or check this credential."),
          }),
        ]);
      }
      const configured = secretConfigured(item.key);
      const input = secretInput(
        value === null || value === undefined ? "" : String(value),
        (next) => onValueChanged(item.key, next),
        // 已配置时值是空串：提示写清楚「留空 = 保持不变」，
        // 否则用户会以为清空了、又不敢保存。
        configured === true
          ? item.placeholder || tr("已配置，留空则保持不变", "Configured. Leave blank to keep the saved value.")
          : item.placeholder || "",
      );
      const clearButton = h("button", {
        type: "button", class: "btn danger",
        dataset: { secretClear: item.key },
        disabled: configured !== true,
        onClick: async () => {
          if (pendingSecretClears.has(item.key)) {
            pendingSecretClears.delete(item.key);
            delete draft[item.key];
          } else {
            const ok = await confirmDialog({
              title: tr(`清除${item.label}`, `Clear ${item.label}`),
              body: tr("点击页面的保存按钮后，该项已保存的值将被清除。", "Saving these settings clears the stored value."),
              confirmText: tr("标记清除", "Mark for clearing"), danger: true,
            });
            if (!ok) return;
            pendingSecretClears.add(item.key);
            draft[item.key] = "";
          }
          const field = input.querySelector("input");
          if (field) field.value = "";
          syncDirtyUI();
        },
      }, tr("清除已保存值", "Clear saved value"));
      return h("div", { class: "cred-generic-secret" }, [input, clearButton]);
    }

    if (item.type === "text") {
      return h("textarea", {
        class: "input",
        value: value === null || value === undefined ? "" : String(value),
        rows: 3,
        spellcheck: "false",
        onInput: (event) => onValueChanged(item.key, event.target.value),
      });
    }

    return h("input", {
      class: "input",
      type: "text",
      value: value === null || value === undefined ? "" : String(value),
      placeholder: item.placeholder || "",
      spellcheck: "false",
      onInput: (event) => onValueChanged(item.key, event.target.value),
    });
  }

  /* ---------------- 保存栏 ---------------- */

  /* 保存栏与徽标一样只同步文本 / disabled，不重建节点：渲染时把需要随改动数
     走的节点打上 data-save-* 标记，syncDirtyUI 每次值变化都会调到这里。
     首次渲染时 bar 还没挂进 container，不能拿 isConnected 当守卫（会永远跳过
     初始同步）；旧节点在 render() 被 clear 掉之后 saveBar 会立即指向新 bar，
     中间没有别的调用路径，直接改引用是安全的。 */
  function syncSaveBar() {
    if (!saveBar) return;
    const keys = dirtyKeys();
    const textNode = saveBar.querySelector("[data-save-text]");
    if (textNode) {
      textNode.textContent = keys.length
        ? tr(`已修改 ${keys.length} 项：${keys.slice(0, 3).join("、")}${keys.length > 3 ? " 等" : ""}`, `${keys.length} changed · ${keys.slice(0, 3).join(", ")}${keys.length > 3 ? "…" : ""}`)
        : tr("没有未保存的改动", "No unsaved changes");
    }
    const discard = saveBar.querySelector("[data-save-discard]");
    if (discard) discard.disabled = keys.length === 0;
    const submit = saveBar.querySelector("[data-save-submit]");
    if (submit) {
      submit.disabled = keys.length === 0;
      submit.textContent = tr("保存更改", "Save changes") + (keys.length ? tr(`（${keys.length}）`, ` (${keys.length})`) : "");
    }
  }

  function renderSaveBar() {
    const bar = h("div", { class: "savebar" }, [
      h("span", { class: "grow", dataset: { saveText: "1" } }),
      h(
        "button",
        {
          class: "btn",
          type: "button",
          dataset: { saveDiscard: "1" },
          onClick: () => {
            draft = {};
            render();
          },
        },
        tr("放弃更改", "Discard changes"),
      ),
      h(
        "button",
        {
          class: "btn danger",
          type: "button",
          onClick: (event) => resetAll(event.currentTarget),
        },
        tr("恢复默认", "Reset to defaults"),
      ),
      h(
        "button",
        {
          class: "btn primary",
          type: "button",
          dataset: { saveSubmit: "1" },
          onClick: (event) => save(event.currentTarget),
        },
      ),
    ]);
    saveBar = bar;
    syncSaveBar();
    return bar;
  }

  async function save(button) {
    const keys = dirtyKeys();
    if (!keys.length) return;

    const valuesToSave = {};
    for (const key of keys) valuesToSave[key] = draft[key];

    // 保存前的已保存值：用来判断「生效界面」是不是真的换了。
    const previousStyle = values[STYLE_KEY];
    const restore = withBusy(button, true, tr("保存中…", "Saving…"));
    try {
      const result = await ctx.api.post("config", { values: valuesToSave });
      values = result.values || values;
      secretStatus = result.secret_status || {};
      draft = {};
      pendingSecretClears.clear();
      const failed = Boolean(result.errors && result.errors.length);
      if (failed) {
        toast(tr(`部分配置未保存：${result.errors.join("；")}`, `Some settings could not be saved · ${result.errors.join(", ")}`), "err");
      } else if (result.changed && result.changed.length) {
        toast(tr(`已保存 ${result.changed.length} 项配置`, `Saved ${result.changed.length} settings`), "ok");
      } else {
        toast(tr("配置没有变化", "No settings changed"), "");
      }
      // 界面形态（经典界面 / 泡泡工坊）换了 → 回到同插件入口重新载入。
      // 只有真正改了生效值才换：保存失败、值没变、只改了别的配置都不换。
      if (!failed) {
        const plan = planStyleSwitch({
          savedKeys: keys,
          previousStyle,
          nextStyle: values[STYLE_KEY] ?? valuesToSave[STYLE_KEY],
          search: globalThis.location?.search || "",
          href: globalThis.location?.href || "",
          hash: globalThis.location?.hash || "",
        });
        if (plan.navigate) {
          toast(tr("界面已切换，正在载入…", "Loading the selected interface…"), "");
          applyStyleSwitch(plan, {
            navigate: typeof ctx.navigateToStyle === "function" ? ctx.navigateToStyle : undefined,
          });
          return;
        }
      }
      // 换界面无需等待无关面板；普通保存仍更新账号与同步状态。
      if (credentials.supported) await Promise.resolve().then(() => credentials.load()).catch(() => false);
      if (cookiecloud.supported) await Promise.resolve().then(() => cookiecloud.load()).catch(() => false);
      if (groupConfig.supported) await Promise.resolve().then(() => groupConfig.load()).catch(() => false);
      render();
    } catch (error) {
      toast(tr(`保存失败：${error.message}`, `Save failed · ${error.message}`), "err");
    } finally {
      restore();
    }
  }

  async function resetAll(button) {
    const ok = await confirmDialog({
      title: tr("恢复默认配置", "Restore default settings"),
      // 文案必须与后端一致：reset_config 除了重置配置项，还会调 bili_logout() 把
      // B 站扫码登录态一起清掉（它不在配置项里，单独存在插件数据目录）。
      // 两个提交曾各修了这句承诺的一侧 —— 代码清了、文案说没清，方向相反。
      body:
        tr(
          "所有配置项都会回到默认值，包括 Cookie、Token 与代理设置；" +
          "B 站扫码登录保存的登录态（不在配置项里）也会一并清除。这一步不能撤销。",
          "This resets all settings, including cookies, tokens, and proxies, and clears the saved Bilibili QR login. This cannot be undone.",
        ),
      confirmText: tr("恢复默认", "Reset to defaults"),
      danger: true,
    });
    if (!ok) return;

    const previousStyle = values[STYLE_KEY];
    const restore = withBusy(button, true, tr("恢复中…", "Restoring…"));
    try {
      const result = await ctx.api.post("config/reset", {});
      values = result.values || values;
      secretStatus = result.secret_status || {};
      draft = {};
      pendingSecretClears.clear();
      const failed = Boolean(result.errors && result.errors.length);
      if (failed) {
        toast(tr(`恢复默认时有操作未完成：${result.errors.join("；")}`, `Some defaults could not be restored · ${result.errors.join(", ")}`), "err");
      } else if (result.runtime_ok === false) {
        toast(tr("默认配置已写入，但运行时更新未完成，请重试", "Defaults were saved. Retry to apply them to the running plugin."), "err");
      } else {
        toast(tr(`已恢复默认（改动 ${result.changed ? result.changed.length : 0} 项）`, `Defaults restored · ${result.changed?.length || 0} settings changed`), "ok");
      }
      // 恢复默认同样可能把界面形态换掉（默认值是经典界面），规则与保存一致。
      if (!failed && result.runtime_ok !== false) {
        const plan = planStyleSwitch({
          savedKeys: [STYLE_KEY],
          previousStyle,
          nextStyle: values[STYLE_KEY],
          search: globalThis.location?.search || "",
          href: globalThis.location?.href || "",
          hash: globalThis.location?.hash || "",
        });
        if (plan.navigate) {
          toast(tr("界面已切换，正在载入…", "Loading the selected interface…"), "");
          applyStyleSwitch(plan, {
            navigate: typeof ctx.navigateToStyle === "function" ? ctx.navigateToStyle : undefined,
          });
          return;
        }
      }
      if (credentials.supported) await Promise.resolve().then(() => credentials.load()).catch(() => false);
      if (cookiecloud.supported) await Promise.resolve().then(() => cookiecloud.load()).catch(() => false);
      if (groupConfig.supported) await Promise.resolve().then(() => groupConfig.load()).catch(() => false);
      render();
    } catch (error) {
      toast(tr(`恢复失败：${error.message}`, `Reset failed · ${error.message}`), "err");
    } finally {
      restore();
    }
  }

  return {
    async mount(node) {
      container = node;
      await load();
      render();
    },
    async refresh() {
      credentials.cancelLogin();
      await load();
      render();
    },
    unmount() {
      credentials.cancelLogin();
    },
  };
}
