import { h, clear, card, toast, confirmDialog, withBusy } from "./ui.js";

/** 分群稀疏配置面板：只展示和编辑可零重解析代价覆写的键，未支持后端时自动隐藏。 */
export function createGroupConfigPanel(ctx, { getLanguage = () => "" } = {}) {
  const detail = h("div");
  const summary = h("p", { class: "card-note", text: "读取分群覆写配置…" });
  const node = card("分群稀疏覆写配置", "仅覆写展示与交互项，跨群共享解析缓存", [summary, detail]);
  node.hidden = true;

  let supported = false;
  let state = {
    overridable_keys: [],
    overridable_items: [],
    profiles: [],
    seen_scopes: [],
  };
  let selectedScope = "";

  function itemLabel(key) {
    const found = state.overridable_items.find((item) => item.key === key);
    return found ? `${found.label} (${key})` : key;
  }

  function parseOverrideValue(item, rawText) {
    if (!item) return rawText;
    if (item.type === "bool") {
      return rawText === "true" || rawText === true;
    }
    if (item.type === "int") {
      return Number.parseInt(String(rawText).trim(), 10);
    }
    if (item.type === "list") {
      if (Array.isArray(rawText)) return rawText;
      return String(rawText ?? "")
        .split(/[,，、\s]+/)
        .map((part) => part.trim())
        .filter(Boolean);
    }
    return String(rawText ?? "");
  }

  function render() {
    clear(detail);
    if (!supported) {
      node.hidden = true;
      return;
    }
    node.hidden = false;

    summary.textContent =
      state.profiles.length > 0
        ? `已配置 ${state.profiles.length} 个分群规则；未覆写字段全部继承全局设置。`
        : "尚未配置任何分群规则，所有群聊目前全部继承全局设置。";

    const scopeInput = h("input", {
      type: "text",
      class: "input",
      placeholder: "群号（如 123456）或完整 UMO",
      value: selectedScope,
    });
    const labelInput = h("input", {
      type: "text",
      class: "input",
      placeholder: "备注名称（可选，如：摸鱼群）",
    });

    if (state.seen_scopes.length) {
      const quickSelect = h("select", {
        class: "input",
        onChange: (ev) => {
          if (ev.target.value) {
            selectedScope = ev.target.value;
            scopeInput.value = selectedScope;
          }
        },
      }, [
        h("option", { value: "", text: "从最近活跃群中选择…" }),
        ...state.seen_scopes.map((seen) =>
          h("option", {
            value: seen.scope_id,
            text: seen.label ? `${seen.label} (${seen.scope_id})` : seen.scope_id,
          }),
        ),
      ]);
      detail.appendChild(h("div", { class: "toolbar" }, [quickSelect]));
    }

    const keySelect = h(
      "select",
      { class: "input" },
      (state.overridable_items.length
        ? state.overridable_items
        : state.overridable_keys.map((key) => ({ key, label: key, type: "string" }))
      ).map((item) => h("option", { value: item.key, text: `${item.label || item.key} (${item.key})` })),
    );
    const valueHost = h("span");
    let valueInput = null;

    function syncValueEditor() {
      clear(valueHost);
      const item = state.overridable_items.find((entry) => entry.key === keySelect.value);
      if (item && item.type === "bool") {
        valueInput = h("select", { class: "input" }, [
          h("option", { value: "true", text: "开启 (true)" }),
          h("option", { value: "false", text: "关闭 (false)" }),
        ]);
      } else if (item && item.type === "select" && Array.isArray(item.options)) {
        valueInput = h(
          "select",
          { class: "input" },
          item.options.map((opt, idx) =>
            h("option", { value: opt, text: item.labels?.[idx] || opt }),
          ),
        );
      } else {
        valueInput = h("input", {
          type: "text",
          class: "input",
          placeholder: item?.type === "list" ? "逗号分隔，如 douyin,acfun（留空=全部启用）" : "输入覆写值",
        });
      }
      valueHost.appendChild(valueInput);
    }
    keySelect.addEventListener("change", syncValueEditor);
    syncValueEditor();

    const addBtn = h("button", {
      class: "btn",
      type: "button",
      text: "保存分群覆写",
      onClick: async () => {
        const sid = scopeInput.value.trim();
        if (!sid) {
          toast("请先填写群号或 UMO", "warn");
          return;
        }
        const item = state.overridable_items.find((entry) => entry.key === keySelect.value);
        const val = parseOverrideValue(item, valueInput?.value ?? "");
        const restore = withBusy(addBtn, true, "保存中…");
        try {
          const payload = {
            scope_id: sid,
            overrides: { [keySelect.value]: val },
          };
          if (labelInput.value.trim()) payload.label = labelInput.value.trim();
          await ctx.api.post("groups/save", payload);
          selectedScope = sid;
          await load();
          toast("分群覆写已保存", "ok");
        } catch (error) {
          toast(`保存失败：${error.message}`, "err");
        } finally {
          restore();
        }
      },
    });

    detail.appendChild(
      h("div", { class: "toolbar" }, [scopeInput, labelInput, keySelect, valueHost, addBtn]),
    );

    for (const profile of state.profiles) {
      const rows = Object.entries(profile.overrides || {}).map(([key, val]) =>
        h("div", { class: "toolbar" }, [
          h("span", { text: `${itemLabel(key)} = ${JSON.stringify(val)}` }),
          h("button", {
            class: "btn",
            type: "button",
            text: "移除该项",
            onClick: async () => {
              try {
                await ctx.api.post("groups/save", {
                  scope_id: profile.scope_id,
                  unset: [key],
                });
                await load();
                toast(`已移除 ${key}`, "ok");
              } catch (error) {
                toast(`操作失败：${error.message}`, "err");
              }
            },
          }),
        ]),
      );

      const delBtn = h("button", {
        class: "btn",
        type: "button",
        text: "删除分群",
        onClick: async () => {
          const ok = await confirmDialog({
            title: "删除分群覆写",
            body: `确定删除 ${profile.scope_id} 的全部稀疏覆写并恢复继承全局配置吗？`,
            confirmText: "删除",
            danger: true,
          });
          if (!ok) return;
          try {
            await ctx.api.post("groups/delete", { scope_id: profile.scope_id });
            await load();
            toast("已删除分群规则", "ok");
          } catch (error) {
            toast(`删除失败：${error.message}`, "err");
          }
        },
      });

      detail.appendChild(
        h("div", { class: "card-note" }, [
          h("strong", {
            text: profile.label ? `${profile.label} · ${profile.scope_id}` : profile.scope_id,
          }),
          " ",
          delBtn,
          ...rows,
        ]),
      );
    }
  }

  async function load() {
    try {
      const lang = getLanguage();
      const data = await ctx.api.get("groups", lang ? { lang } : undefined);
      if (!data || !Array.isArray(data.profiles) || !Array.isArray(data.overridable_keys)) {
        supported = false;
        node.hidden = true;
        return;
      }
      state = data;
      supported = true;
      render();
    } catch {
      supported = false;
      node.hidden = true;
    }
  }

  return {
    node,
    load,
    get supported() {
      return supported;
    },
  };
}
