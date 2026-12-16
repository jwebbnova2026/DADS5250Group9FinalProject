// Runs the backend test page's own script (app/static/index.html) against saved API responses.
// Used by tests/test_static_page.py when Node is installed. Input (stdin, JSON):
//   {"html": "<page source>", "report": {...}, "responses": {"<path>": {"status": 200, "body": {...}}}}
// Output (stdout, JSON): the rendered answer, every click target, and what each click fetched and showed.
"use strict";
const vm = require("vm");

const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
const script = input.html.split("<script>")[1].split("</script>")[0];
const elements = {};
const el = (id) => (elements[id] ||= { id, innerHTML: "", textContent: "", value: "", checked: false, onclick: null,
                                       scrollIntoView() {} });
const fetched = [];
const ctx = vm.createContext({
  console,
  document: {
    getElementById: el,
    querySelectorAll: () => [],  // click handlers are invoked directly below, by data attribute
  },
  fetch: async (path) => {
    fetched.push(path);
    const r = input.responses[path] || { status: 404, body: { detail: "not in the harness" } };
    return { ok: r.status < 400, status: r.status, json: async () => r.body };
  },
  alert: () => {},
});
vm.runInContext(script + `
globalThis.__page = { show, openYear, openCitation, openObservation, setReport: (r) => { lastReport = r; } };`, ctx);

(async () => {
  const page = ctx.__page;
  const out = { error: null, clicks: [] };
  try {
    page.setReport(input.report);
    page.show(input.report);
  } catch (e) {
    out.error = String(e);
  }
  out.answer_html = el("out").innerHTML;
  const targets = [];
  for (const [attr, fn] of [["data-obs", "openObservation"], ["data-cite", "openCitation"], ["data-fy", "openYear"]]) {
    for (const m of out.answer_html.matchAll(new RegExp(`${attr}="([^"]*)"`, "g"))) targets.push([attr, fn, m[1]]);
  }
  for (const [attr, fn, value] of targets) {
    fetched.length = 0;
    el("detail").innerHTML = "";
    try {
      await page[fn](fn === "openYear" ? +value : value);
    } catch (e) {
      out.error = String(e);
    }
    out.clicks.push({ attr, value, fetched: [...fetched], detail_html: el("detail").innerHTML });
  }
  process.stdout.write(JSON.stringify(out));
})();
