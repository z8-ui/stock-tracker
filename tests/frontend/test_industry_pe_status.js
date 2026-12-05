#!/usr/bin/env node
/* S3-5B 前端契约：Node 真实执行 static/js/industry_pe_status.js 的 view()。
 * 不复制实现 —— 直接 eval 生产文件（IIFE 往 window 挂 industryPeStatus）。
 * 另外用源码守卫确认 valuation.js 的状态来源与文案没有退回旧字段。
 */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const STATUS_JS = path.join(__dirname, '..', '..', 'static', 'js', 'industry_pe_status.js');
const VALUATION_JS = path.join(__dirname, '..', '..', 'static', 'js', 'valuation.js');
const BASE_HTML = path.join(__dirname, '..', '..', 'templates', 'base.html');
const src = fs.readFileSync(STATUS_JS, 'utf8');

const sandbox = { window: {}, console };
vm.createContext(sandbox);
vm.runInContext(src, sandbox, { filename: STATUS_JS });
const st = sandbox.window.industryPeStatus;

let total = 0, failed = 0;
function check(label, got, want) {
    total++;
    const ok = JSON.stringify(got) === JSON.stringify(want);
    if (!ok) { failed++; console.log(`  FAIL  ${label}: got=${JSON.stringify(got)} want=${JSON.stringify(want)}`); }
    else console.log(`  PASS  ${label}`);
}
function checkTrue(label, cond) {
    total++;
    if (!cond) { failed++; console.log(`  FAIL  ${label}`); }
    else console.log(`  PASS  ${label}`);
}

console.log('[S3-5B] industry_pe_status.js 真实执行');

// 1. 本次实时成功
const live = st.view({fetch_status: 'success', served_from: 'network', freshness: 'fresh', fetched_at: 1762900000});
check('network success kind', live.kind, 'live');
check('network success message', live.message, '本次取得东方财富行业 PE');
check('network success badge', live.badge, '实时');
check('network success 带抓取时间', live.fetchedAt, 1762900000);

// 2. 命中缓存（不能说"本次取得"）
const mem = st.view({fetch_status: 'not_attempted', served_from: 'memory', freshness: 'fresh', fetched_at: 1762900000});
check('memory hit kind', mem.kind, 'cache');
check('memory hit message', mem.message, '行业 PE 来自本地缓存');
checkTrue('memory hit 不是 live', mem.kind !== 'live');

const file = st.view({fetch_status: 'not_attempted', served_from: 'file', freshness: 'stale', fetched_at: 1762800000});
check('file hit message', file.message, '行业 PE 来自本地缓存');
check('file hit 保留原始时间', file.fetchedAt, 1762800000);

// 3. 刷新失败 → 旧缓存
const fb1 = st.view({fetch_status: 'failed', served_from: 'memory_fallback', failed_step: 3, http_status: 500, fetched_at: 1762800000});
check('refresh failed kind', fb1.kind, 'degraded');
check('refresh failed message', fb1.message, '本次刷新失败，当前展示旧行业 PE（行业 PE 获取失败（第 3 步） · HTTP 500）');
checkTrue('refresh failed 不是实时', fb1.kind !== 'live');

// 4. 上游 empty → 旧缓存（与 failed 文案必须不同）
const fb2 = st.view({fetch_status: 'empty', served_from: 'file_fallback', failed_step: 3});
check('empty fallback message', fb2.message, '本次未返回行业 PE，当前展示旧缓存（上游未返回行业 PE 数据（第 3 步））');
checkTrue('empty 与 failed 文案不同', fb2.message !== fb1.message);

// 4b. 同股并发里"等别人构建"的请求（not_attempted）→ 旧缓存
//     它一次都没请求上游，既不能说"刷新失败"，也不能说"未返回"
const fb3 = st.view({fetch_status: 'not_attempted', served_from: 'file_fallback', fetched_at: 1762800000});
check('not_attempted fallback kind', fb3.kind, 'degraded');
check('not_attempted fallback message', fb3.message, '本次未单独请求上游，当前展示已有旧行业 PE');
checkTrue('not_attempted 不冒充刷新失败', fb3.message.indexOf('刷新失败') < 0);
checkTrue('not_attempted 不冒充未返回', fb3.message.indexOf('未返回') < 0);
check('not_attempted fallback 保留原始时间', fb3.fetchedAt, 1762800000);

// 4c. not_attempted + memory_fallback：生产代码当前无法触发该组合，
//     这里只做纯函数兼容防御——将来若出现，也不能退回"本次刷新失败"
const fb4 = st.view({fetch_status: 'not_attempted', served_from: 'memory_fallback'});
check('not_attempted memory_fallback kind', fb4.kind, 'degraded');
check('not_attempted memory_fallback message', fb4.message, '本次未单独请求上游，当前展示已有旧行业 PE');
checkTrue('三路回退文案两两不同',
          fb1.message !== fb2.message && fb2.message !== fb3.message && fb1.message !== fb3.message);

