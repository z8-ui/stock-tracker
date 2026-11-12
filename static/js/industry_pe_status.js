// 行业 PE 请求级状态 → 页面文案（S3-5B 纯函数层）
// 依赖：无（可被 Node 直接加载测试；valuation.js 通过 window.industryPeStatus 调用）
//
// 为什么单独一层：PE 是一个数字，但"这个数字是哪来的"至少有五种情况——
// 本次从东财三步链拿到、命中本地缓存、刷新失败退回旧缓存、上游没有数据退回旧缓存、
// 动态彻底失败改用人工静态表。以前页面只看 industry_pe_is_static，
// 于是"旧缓存"和"本次实时"长得一模一样。
//
// 后端契约（data_service.get_industry_pe(trace=...)）：
//   {fetch_status, served_from, freshness, fetched_at, is_static, cache_rejected,
//    failed_step, field, http_status, error_type, reason, bk_code, industry, pe}
//   fetch_status: success | empty | failed | not_attempted
//   served_from:  network | memory | file | memory_fallback | file_fallback | static_map | none
//   freshness:    fresh | stale | unknown

(function (root) {
    'use strict';

    var STEP_TEXT = {
        1: '行业分类查询失败',
        2: '行业板块匹配失败',
        3: '行业 PE 获取失败'
    };

    function pick(status) {
        return (status && typeof status === 'object') ? status : {};
    }

    function stepSuffix(s) {
        // 只有"本次真的请求过上游并且失败"才允许出现步骤，纯缓存命中不能带上一轮的 step
        if (s.fetch_status !== 'failed' && s.fetch_status !== 'empty') return '';
        var n = Number(s.failed_step);
        if (!STEP_TEXT[n]) return '';
        var txt = STEP_TEXT[n] + '（第 ' + n + ' 步）';
        if (s.http_status) txt += ' · HTTP ' + s.http_status;
        else if (s.field) txt += ' · 字段 ' + s.field;
        return txt;
    }

    // 返回 {kind, tone, badge, message, degraded, step, fetchedAt}
    // kind 给测试和样式用；tone 决定颜色；message 是用户看到的那一句话。
    function view(status) {
        var s = pick(status);
        var fetch = s.fetch_status || '';
        var served = s.served_from || '';
        var degraded = (served === 'memory_fallback' || served === 'file_fallback');
        var step = stepSuffix(s);
        var fetchedAt = (typeof s.fetched_at === 'number' && s.fetched_at > 0) ? s.fetched_at : null;

        if (!fetch && !served) {
            return {
                kind: 'unknown', tone: 'muted', badge: '',
                message: '行业 PE 状态未知（接口未返回状态信息）',
                degraded: false, step: '', fetchedAt: null
            };
        }

        if (s.is_static || served === 'static_map') {
            return {
                kind: 'static', tone: 'warn', badge: '人工参考',
                message: '当前展示人工静态参考 PE，非实时' + (step ? '（' + step + '）' : ''),
                degraded: false, step: step, fetchedAt: null
            };
        }

        if (served === 'none') {
            return {
                kind: 'unavailable', tone: 'muted', badge: '不可用',
                message: '行业 PE 不可用' + (step ? ' · ' + step : ''),
                degraded: false, step: step, fetchedAt: null
            };
        }

        if (served === 'network') {
            // 只有真的这次打了上游且成功，才敢说"本次取得"
            if (fetch === 'success') {
                return {
                    kind: 'live', tone: 'ok', badge: '实时',
                    message: '本次取得东方财富行业 PE',
                    degraded: false, step: '', fetchedAt: fetchedAt
                };
            }
            return {
                kind: 'cache', tone: 'neutral', badge: '本地',
                message: '行业 PE 来自本地缓存',
                degraded: false, step: '', fetchedAt: fetchedAt
            };
        }

        if (degraded) {
            var msg = (fetch === 'empty')
                ? '本次未返回行业 PE，当前展示旧缓存'
                : '本次刷新失败，当前展示旧行业 PE';
            return {
                kind: 'degraded', tone: 'warn', badge: '旧数据',
                message: msg + (step ? '（' + step + '）' : ''),
                degraded: true, step: step, fetchedAt: fetchedAt
            };
        }

        if (served === 'memory' || served === 'file') {
            return {
                kind: 'cache', tone: 'neutral', badge: '本地',
                message: '行业 PE 来自本地缓存',
                degraded: false, step: '', fetchedAt: fetchedAt
            };
        }

        if (fetch === 'failed' || fetch === 'empty') {
            return {
                kind: 'failed', tone: 'err', badge: '失败',
                message: (step || (fetch === 'empty' ? '上游未返回行业 PE' : '行业 PE 获取失败')),
                degraded: false, step: step, fetchedAt: null
            };
        }

        return {
            kind: 'unknown', tone: 'muted', badge: '',
            message: '行业 PE 状态未知', degraded: false, step: '', fetchedAt: null
        };
    }

    root.industryPeStatus = { view: view, STEP_TEXT: STEP_TEXT };
})(typeof window !== 'undefined' ? window : this);
