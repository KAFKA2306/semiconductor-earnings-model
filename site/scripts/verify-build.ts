import fs from 'node:fs';
import path from 'node:path';
import { isDeepStrictEqual } from 'node:util';

const root = process.cwd();
const dist = path.join(root, 'dist');
const indexPath = path.join(dist, 'index.html');
const projectsPath = path.join(dist, 'projects/index.html');
const earningsPath = path.join(dist, 'earnings/index.html');
const earningsApiPath = path.join(dist, 'api/v1/semiconductor-profit/index.json');
const componentPath = path.join(root, 'src/components/ResearchWorkbench.astro');
const cssPath = path.join(dist, 'assets/bi-workbench.css');
const jsPath = path.join(dist, 'assets/bi-workbench.js');
const statePath = path.join(dist, 'assets/workspace-state.js');
const chartEnginePath = path.join(dist, 'assets/chart-engine.js');
const dataEnginePath = path.join(dist, 'assets/workbench-data-engine.js');
const auxCssPath = path.join(dist, 'assets/aux-workbench.css');
const financialPath = path.join(dist, 'api/v3/financial-database/index.json');
const infrastructurePath = path.join(dist, 'api/v1/ai-infrastructure/index.json');
const infrastructureCoveragePath = path.join(dist, 'api/v1/ai-infrastructure/coverage.json');

for (const file of [indexPath, projectsPath, earningsPath, earningsApiPath, componentPath, cssPath, jsPath, statePath, chartEnginePath, dataEnginePath, auxCssPath, financialPath, infrastructurePath, infrastructureCoveragePath]) {
  if (!fs.existsSync(file)) throw new Error('Required Pages artifact is missing: ' + path.relative(root, file));
}

const home = fs.readFileSync(indexPath, 'utf8');
const earnings = fs.readFileSync(earningsPath, 'utf8');
const html = fs.readFileSync(projectsPath, 'utf8');
const component = fs.readFileSync(componentPath, 'utf8');
const css = fs.readFileSync(cssPath, 'utf8');
const js = fs.readFileSync(jsPath, 'utf8');
const workspaceState = fs.readFileSync(statePath, 'utf8');
const chartEngine = fs.readFileSync(chartEnginePath, 'utf8');
const dataEngine = fs.readFileSync(dataEnginePath, 'utf8');
const auxCss = fs.readFileSync(auxCssPath, 'utf8');
const financial = JSON.parse(fs.readFileSync(financialPath, 'utf8'));
const infrastructure = JSON.parse(fs.readFileSync(infrastructurePath, 'utf8'));
const infrastructureCoverage = JSON.parse(fs.readFileSync(infrastructureCoveragePath, 'utf8'));
const expectedSha = process.env.PUBLIC_BUILD_SHA;

