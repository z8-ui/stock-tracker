#!/usr/bin/env node
/* S3-6 Commit B：指数技术分析前端契约
 * 真实执行 static/js/valuation.js 的 loadIndexAnalysis：
 *  - 成功页签显示 data_asof（数据截至），不把请求时间当数据日期
 *  - 上游空/不足时显示后端受控 msg，不渲染“数据获取失败”模板
 *  - 快速切换指数时旧请求不覆盖新请求
 */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.join(__dirname, '..', '..');
let failed = 0;
function ok(label, cond, extra) {
    if (!cond) failed++;
    console.log('  ' + (cond ? 'PASS' : 'FAIL') + '  ' + label + (extra ? '  ' + extra : ''));
}
const unhandled = [];
process.on('unhandledRejection', (e) => unhandled.push(String(e)));

const els = {};
function el(id) {
    if (!els[id]) {
        els[id] = {
            id, textContent: '', innerHTML: '', className: '', style: {},
            children: [], classList: { remove() {}, add() {} },
            appendChild(c) { this.children.push(c); this.textContent += c.textContent || ''; }
        };
    }
    return els[id];
}
const state = { fetches: [], aborts: 0, renders: 0 };
function deferred() {
    let resolve, reject;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
}

class FakeAbortController {
    constructor() { this.signal = { aborted: false }; }
    abort() { this.signal.aborted = true; state.aborts++; }
}

const sandbox = {
    window: null,
    document: {
        addEventListener: () => {},
        getElementById: el,
        querySelectorAll: () => [],
        querySelector: () => null,
        createElement: (tag) => ({ tag, style: {}, textContent: '' })
    },
    localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
    console: { log: () => {}, warn: () => {}, error: () => {} },
    echarts: { getInstanceByDom: () => null },
    Promise, Date, Math, JSON, Object, String, RegExp, parseInt, parseFloat,
    AbortController: FakeAbortController,
    setTimeout: (fn) => { fn(); return 0; },
    setInterval: () => 0,
    clearInterval: () => {},
    fetch: (url, opts) => {
        const d = deferred();
        state.fetches.push({ url, opts, d });
        return d.promise.then(b => ({ json: () => Promise.resolve(b) }));
    }
};
sandbox.window = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(ROOT, 'static/js/valuation.js'), 'utf8'),
                sandbox, { filename: 'valuation.js' });

// 图表渲染由其它测试覆盖；这里只验证摘要与请求调度
sandbox.renderEMADeviation = () => { state.renders++; };
sandbox.renderFibonacci = () => { state.renders++; };

function tick(n) {
    let p = Promise.resolve();
    for (let i = 0; i < (n || 6); i++) p = p.then(() => new Promise(r => setTimeout(r, 0)));
    return p;
}
function body(over) {
    return Object.assign({
        code: 200,
        data: {
            dates: ['2026-11-12', '2026-11-13'],
            closes: [3000, 3010],
            ema20: [2990, 3000],
            deviation: [0.3, 0.33],
            fibonacci: { high: 3100, low: 2900, levels: { '0.236': 2952.8, '0.382': 3023.6, '0.5': 3000, '0.618': 2976.4 } },
            is_mock: false,
            asof: '2026-11-13 21:00:00',
            data_asof: '2026-11-13',
            source: 'tencent'
        }
    }, over || {});
}