// 5. 三个步骤的失败文案
check('step1 text', st.view({fetch_status: 'failed', served_from: 'none', failed_step: 1}).message, '行业 PE 不可用 · 行业分类查询失败（第 1 步）');
check('step2 text', st.view({fetch_status: 'failed', served_from: 'none', failed_step: 2}).message, '行业 PE 不可用 · 行业板块匹配失败（第 2 步）');
check('step3 text', st.view({fetch_status: 'failed', served_from: 'none', failed_step: 3}).message, '行业 PE 不可用 · 行业 PE 获取失败（第 3 步）');

// 6. 静态参考
const stat = st.view({fetch_status: 'failed', served_from: 'static_map', is_static: true, failed_step: 2});
check('static kind', stat.kind, 'static');
check('static badge', stat.badge, '人工参考');
checkTrue('static 明确非实时', stat.message.indexOf('人工静态参考') >= 0 && stat.message.indexOf('非实时') >= 0);
check('static 没有抓取时间', stat.fetchedAt, null);

// 7. 不可用
const none = st.view({fetch_status: 'failed', served_from: 'none', pe: null});
check('none kind', none.kind, 'unavailable');
checkTrue('none 文案含不可用', none.message.indexOf('不可用') >= 0);

// 8. 纯缓存命中不得残留上一轮 step
const clean = st.view({fetch_status: 'not_attempted', served_from: 'memory', failed_step: 2, http_status: 500});
check('cache hit 不显示 step', clean.step, '');
checkTrue('cache hit 文案无"失败"', clean.message.indexOf('失败') < 0);

// 9. 状态缺失
check('missing status kind', st.view(null).kind, 'unknown');

// 10. 源码守卫：valuation.js 必须用模块，不能只靠 is_static
const valSrc = fs.readFileSync(VALUATION_JS, 'utf8');
checkTrue('valuation.js 调用 window.industryPeStatus', /industryPeStatus[\s\S]{0,40}\.view\(/.test(valSrc));
checkTrue('valuation.js 读取 industry_pe_status', valSrc.indexOf('industry_pe_status') >= 0);
checkTrue('valuation.js 显示旧缓存抓取时间', valSrc.indexOf('peAsofTxt') >= 0);

const baseSrc = fs.readFileSync(BASE_HTML, 'utf8');
checkTrue('base.html 引入 industry_pe_status.js', baseSrc.indexOf('/static/js/industry_pe_status.js') >= 0);

// 11. empty / failed × 三步 × 三种来源 的完整文案矩阵（r3）
const EMPTY_TXT = {1: '上游未返回行业分类', 2: '上游未匹配到行业板块', 3: '上游未返回行业 PE 数据'};
const FAILED_TXT = {1: '行业分类查询失败', 2: '行业板块匹配失败', 3: '行业 PE 获取失败'};

for (const step of [1, 2, 3]) {
    for (const fetch of ['empty', 'failed']) {
        for (const served of ['static_map', 'memory_fallback', 'file_fallback', 'none']) {
            const v = st.view({fetch_status: fetch, served_from: served, failed_step: step,
                               field: 'f127', http_status: 500,
                               is_static: served === 'static_map'});
            const label = `${fetch}/${served}/step${step}`;
            const want = (fetch === 'empty') ? EMPTY_TXT[step] : FAILED_TXT[step];
            checkTrue(`${label} 带上正确的步骤口径`, v.message.indexOf(want) >= 0);
            if (fetch === 'empty') {
                checkTrue(`${label} empty 不出现"失败"`,
                          !/失败/.test(v.message) && !/失败/.test(v.step));
            } else {
                checkTrue(`${label} failed 明确写失败`, /失败/.test(v.message));
            }
            if (served === 'static_map') {
                checkTrue(`${label} 静态参考带人工/非实时`,
                          v.message.indexOf('人工静态参考') >= 0 && v.message.indexOf('非实时') >= 0);
            }
            if (served === 'memory_fallback' || served === 'file_fallback') {
                checkTrue(`${label} 回退文案区分 empty/failed`,
                          fetch === 'empty' ? v.message.indexOf('未返回') >= 0
                                            : v.message.indexOf('刷新失败') >= 0);
                checkTrue(`${label} 回退是 degraded`, v.kind === 'degraded');
            }
            if (served === 'none') {
                checkTrue(`${label} 无值写不可用`, v.message.indexOf('不可用') >= 0);
            }
        }
    }
}

console.log(`\n[S3-5B] ${total - failed}/${total} PASS`);
process.exit(failed === 0 ? 0 : 1);
