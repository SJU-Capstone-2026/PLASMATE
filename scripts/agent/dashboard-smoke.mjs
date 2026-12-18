/** Exercise the dashboard with synthetic responses and no private journals or live services. */
import assert from 'node:assert/strict';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';

const require = createRequire(new URL('../../frontend/package.json', import.meta.url));
const {chromium} = require('@playwright/test');
const assets = new URL('../../agent/python/evals/dashboard/', import.meta.url);
const baseline = {
  score: {trials: 2, firstPass: 1, finalPass: 2, steps: {1: {trials: 2, firstPass: 1}}},
  tools: {compare_runs: {calls: 1, successes: 1, partial: 0, failed: 0, unknown: 0, timed: 0}},
};
const counts = {trials: 2, basePass: 1, candidatePass: 2};
const run = {
  id: 'a'.repeat(32), round: 1, status: 'eligible',
  splits: {learning: {...counts, passed: true, steps: {1: counts}}},
  arms: {'learning-candidate': baseline, 'evaluation-candidate': baseline},
  editor: {reason: '합성 검증', before: '<script>test</script>', after: '새 문안',
    instructions: '합성 편집 지침', input: {}, tokens: {calls: 1, measured: 1, input: 2, output: 1}},
};
const browser = await chromium.launch();
try {
  const errors = [];
  const page = await browser.newPage({locale: 'ko-KR', deviceScaleFactor: 1});
  page.setDefaultTimeout(5000);
  page.on('pageerror', error => errors.push(error.message));
  let runs = [];
  await page.route('**/*', route => {
    const url = new URL(route.request().url());
    if (url.origin !== 'http://dashboard.test') return route.abort();
    const path = url.pathname;
    if (path === '/api/baseline') return route.fulfill({json: baseline});
    if (path === '/api/runs') return route.fulfill({json: runs});
    if (path === '/api/runs/' + run.id) return route.fulfill({json: run});
    if (!['/', '/dashboard.css', '/dashboard.js'].includes(path)) return route.abort();
    return route.fulfill({path: fileURLToPath(new URL(path.slice(1) || 'index.html', assets))});
  });
  for (const width of [390, 800, 1008, 1440]) {
    runs = [];
    await page.setViewportSize({width, height: 1000});
    await page.goto('http://dashboard.test/');
    await page.getByRole('heading', {name: '학습용 기준 평가'}).waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    runs = [run];
    await page.getByRole('button', {name: '새로고침'}).click();
    await page.getByRole('button', {name: /자동개선 1회/}).click();
    await page.locator('.arm select').selectOption('evaluation-candidate');
    await page.getByRole('heading', {name: '평가용 · 수정본'}).waitFor();
    await page.getByText('<script>test</script>', {exact: true}).waitFor();
    await page.locator('.packet summary').click();
    await page.getByText('합성 편집 지침', {exact: true}).waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    assert.equal(await page.locator('#error').isVisible(), false);
    console.log('Dashboard OK', width);
  }
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
