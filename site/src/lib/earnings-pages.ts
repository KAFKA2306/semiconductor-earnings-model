import { readFileSync } from 'node:fs';
import { basename, resolve } from 'node:path';

export const earningsApi = 'api/v1/semiconductor-profit/index.json';

function publicDirectory() {
  const cwd = process.cwd();
  return basename(cwd) === 'site' ? resolve(cwd, 'public') : resolve(cwd, 'site/public');
}

export function readEarnings() {
  const doc = JSON.parse(readFileSync(resolve(publicDirectory(), earningsApi), 'utf8'));
  if (doc.schema_version !== 'semiconductor-profit-api.v1' || !Array.isArray(doc.companies)) {
    throw new Error('Unexpected semiconductor earnings schema');
  }
  return doc;
}

export function readEarningsIndex() {
  const { companies, generated_at } = readEarnings();
  const projection = JSON.parse(readFileSync(resolve(publicDirectory(), 'data/workbench-projection.json'), 'utf8'));
  const rows = projection.filter(row => row.kind === 'earnings_index');
  if (rows.length !== companies.length) throw new Error('Incomplete dbt earnings index');
  const entries = rows.map(({ id, record }) => {
    const company = companies[record.source_order];
    if (!company || company.id !== id) throw new Error('Unknown dbt earnings index company: ' + id);
    const latest = record.latest_quarter_order === null ? null : company.quarters[record.latest_quarter_order];
    if (record.latest_quarter_order !== null && !latest) throw new Error('Missing dbt earnings index quarter: ' + id);
    return { company, latest };
  });
  return { entries, generated_at, projection };
}

const wholeNumber = new Intl.NumberFormat('ja-JP', { maximumFractionDigits: 0 });
export const formatUsdMillions = (usd: number) => wholeNumber.format(usd / 1_000_000);
