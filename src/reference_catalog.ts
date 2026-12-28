import { readFileSync, writeFileSync } from "node:fs";

type Column = { name: string; data_type?: string; description?: string };
type Model = {
  resource_type: string;
  name: string;
  original_file_path: string;
  description?: string;
  meta?: { grain?: string };
  config: { materialized?: string; meta?: { grain?: string } };
  depends_on: { nodes: string[] };
  columns?: Record<string, Column>;
};

const manifest = JSON.parse(readFileSync("dbt/target/manifest.json", "utf8")) as {
  nodes: Record<string, Model>;
  sources: Record<string, { unique_id: string; source_name: string; name: string; depends_on?: { nodes: string[] } }>;
};
const models = Object.keys(manifest.nodes).sort().flatMap((id) => {
  const m = manifest.nodes[id];
  if (m.resource_type !== "model") return [];
  const columns = m.columns ?? {};
  return [{
    id, name: m.name, path: m.original_file_path, description: m.description ?? "",
    grain: m.meta?.grain ?? m.config.meta?.grain ?? null,
    materialized: m.config.materialized ?? null, inputs: [...m.depends_on.nodes].sort(),
    columns: Object.keys(columns).sort().map((key) => ({
      name: columns[key].name, type: columns[key].data_type ?? null,
      description: columns[key].description ?? "",
    })),
  }];
});
const escape = (s: string | null) => (s ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
const sections = models.map((m) => {
  const columns = m.columns.map((c) =>
    `<tr><td>${escape(c.name)}<td>${escape(c.type)}<td>${escape(c.description)}`
  );
  return [
    `<h2>${escape(m.name)}</h2><p>${escape(m.description)}</p>`,
    `<p>粒度: ${escape(m.grain)}／形態: ${escape(m.materialized)}</p>`,
    `<p>定義: <code>${escape(m.path)}</code>／依存: ${escape(m.inputs.join(", "))}</p>`,
    ...(columns.length ? ["<table><thead><tr><th>列<th>型<th>意味<tbody>", ...columns, "</table>"] : []),
  ].join("\n");
});
writeFileSync("docs/catalog.json", JSON.stringify({ models }, null, 2) + "\n");
writeFileSync("docs/specification.html", [
  '<!doctype html><html lang="ja"><meta charset="utf-8"><title>dbt 設計仕様</title>',
  '<h1>dbt 設計仕様</h1><p><a href="catalog.json">機械可読の台帳</a></p>',
  "<p>粒度と列の型はdbtで宣言された内容。未宣言は空欄。</p>",
  ...sections, "</html>", "",
].join("\n"));

const modelIds = new Set(models.map((model) => model.id));
const mermaidName = (name: string) => `m_${name.replaceAll(/[^A-Za-z0-9_]/g, "_")}`;
const sources = Object.values(manifest.sources ?? {}).sort((a, b) => a.unique_id.localeCompare(b.unique_id));
const sourceIds = new Set(sources.map((source) => source.unique_id));
const sourceName = (source: { source_name: string; name: string }) => `s_${sourceNameKey(source.source_name, source.name)}`;
const sourceNameKey = (group: string, name: string) => `${group}_${name}`.replaceAll(/[^A-Za-z0-9_]/g, "_");
const diagram = [
  "# dbt model ER diagram",
  "",
  "Generated from `dbt/target/manifest.json` by `mise run docs`. Arrows show dbt model and source dependencies, not declared database foreign keys.",
  "",
  "```mermaid",
  "flowchart LR",
  ...models.map((model) => `  ${mermaidName(model.name)}[\"${model.name}\"]`),
  ...sources.map((source) => `  ${sourceName(source)}[(\"${source.source_name}.${source.name}\")]`),
  ...models.flatMap((model) => model.inputs
    .filter((input) => modelIds.has(input) || sourceIds.has(input))
    .map((input) => {
      const source = sources.find((candidate) => candidate.unique_id === input);
      return source
        ? `  ${sourceName(source)} --> ${mermaidName(model.name)}`
        : `  ${mermaidName(input.split(".").at(-1)!)} --> ${mermaidName(model.name)}`;
    })),
  "```",
  "",
].join("\n");
writeFileSync("docs/model-er-diagram.md", diagram);

const domains: Record<string, string[]> = {
  "決算・財務実績": ["earnings", "financial", "revenue", "cash_flow", "sec", "quarterly", "annual"],
  "CapEx・設備投資": ["capex", "equipment", "orders_backlog", "customer_commitments", "infrastructure"],
  "AI需要・トークン": ["ai_demand", "openrouter", "vercel", "token", "model_shares"],
  "研究比較・公開出力": ["research", "comparison", "publication", "workbench", "projection", "factor"],
};
const auditPattern = /audit|integrity|coherence|duplicate|coverage|completeness|contract|test/i;
const domainFor = (name: string) => Object.entries(domains).find(([, terms]) => terms.some((term) => name.toLowerCase().includes(term)))?.[0] ?? "研究比較・公開出力";
const roleFor = (model: (typeof models)[number]) => model.description.split(/[。\n]/)[0] || model.name;
const esc = (value: unknown) => String(value ?? "未定義").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]!);
const nodeData = models.map((model) => ({ ...model, role: roleFor(model), audit: auditPattern.test(model.name) }));
const groups = Object.keys(domains).map((domain) => `<section><h2>${esc(domain)}</h2><div class="cards">${nodeData.filter((m) => domainFor(m.name) === domain && !m.audit).map((m) => `<article class="node" data-id="${esc(m.id)}"><b>${esc(m.name)}</b><small>${esc(m.role)}</small><small>grain: ${esc(m.grain)}</small></article>`).join("")}</div></section>`).join("");
const core = nodeData.filter((m) => !m.audit && m.columns.length).map((m) => `<article class="node" data-id="${esc(m.id)}"><h3>${esc(m.name)}</h3><p>${esc(m.role)} · grain: ${esc(m.grain)}</p><table><thead><tr><th>列</th><th>型</th></tr></thead><tbody>${m.columns.map((c) => `<tr><td>${esc(c.name)}</td><td>${esc(c.type)}</td></tr>`).join("")}</tbody></table></article>`).join("");
const auditList = nodeData.filter((m) => m.audit || !m.inputs.some((id) => modelIds.has(id) || sourceIds.has(id))).map((m) => `<li><code>${esc(m.name)}</code> — ${esc(m.role)}${m.audit ? " [監査・整合性]" : " [未接続]"}</li>`).join("");
const links = models.flatMap((model) => model.inputs.filter((id) => modelIds.has(id) || sourceIds.has(id)).map((id) => [id, model.id])).map(([a, b]) => [a.split(".").at(-1), b.split(".").at(-1)]);
const mapHtml = `<!doctype html><html lang="ja"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>dbt Model Map</title><style>body{font:15px system-ui;margin:2rem;background:#f5f7fa;color:#172033}nav{position:sticky;top:0;background:#fff;padding:1rem;z-index:2}button{padding:.65rem;margin-right:.5rem}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:.7rem}.node{background:white;border:1px solid #cad3df;border-radius:8px;padding:.8rem;margin:.3rem}.node small{display:block;color:#526176;margin-top:.3rem}table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:.3rem;text-align:left}.active{outline:3px solid #3182ce}.related{background:#fff4c2}.hidden{display:none}section{margin:1.5rem 0}</style><h1>dbt モデルマップ</h1><nav><button data-tab="overview">全体マップ</button><button data-tab="core">中核ER図</button><button data-tab="audit">監査・未接続</button></nav><main id="overview">${groups}</main><main id="core" class="hidden"><p>ノードを選択すると上流・下流モデルを強調します。接続線はdbt依存関係を示します。</p><div class="cards">${core}</div><svg id="edges" width="100%" height="24"></svg></main><main id="audit" class="hidden"><h2>監査・整合性チェックと未接続モデル</h2><ul>${auditList}</ul></main><script>const edges=${JSON.stringify(links)};document.querySelectorAll('nav button').forEach(b=>b.onclick=()=>{document.querySelectorAll('main').forEach(m=>m.classList.toggle('hidden',m.id!==b.dataset.tab))});document.querySelectorAll('.node').forEach(n=>n.onclick=()=>{const id=n.dataset.id.split('.').pop(),near=new Set([id]);edges.forEach(([a,b])=>{if(a===id)near.add(b);if(b===id)near.add(a)});document.querySelectorAll('.node').forEach(x=>{x.classList.remove('active','related');if(x.dataset.id.endsWith(id))x.classList.add('active');else if(near.has(x.dataset.id.split('.').pop()))x.classList.add('related')})})</script></html>`;
writeFileSync("docs/model-map.html", mapHtml);
