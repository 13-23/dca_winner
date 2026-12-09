const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

test("annual cash CAPEX and failed refresh do not overwrite manual guidance", async () => {
  class Element {
    constructor() {
      this.children = [];
      this.listeners = {};
      this.value = "";
    }
    append(...children) {
      for (const child of children) {
        this.children.push(child);
        if (typeof child === "object") child.parentElement = this;
      }
    }
    setAttribute(name, value) { this[name] = value; }
    addEventListener(type, fn) { this.listeners[type] = fn; }
    get valueAsNumber() { return this.value === "" ? NaN : Number(this.value); }
  }
  const elements = new Map();
  const document = {
    createElement: () => new Element(),
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    }
  };
  const saved = { capex: {current: "18", previous: "14", date: "2025-09-27", source: "guidance"} };
  const data = {
    capex: {current: 12.715, previous: 9.447, date: "2025-09-27", unit: "USD billion", source: "SEC 10-K"},
    _status: {capex: "retained", fcf: "unavailable"}
  };
  const entry = fs.readFileSync(path.join(__dirname, "../ai-cycle.js"), "utf8");
  let requested;
  vm.runInNewContext(entry, {
    document, localStorage: {getItem: () => JSON.stringify(saved), removeItem() {}}, confirm: () => true,
    fetch: async (url) => { requested = url; return {ok: true, json: async () => data}; }
  });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requested, "data/ai-cycle.json");
  const rows = document.getElementById("ai-rows").children;
  const cells = (label) => rows.find(row => row.children[0].textContent.includes(label)).children;
  assert.equal(cells("CAPEX 가이던스")[1].children[0].value, "18");
  assert.equal(cells("연간 유형자산")[1].textContent, 12.715);
  assert.match(cells("연간 유형자산")[5].textContent, /수집 실패.*이전 값 유지/);
  assert.match(cells("빅테크 FCF")[5].textContent, /자동 수집 실패/);
  document.getElementById("ai-reset").listeners.click();
  assert.equal(cells("CAPEX 가이던스")[1].children[0].value, "");
  assert.equal(cells("연간 유형자산")[1].textContent, 12.715);
});
