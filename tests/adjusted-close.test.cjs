const {test} = require('node:test');
const assert = require('node:assert/strict');
const {simulate} = require('../portfolio.js');

test('chart preserves missing adjusted closes and the calculator checks the dates used', async t => {
  const {lookup} = await import('../api/quotes.mjs');
  let indicators;
  t.mock.method(globalThis, 'fetch', async () => ({
    ok: true,
    json: async () => ({chart: {result: [{
      meta: {currency: 'KRW'}, timestamp: [86400, 172800], indicators
    }]}})
  }));
  for (const [symbol, supplied, expected] of [
    ['NORMAL', [100, 95], [100, 95]],
    ['MISSING', undefined, [null, null]],
    ['MIXED', [90], [90, null]],
    ['INVALID', [0, -1], [null, null]]
  ]) {
    indicators = {quote: [{close: [100, 101]}]};
    if (supplied) indicators.adjclose = [{adjclose: supplied}];
    const chart = await lookup('chart', symbol);
    assert.equal(chart.adjustedCloseVersion, 1);
    assert.deepEqual(chart.data.map(row => row[2]), expected);
    const asset = {...chart, weight: 100};
    const options = {assets: [asset], amount: 100, frequency: 'day'};
    assert.equal(simulate(options).transactions[0].price, 100);
    if (expected.includes(null)) {
      assert.throws(() => simulate({...options, adjusted: true}), /수정종가가 없어/);
    } else {
      assert.equal(simulate({...options, adjusted: true}).transactions[1].price, 95);
    }
    if (symbol === 'MIXED') {
      assert.equal(simulate({...options, end: chart.data[0][0], adjusted: true}).transactions[0].price, 90);
    }
    delete asset.adjustedCloseVersion;
    assert.throws(() => simulate({...options, adjusted: true}), /출처를 확인할 수 없습니다/);
    assert.equal(simulate(options).transactions[0].price, 100);
  }
});
