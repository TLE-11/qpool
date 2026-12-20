'use strict';
// This page is loaded on entry, a period change or an explicit refresh.
// Keep long-range queries separate from the console's five-second poll.
const dashboard = (() => {
  let days = 1, version = 0;
  const fmt = n => n == null ? '—' : n.toLocaleString('zh-CN', {maximumFractionDigits: 1});
  const pct = (n, total) => total ? fmt(n * 100 / total) + '%' : '—';
  const heading = (title, note) => add(el('div', null, 'section-heading'),
    el('h2', title), el('span', note, 'hint'));
  const pair = (label, detail) => add(el('div'), el('div', label), el('small', detail));
  const metric = (title, value, note) => add(el('div', null, 'metric'),
    el('div', title), el('strong', value), el('small', note));
  const line = (label, value) => add(el('div', null, 'measure'), el('span', label), el('b', value));

  function identity(id, label) {
    if (!id) return pair('未识别账号', '缺少本地标识');
    const name = state.accounts.find(a => a.id === id)?.label || label || id;
    const note = accountNote(id);
    return pair(note || name, [note && name !== id && name, name !== id || note ? id : ''].filter(Boolean).join(' · '));
  }

  function tableRow(cells) {
    return add(el('tr'), ...cells.map(cell => add(el('td'), cell instanceof Node ? cell : el('span', cell))));
  }

  function table(labels, rows) {
    const node = el('table'), body = add(el('tbody'), ...rows.map(tableRow));
    const head = add(el('tr'), ...labels.map(label => el('th', label)));
    return add(el('div', null, 'panel table-wrap'), add(node, add(el('thead'), head), body));
  }

  function overview(t, d) {
    const grouped = t.regular + t.primary;
    const usage = d.reported ? fmt(d.input_tokens + d.output_tokens) : '—';
    const onlyLegacy = t.requests > 0 && t.legacy === t.requests;
    const top = add(el('div', null, 'panel metrics'),
      metric('路由任务', onlyLegacy ? '—' : fmt(t.tasks), fmt(t.requests) + ' 次执行请求，含续接和直通'),
      metric('常规组占比', pct(t.regular, grouped), fmt(t.regular) + ' / ' + fmt(grouped) + ' 个已分组任务'),
      metric('决策 Token', usage, fmt(d.reported) + ' / ' + fmt(d.count) + ' 次决策返回完整用量'),
      metric('付费 API 请求', onlyLegacy ? '—' : fmt(t.api_requests), '按已识别的执行账号统计，不代表扣费'));
    const info = add(el('div', null, 'analysis-panels'),
      add(el('section', null, 'panel'), el('h2', '实际选组'),
        line('常规组', fmt(t.regular) + ' 个任务'),
        line('主力组', fmt(t.primary) + ' 个任务'),
        line('其中，常规组转主力组', fmt(t.promoted) + ' 个任务'),
        line('指定或沿用原模型，另计', fmt(t.retained) + ' 个任务')),
      add(el('section', null, 'panel'), el('h2', '决策开销'),
        line('输入 / 输出 Token', fmt(d.input_tokens) + ' / ' + fmt(d.output_tokens)),
        line('平均等待 / 累计等待', d.timed ? fmt(d.duration_ms / d.timed) + ' ms / ' + fmt(d.duration_ms) + ' ms' : '—'),
        line('保守回退 / 路由决策', fmt(d.fallback) + ' / ' + fmt(d.count) + ' 次'),
        line('选用 API / 已识别账号的决策', d.identified ? fmt(d.api_selected) + ' / ' + fmt(d.identified) + ' 次' : '—')));
    return add(el('div'), top, info,
      el('p', '同一轮首次执行计一个任务。工具续接、重试、压缩、审批和原生直通只计请求。决策单独统计，排除页面测试。', 'hint'),
      t.legacy ? el('p', fmt(t.legacy) + ' 条旧请求缺少路由标记，未推断任务、选组或 API 身份。', 'coverage') : null);
  }

  function accountTable(report) {
    const accounts = [...report.accounts];
    for (const a of state.accounts) {
      if (!accounts.some(row => row.account_id === a.id))
        accounts.push({account_id:a.id, tasks:0, requests:0, api_requests:0, completed:0, reported:0});
    }
    if (!accounts.length) return empty('还没有账号用量', '接入账号并发起请求后，这里会显示每个账号的任务分布。');
    return table(['执行账号', '路由任务', '任务占比', '已完成 / 请求', '执行 Token', '付费 API'], accounts.map(a => {
      const bar = el('progress');
      bar.max = report.totals.tasks || 1;
      bar.value = a.tasks;
      bar.setAttribute('aria-label', '任务占比');
      const share = add(el('div', null, 'share'), bar, el('span', pct(a.tasks, report.totals.tasks)));
      const onlyLegacy = a.requests > 0 && a.legacy === a.requests;
      return [identity(a.account_id, a.account), onlyLegacy ? '—' : fmt(a.tasks), onlyLegacy ? '—' : share,
        fmt(a.completed) + ' / ' + fmt(a.requests),
        pair(fmt(a.tokens), fmt(a.reported) + ' 次有完整用量'), onlyLegacy ? '—' : fmt(a.api_requests)];
    }));
  }

  function resets(rows) {
    if (!rows.length) return empty('还没有已到重置时间的观测记录', '额度同步时会留下每个周期的最后一次观测。已有记录不会补算。');
    return table(['订阅账号', '额度窗口', '有效 / 已观测周期', '余量 ≥ 20%', '平均余量', '最近有效观测'], rows.map(r => {
      const window = ({five_hour:'5 小时', seven_day:'每周'})[r.window_key] || r.window_key;
      return [identity(r.account_id), pair(window, r.pool_id + (r.scope === '*' ? '' : ' · ' + r.scope)),
        fmt(r.sampled) + ' / ' + fmt(r.cycles),
        r.sampled ? badge(fmt(r.high_remaining) + ' / ' + fmt(r.sampled) + ' 次', r.high_remaining ? 'warn' : '') : '—',
        r.sampled ? fmt(r.avg_remaining) + '%' : '—',
        r.sampled ? pair(fmt(r.last_remaining) + '% · 重置前 ' + fmt(r.last_gap_minutes) + ' 分钟', date(r.last_reset) + ' 重置') : '未采到'];
    }));
  }

  function paidHistory(report, requestVersion) {
    if (!report.paid.length) return empty('这段时间没有记录到付费 API 执行', '决策模型单独统计。旧记录缺少账号类型时不推断。');
    const status = {running:'请求中', completed:'已完成', failed:'失败', interrupted:'结果未确认'};
    const rows = items => items.map(r => [
      pair(date(r.started), '会话 ' + r.session + ' · 请求 ' + r.id), identity(r.account_id, r.account),
      pair(r.actual_model || r.model, r.route),
      pair(r.account_policy || '未记录原因', r.decision), badge(status[r.status] || '未知', r.status === 'completed' ? 'good' : 'warn')]);
    const labels = ['请求时间', '执行账号', '模型 / 方案', '付费原因 / 选模依据', '状态'];
    const history = table(labels, rows(report.paid));
    let cursor = report.next_paid;
    const more = btn('加载更早的请求', async b => {
      await busy(b, async () => {
        const data = await api('/api/analytics?days=' + days + '&before=' + encodeURIComponent(cursor));
        if (requestVersion !== version) return;
        history.querySelector('tbody').append(...rows(data.paid).map(tableRow));
        cursor = data.next_paid;
        if (!cursor) b.remove();
      });
    }, 'secondary');
    return add(el('div', null, 'paid-history'), history, cursor ? more : null);
  }

  async function load(period = days) {
    const requestVersion = ++version;
    days = period;
    document.querySelectorAll('[data-days]').forEach(b => b.setAttribute('aria-pressed', String(Number(b.dataset.days) === days)));
    const content = $('analysis-content'), range = $('analysis-range');
    range.textContent = '正在读取本机记录…';
    content.replaceChildren();
    try {
      const report = await api('/api/analytics?days=' + days);
      if (requestVersion !== version) return;
      range.textContent = date(report.start) + ' 至 ' + date(report.end) + ' · 本机时间，点击“刷新状态”更新';
      content.replaceChildren(overview(report.totals, report.decisions),
        heading('账号分担', '执行 Token 只统计上游完整返回的用量，不含决策'), accountTable(report),
        heading('重置前的订阅余量', '取重置前一小时内最后一次有效观测'), resets(report.resets),
        el('p', '仅比较已经到达重置时间的周期。余量是采样值，可能在重置前继续变化。', 'hint'),
        heading('付费 API 请求', '按时间倒序，包含失败和未完成的尝试'), paidHistory(report, requestVersion));
    } catch (error) {
      if (requestVersion !== version) return;
      range.textContent = '未能读取用量分析';
      content.replaceChildren(empty('加载失败', error.message, btn('重新加载', () => load(), 'secondary')));
    }
  }
  return {load};
})();
