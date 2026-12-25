import { existsSync, readFileSync } from 'node:fs';
import { basename, resolve } from 'node:path';

export const earningsApi = 'api/v1/semiconductor-profit/index.json';

function publicDirectory() {
  const cwd = process.cwd();
  return basename(cwd) === 'site' ? resolve(cwd, 'public') : resolve(cwd, 'site/public');
}

export function readPublicData(path: string) {
  return JSON.parse(readFileSync(resolve(publicDirectory(), path), 'utf8'));
}

export function readEarnings() {
  const doc = JSON.parse(readFileSync(resolve(publicDirectory(), earningsApi), 'utf8'));
  if (doc.schema_version !== 'semiconductor-profit-api.v1' || !Array.isArray(doc.companies)) {
    throw new Error('Unexpected semiconductor earnings schema');
  }
  return doc;
}

export function readFinancialStatements() {
  const file = resolve(publicDirectory(), 'data/financial-statements.json');
  const rows = existsSync(file) ? JSON.parse(readFileSync(file, 'utf8')) : [];
  if (!Array.isArray(rows) || rows.some(row => typeof row.is_latest !== 'boolean')) {
    throw new Error('Missing dbt financial statement period selection');
  }
  return rows;
}

export function annualOnlyEarnings(quarterlyIds: string[]) {
  const known = new Set(quarterlyIds);
  return readFinancialStatements()
    .filter(row => row.statement === 'PL' && row.is_latest && !known.has(row.company_id))
    .map(row => ({ id: row.company_id, name: row.company_name, period: row.fiscal_period, end: row.current_end }));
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
