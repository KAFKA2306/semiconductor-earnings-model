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

const manifest = JSON.parse(readFileSync("analytics/dbt/target/manifest.json", "utf8")) as {
  nodes: Record<string, Model>;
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