if (!html.includes('<title>Projects | Semiconductor Research Workbench</title>')) {
  throw new Error('Projects workbench title is missing');
}
for (const marker of [
  'data-workbench',
  'SEMICON LEDGER',
  'RESEARCH WORKBENCH',
  'data-table-body',
  'data-inspector',
  'data-compare-bar',
  'data-command',
  'data-open-columns',
  'data-open-compare',
  'data-open-views',
  'data-open-export',
  'data-open-mobile-nav',
  'data-mobile-nav-dialog',
  'data-open-workspaces',
  'data-save-workspace',
  'data-workspace-dialog',
  'data-watchlist-filter',
  'data-add-watchlist',
  'data-linked-strip',
  'data-chart-panel',
  'assets/chart-engine.js',
  'data-export-json',
  'data-export-full',
  'Full canonical JSON',
  'data-export-meta',
  'data-copy-api',
  'Displayed JSON',
  'Metadata JSON',
  'Save workspace',
  'Export',
]) {
  if (!html.includes(marker)) throw new Error('Projects workbench is missing marker: ' + marker);
}
for (const route of ['companies','capacity','facilities','activity','evidence','quality','model','resilience']) {
  const file = path.join(dist, route, 'index.html');
  if (!fs.existsSync(file)) throw new Error('Workbench route is missing: ' + route);
  const page = fs.readFileSync(file, 'utf8');
  if (!page.includes('data-workbench')) throw new Error(route + ' is not using shared workbench shell');
}
for (const forbidden of ['AIインフラで、最後に何が変わったか。','headline-card primary','pastel-watercolor.css','research-context.js','research-context.css']) {
  if (html.includes(forbidden)) throw new Error('Legacy marketing UI leaked into root: ' + forbidden);
}
for (const marker of [
  '--wb-rail:64px',
  '--wb-inspector:340px',
  'min-width:960px',
  '.wb-nav .ico svg',
  '.wb-table',
  '.wb-inspector',
  '.wb-command',
  '.wb-bottom',
  'font-variant-numeric:tabular-nums',
  '@media(max-width:760px)',
  '.wb-mobile-nav',
  '.wb-linked-strip',
  '[data-sort-dir=asc]',
  '[data-sort-dir=desc]',
  'attr(data-sort-rank)',
  '.wb-chart-panel',
  '.wb-bar-chart',
  '.wb-pastel-line',
  '.wb-pie',
  '.wb-col-resizer',
  '.wb-pinned',
  'tr[data-row]:focus-visible',
  '@media(max-width:1366px)',
]) {
  if (!css.includes(marker)) throw new Error('BI CSS is missing contract marker: ' + marker);
}
for (const marker of [
  "new URLSearchParams(location.search)",
  "params.set('compare'",
  "params.set('cols'",
  "params.set('sorts'",
  "localStorage.getItem('semicon:saved-views')",
  "navigator.clipboard.writeText",
  "exportRows('visible')",
  'openCompare',
  'renderColumnDialog',
  'renderSavedViews',
  'linkedWorkspaceHtml',
  'data-linked-route',
  'exportMetadata',
  'copyApiUrl',
  'Built-in screens',
  'data-column-preset',
  'VIRTUALIZE_AT = 200',
  "dataset.virtualized = 'true'",
  "params.append('f'",
  "params.append('x'",
  'openCellMenu',
  'addCrossFilter',
  "ev.key.toLowerCase()==='k'",
  "ev.key==='/'",
  'data-inspector-tab',
  'applyInspectorTab',
  'renderSortState',
  'aria-sort',
  'data-sort-rank',
  'state.table.sorts',
  'renderLinkedStrip',
  'renderChart',
  'openChartMenu',
  'TABLE_LAYOUT_KEY',
  'WORKSPACE_KEY',
  'WATCHLIST_KEY',
  'saveWorkspace',
  'renderSavedWorkspaces',
  'workspaceApi.restore',
  'exportFullCanonical',
  'addSelectedToWatchlist',
  'watchlistOnly',
  'moveColumn',
  'ensureColumnResizers',
  'workspaceApi.setActive',
  "ev.key==='ArrowDown'",
  'ev.shiftKey',
  'ev.metaKey||ev.ctrlKey',
  'toggleKeyboardSelection',
  'selectRange',
  'SemiconWorkbenchDebug',
  'run500RowPerformance',
  'openInspector',
]) {
  if (!js.includes(marker)) throw new Error('BI interaction contract is missing: ' + marker);
}