(async function () {
    console.log('[S3-6 B] 指数技术分析前端');

    /* A. 成功：数据截至 = data_asof，不是请求时间 */
    sandbox.loadIndexAnalysis('000001', '上证指数');
    await tick(2);
    ok('成功场景发起 1 次请求', state.fetches.length === 1, 'fetch=' + state.fetches.length);
    ok('请求 URL 带 code/name', /code=000001/.test(state.fetches[0].url));
    state.fetches[0].d.resolve(body());
    await tick();
    const html = el('tech-analysis-summary').innerHTML;
    ok('摘要包含“数据截至 2026-11-13”', /数据截至 2026-11-13/.test(html), html.slice(0, 80));
    ok('请求时间单独标注、不被当成数据日期',
       /请求时间 2026-11-13 21:00:00/.test(html) && !/数据截至 2026-11-13 21:00:00/.test(html));
    ok('is_mock=false 不渲染模拟数据徽标', !/模拟数据/.test(html));
    ok('渲染 EMA + Fib 两次', state.renders === 2, 'renders=' + state.renders);

    /* B. 上游 empty：显示后端 msg，不再显示固定“数据获取失败” */
    el('tech-analysis-summary').textContent = 'OLD-CONTENT';
    el('tech-analysis-summary').innerHTML = 'OLD-CONTENT';
    el('tech-analysis-summary').children = [];
    sandbox.loadIndexAnalysis('899050', '北证50');
    await tick(2);
    const f2 = state.fetches[state.fetches.length - 1];
    f2.d.resolve({ code: 500, msg: '暂无足够指数K线数据（仅 1 根，至少 5 根）', fetch_status: 'empty' });
    await tick();
    const box = el('tech-analysis-summary');
    ok('empty 显示后端 msg',
       box.children.length === 1 && box.children[0].textContent.indexOf('仅 1 根') >= 0,
       JSON.stringify(box.children));
    ok('empty 清除旧文本', box.textContent.indexOf('OLD-CONTENT') < 0);
    ok('empty 不使用 innerHTML 注入 msg', box.children[0].textContent.indexOf('<') < 0);
    ok('empty 不渲染图表', state.renders === 2, 'renders=' + state.renders);

    /* C. 快速切换：旧请求成功也不能覆盖新请求 */
    el('tech-analysis-summary').textContent = '';
    el('tech-analysis-summary').innerHTML = '';
    el('tech-analysis-summary').children = [];
    sandbox.loadIndexAnalysis('000001', '上证指数');
    await tick(2);
    const first = state.fetches[state.fetches.length - 1];
    sandbox.loadIndexAnalysis('399001', '深证成指');
    await tick(2);
    const second = state.fetches[state.fetches.length - 1];
    ok('切换指数时取消上一次请求', state.aborts >= 1, 'aborts=' + state.aborts);
    ok('第二次请求带新 code', /code=399001/.test(second.url));
    second.d.resolve(body({ data: Object.assign(body().data, { asof: '2026-11-13 21:10:00', data_asof: '2026-11-13', source: 'tencent' }) }));
    await tick();
    first.d.resolve(body({ data: Object.assign(body().data, { asof: '2026-11-13 21:00:00', data_asof: '2026-11-12' }) }));
    await tick();
    const switched = el('tech-analysis-summary').innerHTML;
    ok('旧请求未覆盖新指数', /21:10:00/.test(switched) && !/21:00:00/.test(switched), switched.slice(-120));
    ok('切换后数据截至仍来自新请求', /数据截至 2026-11-13/.test(switched));

    /* E. A 慢 failed、B 快成功 → 最终只有 B */
    el('tech-analysis-summary').textContent = '';
    el('tech-analysis-summary').innerHTML = '';
    el('tech-analysis-summary').children = [];
    sandbox.loadIndexAnalysis('000001', '上证指数');
    await tick(2);
    const e1 = state.fetches[state.fetches.length - 1];
    sandbox.loadIndexAnalysis('399001', '深证成指');
    await tick(2);
    const e2 = state.fetches[state.fetches.length - 1];
    e2.d.resolve(body({ data: Object.assign(body().data, { data_asof: '2026-11-13', asof: '2026-11-13 21:20:00' }) }));
    await tick();
    e1.d.reject(new Error('old failed'));
    await tick();
    const eHtml = el('tech-analysis-summary').innerHTML;
    ok('A 慢失败不覆盖 B 成功', /21:20:00/.test(eHtml) && !/网络错误/.test(eHtml));

    /* F. 同一指数连续重试：以最新请求为准 */
    el('tech-analysis-summary').textContent = '';
    el('tech-analysis-summary').innerHTML = '';
    el('tech-analysis-summary').children = [];
    sandbox.loadIndexAnalysis('000688', '科创50');
    await tick(2);
    const retry1 = state.fetches[state.fetches.length - 1];
    sandbox.loadIndexAnalysis('000688', '科创50');
    await tick(2);
    const retry2 = state.fetches[state.fetches.length - 1];
    retry2.d.resolve(body({ data: Object.assign(body().data, { asof: '2026-11-13 21:30:00' }) }));
    await tick();
    retry1.d.resolve(body({ data: Object.assign(body().data, { asof: '2026-11-13 21:00:00' }) }));
    await tick();
    const fHtml = el('tech-analysis-summary').innerHTML;
    ok('同指数重试以最新请求为准', /21:30:00/.test(fHtml) && !/21:00:00/.test(fHtml));

    /* D. 网络错误：当前请求显示网络错误，不抛 unhandled */
    el('tech-analysis-summary').textContent = '';
    el('tech-analysis-summary').innerHTML = '';
    el('tech-analysis-summary').children = [];
    sandbox.loadIndexAnalysis('000688', '科创50');
    await tick(2);
    state.fetches[state.fetches.length - 1].d.reject(new Error('down'));
    await tick();
    const errBox = el('tech-analysis-summary');
    ok('网络错误显示受控文案', errBox.children.length === 1 && /网络错误/.test(errBox.children[0].textContent));
    ok('无 unhandledRejection', unhandled.length === 0, unhandled.join(' | '));

    if (failed) {
        console.log('FAILED ' + failed);
        process.exit(1);
    }
    console.log('ALL PASS');
})();