for (const marker of [
  'SemiconDataEngine',
  'filterSortRows',
  'performanceFixture',
  'count=500',
  'state.sorts',
]) {
  if (!dataEngine.includes(marker)) throw new Error('Workbench data-engine contract is missing: ' + marker);
}
for (const marker of [
  '--aux-bg:',
  '.table-wrap',
  '.metric-grid',
  '@media(max-width:760px)',
]) {
  if (!auxCss.includes(marker)) throw new Error('Auxiliary workbench CSS is missing: ' + marker);
}
for (const route of ['china-ai']) {
  const file=path.join(dist,route,'index.html');
  if(!fs.existsSync(file)) throw new Error('Auxiliary research route missing: '+route);
  const page=fs.readFileSync(file,'utf8');
  if(!page.includes('data-aux-workbench')) throw new Error(route+' is not using auxiliary research surface');
  if(page.includes('pastel-watercolor.css')) throw new Error(route+' still receives global pastel-watercolor CSS');
  if(!page.includes('assets/aux-workbench.css')) throw new Error(route+' is missing neutral auxiliary CSS');
}
{
  const policyPath = path.join(dist, 'investment-policy/index.html');
  if (!fs.existsSync(policyPath)) throw new Error('Investment policy route missing: investment-policy/index.html');
  const policyPage = fs.readFileSync(policyPath, 'utf8');
  if (!policyPage.includes('data-earnings-page')) throw new Error('Investment policy is not using the earnings page layout');
  if (policyPage.includes('data-aux-workbench') || policyPage.includes('assets/aux-workbench.css')) {
    throw new Error('Investment policy still uses the retired auxiliary workbench');
  }
  if (!policyPage.includes('data-policy-section="economics"')) throw new Error('Investment policy is missing the economics table');
  if (!policyPage.includes('未検証')) throw new Error('Investment policy does not mark unverified values');
  const policyExport = path.join(dist, 'data/sandisk-investment-policy.json');
  if (!fs.existsSync(policyExport)) throw new Error('Missing dbt Sandisk investment policy export');
}
{
  const ledgerPath = path.join(dist, 'ledger/index.html');
  if (!fs.existsSync(ledgerPath)) throw new Error('Ledger route missing: ledger/index.html');
  const ledgerPage = fs.readFileSync(ledgerPath, 'utf8');
  if (!ledgerPage.includes('data-earnings-page')) throw new Error('Ledger is not using the earnings page layout');
  if (!ledgerPage.includes('data-ledger-gate')) throw new Error('Ledger page is missing the publication gate summary');
  if (ledgerPage.includes('data-aux-workbench') || ledgerPage.includes('assets/aux-workbench.css')) {
    throw new Error('Ledger page still uses the retired auxiliary workbench');
  }
}
for (const marker of [
  'SemiconChartEngine',
  'pieAllowed',
  "view==='projects'",
  "type:'bar'",
  "model.type='pie'",
]) {
  if (!chartEngine.includes(marker)) throw new Error('Chart engine contract is missing: ' + marker);
}
for (const marker of [
  'workspace-state.v1',
  'active: {rowId:null, entityId:null, projectId:null, recordId:null}',
  'selected: new Set()',
  'filter:',
  'toggleSelected',
  'setInspectorTab',
  'snapshot',
  'restore',
  'watchlist:new Set()',
  'widgets:',
  'sorts:',
]) {
  if (!workspaceState.includes(marker)) throw new Error('WorkspaceState contract is missing: ' + marker);
}
for (const marker of [
  "NULL ≠ 0",
  "Actual ≠ Guidance",
  "site/public/data/workbench-projection.json",
  "linkedByEntity",
  "change_type",
  "activityProjection",
  "semiconductor-workbench-export.v1",
  "icons = {",
  "set:html={icon}",
]) {
  if (!component.includes(marker)) throw new Error('Canonical workbench contract is missing: ' + marker);
}
for (const [route, apiRoute, key] of [
  ['projects', 'projects', 'projects'], ['companies', 'entities', 'entities'],
  ['evidence', 'events', 'events'], ['facilities', 'facilities', 'facilities'],
]) {
  const page = fs.readFileSync(path.join(dist, route, 'index.html'), 'utf8');
  const embedded = page.match(/<script[^>]*id="workbench-data"[^>]*>([\s\S]*?)<\/script>/)?.[1];
  const expected = JSON.parse(fs.readFileSync(path.join(dist, 'api/v2', apiRoute, 'index.json'), 'utf8'))[key];
  if (!embedded || !isDeepStrictEqual(JSON.parse(embedded).rows.map(row => row.raw), expected)) {
    throw new Error('Workbench raw export does not match its canonical API: ' + route);
  }
}
const cashRows = JSON.parse(fs.readFileSync(path.join(dist, 'data/annual-cash-flow.json'), 'utf8'));
const cashPage = fs.readFileSync(path.join(dist, 'financials/index.html'), 'utf8');
if (!cashRows.length || (cashPage.match(/data-cash-row=/g) ?? []).length !== cashRows.length) {
  throw new Error('Cash flow page does not show every dbt row');
}
const earningsData = JSON.parse(fs.readFileSync(earningsApiPath, 'utf8'));
const base = '/' + process.env.GITHUB_REPOSITORY.split('/')[1] + '/';
for (const target of ['nand-orders', 'cloud-decision', 'companies-heading']) {
  if (!home.includes('href="#' + target + '"') || !home.includes('id="' + target + '"')) {
    throw new Error('Decision-first navigation cannot reach ' + target);
  }
}
if (home.indexOf('data-research-questions') >= home.indexOf('id="companies-heading"')
    || !home.includes('href="' + base + 'capacity/#equipment-orders"')
    || !home.includes('href="' + base + 'earnings/#cloud-cash-flow"')
    || !earnings.includes('id="cloud-cash-flow"')
    || earnings.includes('data-research-questions')) {
  throw new Error('Decision-first entry replaced or detached the existing research pages');
}
const directoryRows = [home, earnings].map(page => {
  if (!page.includes('data-earnings-page') ||
      !page.includes('<title>半導体企業の四半期決算</title>') ||
      !page.includes('href="' + base + 'projects/"') ||
      page.includes('data-inspector')) {
    throw new Error('Earnings entry does not show the company directory');
  }
  if (expectedSha && !page.includes('data-build-sha="' + expectedSha + '"')) {
    throw new Error('Earnings entry does not expose build SHA ' + expectedSha);
  }
  return page.match(/<tr\b[^>]*\bdata-company-row\b[^>]*>[\s\S]*?<\/tr>/g) ?? [];
});
for (const company of earningsData.companies) {
  const route = 'earnings/' + company.id + '/';
  const latest = company.quarters[0];
  const expectedFilings = latest ? [...new Set([latest.revenue.source_url, latest.operating_income.source_url])] : [];
  for (const rows of directoryRows) {
    const row = rows.find(entry => entry.includes('href="' + base + route + '"'));
    if (!row) throw new Error('Earnings entry cannot reach ' + company.id);
    const links = Array.from(row.matchAll(/<a\b(?=[^>]*\bdata-filing-link\b)[^>]*\bhref="([^"]+)"[^>]*>/g), match => match[1]);
    if ((latest && !row.includes('datetime="' + latest.period_end + '"')) ||
        links.length !== expectedFilings.length || expectedFilings.some((url, i) => url !== links[i])) {
      throw new Error('Earnings entry shows incorrect or missing quarter filings for ' + company.id);
    }
  }
  const report = fs.readFileSync(path.join(dist, route, 'index.html'), 'utf8');
  for (const data of company.earnings_breakdowns ?? []) {
    const marker = 'data-earnings-breakdown="' + data.source.accession + '"';
    const section = (report.match(/<section\b[^>]*data-earnings-breakdown="[^"]+"[^>]*>[\s\S]*?<\/section>/g) ?? [])
      .find(entry => entry.includes(marker));
    const rows = new Map([...(section ?? '').matchAll(/<tr\b[^>]*data-breakdown-concept="([^"]+)"[^>]*>[\s\S]*?<\/tr>/g)]
      .map(match => [match[1], match[0]]));
    for (const row of [...data.market_revenue, ...data.segment_operating_income]) {
      const actual = rows.get(row.concept);
      const cells = actual ? [...actual.matchAll(/<td\b[^>]*>([\s\S]*?)<\/td>/g)]
        .map(match => Number(match[1].replace(/<[^>]+>/g, '').replace(/,/g, '').trim())) : [];
      if (!isDeepStrictEqual(cells, [row.prior, row.current, row.delta]) ||
          !actual?.includes('href="' + row.prior_source + '"') || !actual?.includes('href="' + row.current_source + '"')) {
        throw new Error('Rendered and API filing breakdown differ: ' + company.id + '/' + row.concept);
      }
    }
    if (!section || !section.includes('href="' + data.source.filing_index_url + '"') ||
        !section.includes('Data Center 単独の営業利益') ||
        !section.includes('この開示では確認できません') ||
        data.limits.data_center_operating_income !== null || data.limits.customer_capex_to_revenue !== null) {
      throw new Error('Filing breakdown evidence or non-disclosure missing for ' + company.id);
    }
    const individual = JSON.parse(fs.readFileSync(path.join(dist, 'api/v1/semiconductor-profit/companies', company.id + '.json'), 'utf8'));
    if (!isDeepStrictEqual(individual.earnings_breakdowns, company.earnings_breakdowns)) {
      throw new Error('Company API and earnings index breakdowns differ for ' + company.id);
    }
  }

  if (!latest) {
    if (report.includes('<table') || !report.includes('現在の収録データにありません')) {
      throw new Error('Missing quarters are not explicit for ' + company.id);
    }
    continue;
  }
  if (!report.includes('datetime="' + latest.period_end + '"') ||
      ![latest.revenue, latest.operating_income].every(fact => report.includes('href="' + fact.source_url + '"'))) {
    throw new Error('Latest quarter or its filings are missing for ' + company.id);
  }
}
const nvidiaQ3 = earningsData.companies.find(company => company.id === 'nvidia')?.earnings_breakdowns
  ?.find(data => data.source.accession === '0001045810-26-000101');
if (!nvidiaQ3 || nvidiaQ3.data_center_share_of_growth_pct !== 95.8 ||
    nvidiaQ3.segment_operating_income.find(row => row.concept === 'consolidated_operating_income')?.delta !== 41510) {
  throw new Error('NVIDIA FY2027 Q3 filing breakdown missing or unreconciled');
}
if (expectedSha && !html.includes('data-build-sha="' + expectedSha + '"')) {
  throw new Error('Projects workbench does not expose build SHA ' + expectedSha);
}

const cloudCash = infrastructure.cloud_cash_flow;
const comparison = [2025, 2026].map(year => cloudCash?.totals.find(row => row.period_end === `${year}-09-30`));
const cashExpected = [[61724, 60097], [-26425, -29932]];
if (!comparison.every((row, i) => row?.company_count === 4
    && row.cash_purchase_fcf === cashExpected[i][0]
    && row.after_finance_lease_fcf === cashExpected[i][1])
    || !cloudCash.rows.every(row => row.cash_flow_source_url.startsWith('https://'))
    || new Set(cloudCash.rows.map(row => row.company + ':' + row.period_end)).size !== cloudCash.rows.length
    || !cashExpected.flat().every(value => earnings.includes(Math.abs(value).toLocaleString('ja-JP')))) {
  throw new Error('Cloud cash flow: public API, source links or comparison do not match the earnings page');
}

if (infrastructure.schema_version !== 'ai-infrastructure-view.v2') {
  throw new Error('Unexpected AI infrastructure schema: ' + infrastructure.schema_version);
}
if (infrastructure.observations.some((row) => row.concept_id === 'capital_expenditures' && row.source_tier === 'primary_regulatory')) {
  throw new Error('SEC cash PP&E leaked into the company total-CapEx concept');
}
const cashPpe = infrastructure.observations.filter(
  (row) => row.sec_concept === 'PaymentsToAcquirePropertyPlantAndEquipment',
);
if (!cashPpe.length || cashPpe.some((row) => row.concept_id !== 'cash_paid_for_property_plant_equipment')) {
  throw new Error('SEC cash PP&E is missing or mislabeled');
}
const q4 = infrastructure.observations.find((row) => row.id === 'microsoft:2026-06-30:capital-expenditures:actual');
const q1 = infrastructure.observations.find((row) => row.id === 'microsoft:2026-09-30:capital-expenditures:guidance');
if (q4?.value !== 41_000_000_000 || q4.value_type !== 'actual'
    || q1?.value !== 50_000_000_000 || q1.qualifier !== 'greater_than' || q1.value_type !== 'company_guidance') {
  throw new Error('Microsoft CapEx actual or guidance changed');
}
if (infrastructureCoverage.observation_count !== infrastructure.observations.length
    || infrastructureCoverage.company_count < 10
    || !['compute', 'memory', 'network', 'power'].every((domain) => infrastructureCoverage.domains.includes(domain))) {
  throw new Error('AI infrastructure coverage does not match the published observations');
}
if (!financial.extensions?.includes('nand-operating-kpis.v1')) {
  throw new Error('NAND operating KPI extension is missing');
}
if ((financial.audit?.counts?.nand_actual_observations ?? 0) < 8) {
  throw new Error('NAND actual observation coverage is below the required baseline');
}
if ((financial.views?.nand_kpi_comparisons?.length ?? 0) < 4) {
  throw new Error('NAND comparison view is incomplete');
}

console.log('earnings_entry=PASS projects_workbench=PASS cross_filter=PASS ai_schema=' + infrastructure.schema_version + ' hash=' + financial.content_hash);
