"""单页壳：须知 / 答题 / 结果 三视图 + hash 路由 + 视图生命周期。

设计约束的落地位置：
- 视图根节点 #view 归本模块独占，元素用 h() 构建，不拼 innerHTML
- 每次切换先 dispose 上一视图的监听器与图表，避免重复绑定与残留 trace
- 状态不依赖内存：路由变化一律从 store 重建（刷新、前进后退都走同一条路）
- 异步对话框只认 close 事件收口，Esc 关闭也能正常返回
"""
from __future__ import annotations

import asyncio
import json
import time

import js
from pyodide.ffi import create_proxy, to_js

import charts
from charts import ChartError
import dom
import report as report_mod
from draft_store import DraftStore
from i18n import Catalog, pick_language
from item_parser import parse_items
from resources import fetch_json, fetch_text
from schema import ScaleSchemaError
from scoring import ScoringError, score_scale

SCALE_BASE = 'data/scales/'
VIEWS = ('notice', 'scale', 'result')


def spawn(coro):
    """事件回调里安全启动异步任务（JS 无法 await Python 协程）。"""
    return asyncio.ensure_future(coro)


def parse_hash(raw):
    """#/result/phq-9?lang=zh-TW → ('result','phq-9',{'lang':'zh-TW'})"""
    text = (raw or '').lstrip('#/').split('?')
    path = [seg for seg in text[0].split('/') if seg]
    params = {}
    if len(text) > 1:
        for pair in text[1].split('&'):
            if '=' in pair:
                key, value = pair.split('=', 1)
                params[key] = value
    view = path[0] if path and path[0] in VIEWS else None
    scale_id = path[1] if len(path) > 1 else None
    return view, scale_id, params


class Shell:
    def __init__(self):
        self.store = DraftStore()
        self.ui = None
        self.scales = []
        self.cache = {}
        self.bag = None
        self.chart_nodes = []
        self.view = None
        self.scale_id = None
        self.lang = 'zh-CN'
        self.current = None

    # ------------------------------------------------------------ 生命周期
    async def start(self):
        self.ui = Catalog.from_json_map(await fetch_json('locales/ui.json'))
        self.scales = await fetch_json(SCALE_BASE + 'index.json')
        js.window.addEventListener('hashchange', create_proxy(lambda *_: spawn(self.route())))
        dom.set_badge('ok', self.t('engine_ready'))
        await self.route()

    def t(self, key, **params):
        return self.ui.t(key, lang=self.lang, **params)

    def goto(self, view, scale_id, **params):
        query = '&'.join(f'{k}={v}' for k, v in params.items()) if params else ''
        js.window.location.hash = f'#/{view}/{scale_id}' + (f'?{query}' if query else '')

    async def route(self, *_):
        view, scale_id, params = parse_hash(js.window.location.hash)
        if not scale_id:
            self.goto(VIEWS[0] if view is None else 'notice', self.scales[0])
            return
        self.lang = pick_language(params.get('lang'))
        dom.doc().documentElement.lang = self.lang
        self.view, self.scale_id = view or 'notice', scale_id
        try:
            await self.render()
        except (ScaleSchemaError, ScoringError) as exc:
            self.render_error(str(exc))
        except Exception as exc:  # 不让单个视图异常把整个壳带崩
            self.render_error(f'{type(exc).__name__}: {exc}')

    async def render(self):
        """视图分发：根节点先解绑上一视图的监听器与图表，再按当前路由渲染。"""
        root = self.root()
        if self.view == 'scale':
            await self.view_scale(root)
        elif self.view == 'result':
            await self.view_result(root)
        else:
            await self.view_notice(root)

    def _unmount(self):
        if self.bag:
            self.bag.dispose()
        bridge = js.window.PSY
        for node in self.chart_nodes:
            try:
                bridge.chart.purge(node)
            except Exception:
                pass
        self.chart_nodes.clear()
        self.bag = dom.ListenerBag()

    def root(self):
        self._unmount()
        by_id = dom.by_id
        by_id('boot').hidden = True
        root = by_id('view')
        dom.clear(root)
        root.hidden = False
        return root

    def render_error(self, message):
        root = self.root()
        dom.set_badge('error', self.t('engine_failed'))
        dom.add(root, dom.h('div', cls='card', text=self.t('load_failed')),
                dom.h('p', cls='hint', text=message),
                dom.h('a', cls='btn btn-ghost', attrs={'href': 'index.html'}, text=self.t('btn_back_home')))

    # ------------------------------------------------------------ 数据装载
    async def load_scale(self, scale_id, lang):
        key = (scale_id, lang)
        if key not in self.cache:
            folder = f'{SCALE_BASE}{scale_id}/'
            scale = await fetch_json(folder + 'scale.json')
            files = scale.get('items', {}).get('files', {})
            csv_name = files.get(lang) or files.get('zh-CN')
            if not csv_name:
                raise ScaleSchemaError(f'{scale_id} 缺少 {lang} 题目文件')
            items = parse_items(await fetch_text(folder + csv_name))
            self.cache[key] = (scale, items)
        return self.cache[key]

    def localized(self, field):
        return field[self.lang] if isinstance(field, dict) else field

    # ------------------------------------------------------------ 须知视图
    async def view_notice(self, root):
        scale, items = await self.load_scale(self.scale_id, self.lang)
        card = dom.h('div', cls='card stack')
        dom.add(card,
                dom.h('h2', text=self.localized(scale['title'])),
                dom.h('p', cls='scale-desc', text=self.localized(scale['description'])),
                dom.h('h2', text=self.t('notice_title')),
                dom.h('p', text=self.localized(scale['instruction'])),
                dom.h('p', cls='hint', text=self.t('notice_privacy')),
                dom.h('p', cls='hint', text=f"{len(items)} {self.t('result_items')} · "
                                            f"{scale.get('meta', {}).get('author', '')} "
                                            f"{scale.get('meta', {}).get('year', '')}"))
        start = dom.h('button', cls='btn btn-primary btn-full', text=self.t('btn_start'), el_id='btn-start')
        self.bag.on(start, 'click', lambda *_: spawn(self.begin()))
        dom.add(card, start)
        dom.add(root, card)

    async def begin(self):
        await self.store.clear_draft(self.scale_id)
        await self.store.save_draft({
            'scaleId': self.scale_id, 'lang': self.lang,
            'answers': {}, 'currentIndex': 0, 'timestamp': int(time.time() * 1000),
        })
        self.goto('scale', self.scale_id, lang=self.lang)

    # ------------------------------------------------------------ 答题视图
    async def view_scale(self, root):
        scale, items = await self.load_scale(self.scale_id, self.lang)
        draft = await self.store.load_draft(self.scale_id)
        if not draft:
            self.goto('notice', self.scale_id, lang=self.lang)
            return
        draft.setdefault('answers', {})
        index = min(int(draft.get('currentIndex') or 0), len(items) - 1)
        self.current = {'scale': scale, 'items': items, 'draft': draft, 'index': index}
        self._focus_index = self._initial_focus_index()
        self._keyboard_active = False

        head = dom.h('div', cls='card stack')
        progress = dom.h('div', cls='progress')
        fill = dom.h('div', cls='progress-fill', el_id='progress-fill')
        dom.add(progress, fill)
        q_index = dom.h('p', cls='q-index', el_id='q-index')
        q_text = dom.h('p', cls='q-text', el_id='q-text')
        options = dom.h('div', cls='option-list', el_id='option-list')
        kb_hint = dom.h('p', cls='keyboard-hint', text=self.t('keyboard_hint'), el_id='keyboard-hint')
        sheet = dom.h('aside', cls='answer-sheet collapsed', el_id='answer-sheet')
        sheet_toggle = dom.h('button', cls='answer-sheet-toggle', el_id='answer-sheet-toggle',
                             text='▶', attrs={'type': 'button', 'aria-expanded': 'false',
                                              'title': self.t('answer_sheet')})
        sheet_body = dom.h('div', cls='answer-sheet-body')
        sheet_header = dom.h('div', cls='answer-sheet-header', text=self.t('answer_sheet'))
        sheet_grid = dom.h('div', cls='answer-sheet-grid', el_id='answer-sheet-grid')
        legend = dom.h('div', cls='answer-sheet-legend')
        for cls, key in (('legend-answered', 'legend_answered'),
                         ('legend-current', 'legend_current'),
                         ('legend-empty', 'legend_empty')):
            dom.add(legend, dom.h('span', cls=cls, text=self.t(key)))
        dom.add(sheet_body, sheet_header, sheet_grid, legend)
        dom.add(sheet, sheet_toggle, sheet_body)
        nav = dom.h('div', cls='btn-row')
        prev = dom.h('button', cls='btn btn-ghost', el_id='btn-prev', text=self.t('btn_prev'))
        nxt = dom.h('button', cls='btn btn-primary', el_id='btn-next', text=self.t('btn_next'))
        dom.add(nav, prev, nxt)
        dom.add(head, q_index, progress, q_text, options, kb_hint, nav)
        dom.add(root, head, sheet)

        self.bag.on(prev, 'click', lambda *_: spawn(self.move(-1)))
        self.bag.on(nxt, 'click', lambda *_: spawn(self.advance()))
        self.bag.on(sheet_toggle, 'click', lambda *_: self.toggle_sheet())
        self.bag.on(dom.doc(), 'keydown', lambda ev: self._on_key(ev))

        self.render_question()

    def render_question(self):
        state = self.current
        items, draft = state['items'], state['draft']
        idx = state['index']
        item = items[idx]
        selected = draft['answers'].get(str(item.q_id))

        dom.by_id('q-index').textContent = self.t('question_progress', current=idx + 1, total=len(items))
        dom.by_id('q-text').textContent = item.text
        dom.by_id('progress-fill').style.width = f'{int((idx + 1) / len(items) * 100)}%'

        list_node = dom.clear(dom.by_id('option-list'))
        letters = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ'
        for i, opt in enumerate(item.options):
            is_selected = selected == opt.value
            is_focused = self._keyboard_active and i == self._focus_index
            row = dom.h('label', cls='option-item'
                        + (' selected' if is_selected else '')
                        + (' focused' if is_focused else ''))
            label = dom.h('span', cls='option-label')
            shortcut = dom.h('span', cls='option-shortcut', text=f'[{letters[i]}]')
            mark = dom.h('span', text=opt.text)
            dom.add(label, shortcut, mark)
            dom.add(row, dom.h('input', attrs={'type': 'radio', 'name': f'q_{item.q_id}'}), label)
            if is_selected:
                row.querySelector('input').checked = True
            self.bag.on(row, 'click', lambda _ev, value=opt.value, qid=item.q_id: self._on_option_click(qid, value))
            dom.add(list_node, row)

        sheet_node = dom.clear(dom.by_id('answer-sheet-grid'))
        # 前沿 = 首个未作答题；已在题为虚线、刚做完为粉色、已过去为绿色、前沿下一题为灰色虚线
        frontier = next((p for p, it in enumerate(items) if str(it.q_id) not in draft['answers']), len(items))
        for pos, each in enumerate(items):
            answered = str(each.q_id) in draft['answers']
            is_current = pos == idx
            is_next = pos == frontier and not is_current
            cls = 'answer-sheet-item'
            if is_current and answered:
                cls += ' current answered'
            elif is_current:
                cls += ' current'
            elif answered:
                cls += ' answered'
            elif is_next:
                cls += ' next'
            cell = dom.h('div', cls=cls, text=str(pos + 1))
            if answered or is_next:
                self.bag.on(cell, 'click', lambda _ev, target=pos: spawn(self.jump(target)))
            dom.add(sheet_node, cell)

        last = idx == len(items) - 1
        dom.by_id('btn-next').textContent = self.t('btn_submit') if last else self.t('btn_next')
        dom.by_id('btn-next').disabled = selected is None
        dom.by_id('btn-prev').disabled = idx == 0

        self._focus_index = max(0, min(self._focus_index, len(items) - 1))

    def _initial_focus_index(self):
        """已选中的选项优先，否则回到第一个。"""
        if not self.current:
            return 0
        selected = self.current['draft']['answers'].get(str(self.current['items'][self.current['index']].q_id))
        if selected is not None:
            item = self.current['items'][self.current['index']]
            for i, opt in enumerate(item.options):
                if opt.value == selected:
                    return i
        return 0

    def _on_key(self, event):
        """键盘事件分发：只处理答题视图的按键。"""
        if self.view != 'scale' or not self.current:
            return
        key = event.key
        item = self.current['items'][self.current['index']]
        n_opts = len(item.options)

        if key == 'ArrowUp':
            event.preventDefault()
            self._keyboard_active = True
            self._focus_index = (self._focus_index - 1) % n_opts
            self.render_question()
        elif key == 'ArrowDown':
            event.preventDefault()
            self._keyboard_active = True
            self._focus_index = (self._focus_index + 1) % n_opts
            self.render_question()
        elif key == 'Enter':
            event.preventDefault()
            spawn(self._enter_select_and_advance())
        elif key == 'ArrowLeft':
            event.preventDefault()
            spawn(self.move(-1))
        elif key == 'ArrowRight':
            event.preventDefault()
            spawn(self.move(1))
        elif key.lower() in 'abcdefghijklmnopqrstuvwxyz':
            idx = ord(key.lower()) - ord('a')
            if 0 <= idx < n_opts:
                event.preventDefault()
                spawn(self._select_by_letter(idx))

    async def _select_by_letter(self, idx):
        """按字母选中选项并自动跳下一题。"""
        state = self.current
        item = state['items'][state['index']]
        opt = item.options[idx]
        await self.pick(item.q_id, opt.value)
        self.render_question()
        await asyncio.sleep(0.15)
        if state['index'] < len(state['items']) - 1:
            await self.move(1)
        self._focus_index = 0

    def _on_option_click(self, qid, value):
        """鼠标点击选项：清除键盘焦点状态并选中。"""
        self._keyboard_active = False
        spawn(self.pick(qid, value))

    async def _enter_select_and_advance(self):
        """回车键：选中当前聚焦选项（若未选），然后下一题/提交。"""
        state = self.current
        item = state['items'][state['index']]
        draft = state['draft']
        qid_str = str(item.q_id)
        if qid_str not in draft['answers']:
            opt = item.options[self._focus_index]
            await self.pick(item.q_id, opt.value)
            self.render_question()
            await asyncio.sleep(0.15)
        await self.advance()

    def toggle_sheet(self):
        sheet = dom.by_id('answer-sheet')
        toggle = dom.by_id('answer-sheet-toggle')
        sheet.classList.toggle('collapsed')
        now_collapsed = sheet.classList.contains('collapsed')
        toggle.textContent = '▶' if now_collapsed else '◀'
        toggle.setAttribute('aria-expanded', 'false' if now_collapsed else 'true')

    async def pick(self, qid, value):
        state = self.current
        state['draft']['answers'][str(qid)] = value
        state['draft']['timestamp'] = int(time.time() * 1000)
        await self.store.save_draft(state['draft'])
        self.render_question()

    async def move(self, delta):
        state = self.current
        target = max(0, min(state['index'] + delta, len(state['items']) - 1))
        await self.jump(target)

    async def jump(self, target):
        state = self.current
        state['index'] = int(target)
        state['draft']['currentIndex'] = state['index']
        await self.store.save_draft(state['draft'])   # psyScale 从没写回这个字段，恢复时永远回到第 1 题
        self.render_question()

    async def advance(self):
        state = self.current
        if state['index'] < len(state['items']) - 1:
            await self.move(1)
            return
        missing = [it.q_id for it in state['items'] if str(it.q_id) not in state['draft']['answers']]
        if missing:
            answer = await js.window.PSY.askConfirm(
                self.t('error_unanswered', n=len(missing), qids='、'.join(str(q) for q in missing)),
                self.t('btn_next'), self.t('btn_back_home'))
            if answer == 'yes':
                await self.jump(state['items'].index(next(it for it in state['items'] if it.q_id == missing[0])))
            return
        await self.submit()

    async def submit(self):
        state = self.current
        scale, items, answers = state['scale'], state['items'], state['draft']['answers']
        try:
            typed = {int(k): v for k, v in answers.items()}
            result = score_scale(scale, items, typed, language=self.lang)
        except (ScaleSchemaError, ScoringError) as exc:
            self.render_error(str(exc))
            return
        payload = result.json()
        payload['scaleTitle'] = self.localized(scale['title'])
        await self.store.save_result(self.scale_id, payload)
        await self.store.clear_draft(self.scale_id)
        self.goto('result', self.scale_id, lang=self.lang)

    # ------------------------------------------------------------ 结果视图
    async def view_result(self, root):
        payload = await self.store.load_result(self.scale_id)
        if not payload:
            card = dom.h('div', cls='card stack')
            dom.add(card, dom.h('p', text=self.t('empty_result')),
                    dom.h('a', cls='btn btn-primary',
                          attrs={'href': f'#notice/{self.scale_id}?lang={self.lang}'},
                          text=self.t('btn_start')))
            dom.add(root, card)
            return

        scale, items = await self.load_scale(payload['scaleId'], payload['language'])
        self.lang = payload['language']
        color = payload['color']

        card = dom.h('div', cls='card stack')
        score = dom.h('div', cls='score-big', text=str(payload['report_score']))
        score.style.color = color
        pill = dom.h('span', cls='level-pill', text=payload['level'])
        pill.style.background = color
        meta = dom.h('div', cls='meta-grid')
        for label, value in ((self.t('result_score'), payload['raw_total']),
                             (self.t('result_items'), payload['item_count']),
                             (self.t('result_mean'), payload['mean'])):
            block = dom.h('div')
            dom.add(block, dom.h('b', text=str(value)), dom.h('span', text=label))
            dom.add(meta, block)
        if payload.get('raw_factor', payload) and scale['scoring']['transform']['raw_factor'] != 1:
            pass  # 预留：报告分与粗分不同时并列展示
        dom.add(card,
                dom.h('h2', text=payload['scaleTitle']),
                dom.h('p', cls='q-index', text=self.t('result_score')),
                score, pill, meta,
                dom.h('h2', text=self.t('result_advice')),
                dom.h('p', cls='advice', text=payload['advice']))
        for flag in payload.get('flags', []):
            dom.add(card, dom.h('p', cls='flag-box', text=self.t('flag_' + flag)))
        dom.add(root, card)

        # 先渲染按钮和操作区（不依赖 Plotly），让用户可以先看到下载按钮
        self.render_actions(root, scale, items, payload)
        # 图表异步渲染（不阻塞按钮显示）
        spawn(self.render_charts(root, scale, items, payload))

    async def render_charts(self, root, scale, items, payload):
        holder = dom.h('div', cls='card stack')
        
        # 多维度量表渲染雷达图 + 因子明细表
        if scale['scoring']['method'] == 'dimension_sum':
            dom.add(holder, dom.h('h2', text=self.t('chart_radar_title')))
            radar_node = dom.h('div', cls='chart-holder', el_id='chart-radar')
            radar_loading = dom.h('div', cls='chart-loading')
            dom.add(radar_loading, dom.h('div', cls='spinner'),
                    dom.h('p', cls='hint', text=self.t('chart_loading')))
            dom.add(radar_node, radar_loading)
            dom.add(holder, radar_node)
            self.chart_nodes.append(radar_node)
            
            # 因子明细表
            dom.add(holder, dom.h('h2', text=self.t('chart_factor_title')))
            table = dom.h('table', cls='factor-table')
            thead = dom.h('thead')
            header_row = dom.h('tr')
            for col in [self.t('factor_name'), self.t('factor_score'), self.t('factor_level')]:
                dom.add(header_row, dom.h('th', text=col))
            dom.add(thead, header_row)
            dom.add(table, thead)
            
            tbody = dom.h('tbody')
            for dim in payload.get('dimensions', []):
                row = dom.h('tr')
                dom.add(row, dom.h('td', text=dim['name']))
                dom.add(row, dom.h('td', text=str(dim['mean'])))
                level_cell = dom.h('td', text=dim['level'])
                level_cell.style.color = dim['color']
                dom.add(row, level_cell)
                dom.add(tbody, row)
            dom.add(table, tbody)
            dom.add(holder, table)
            
            try:
                await self.ensure_plotly_python()
                # 构造雷达图数据
                factors = scale.get('factors', [])
                labels = [f['name'][self.lang] for f in factors if f.get('inRadar', True)]
                values = []
                levels = []
                for f in factors:
                    if not f.get('inRadar', True):
                        continue
                    dim = next((d for d in payload['dimensions'] if d['code'] == f['code']), None)
                    if dim:
                        values.append(dim['mean'])
                        levels.append(dim['level'])
                
                fig_radar = charts.radar_figure(
                    labels=labels,
                    values=values,
                    levels=levels,
                    min_value=1.0,
                    max_value=5.0,
                    threshold=2.0,
                    title=self.t('chart_radar_title'),
                )
                dom.clear(radar_node)
                await js.window.PSY.chart.render(radar_node, to_js(json.loads(figures_to_json(fig_radar)),
                                                                   dict_converter=js.Object.fromEntries))
            except Exception as exc:
                dom.clear(radar_node)
                dom.set_badge('warn', self.t('chart_fallback_note'))
                dom.add(holder, dom.h('p', cls='hint', text=f'{type(exc).__name__}: {exc}'))
        
        else:
            # 单维度量表：档位条常显，逐题得分折叠成「小题分」
            band_node = dom.h('div', cls='chart-holder', el_id='chart-band')

            fold = dom.h('div', cls='collapse')
            fold_head = dom.h('button', cls='collapse-toggle', el_id='item-chart-toggle',
                              text='▶ ' + self.t('chart_item_collapse_title'),
                              attrs={'type': 'button', 'aria-expanded': 'false'})
            fold_body = dom.h('div', cls='collapse-body', el_id='item-chart-body', hidden=True)
            item_node = dom.h('div', cls='chart-holder', el_id='chart-items')
            dom.add(fold_body, item_node)
            dom.add(fold, fold_head, fold_body)
            self.bag.on(fold_head, 'click',
                        lambda *_e, s=scale, i=items, p=payload: self.toggle_item_chart(s, i, p))
            dom.add(holder, band_node, fold)
            self.chart_nodes.extend([band_node, item_node])
            self._item_chart_rendered = False

            # 档位条先渲染（常显）
            try:
                await self.ensure_plotly_python()
                fig_band = charts.band_position_figure(self.rehydrate(scale, items, payload), scale, t=self.ui.t)
                await js.window.PSY.chart.render(band_node, to_js(json.loads(figures_to_json(fig_band)),
                                                                  dict_converter=js.Object.fromEntries))
            except Exception as exc:
                dom.set_badge('warn', self.t('chart_fallback_note'))
                dom.add(holder, dom.h('p', cls='hint', text=f'{type(exc).__name__}: {exc}'))
        
        dom.add(root, holder)

    def rehydrate(self, scale, items, payload):
        """从存储结果重建 ScoreResult，供图表层使用（不再重复计分）。"""
        from scoring import ScoreResult

        band = scale['bands'][payload['band_index']]
        return ScoreResult(
            scale_id=payload['scaleId'], method=payload['method'], language=payload['language'],
            raw_total=payload['raw_total'], report_score=payload['report_score'], mean=payload['mean'],
            band_index=payload['band_index'], band=band, item_count=payload['item_count'],
            answers=payload['answers'], flags=payload.get('flags', []),
            dimensions=payload.get('dimensions', []), extra=payload.get('extra', {}),
        )

    def toggle_item_chart(self, scale, items, payload):
        body = dom.by_id('item-chart-body')
        head = dom.by_id('item-chart-toggle')
        expanding = body.hidden
        body.hidden = not body.hidden
        head.setAttribute('aria-expanded', 'true' if expanding else 'false')
        head.textContent = ('▼ ' if expanding else '▶ ') + self.t('chart_item_collapse_title')
        if expanding and not self._item_chart_rendered:
            spawn(self.render_item_chart(scale, items, payload))

    async def render_item_chart(self, scale, items, payload):
        item_node = dom.by_id('chart-items')
        try:
            await self.ensure_plotly_python()
            fig_items = charts.item_bar_figure(self.rehydrate(scale, items, payload), items, t=self.ui.t,
                                               lang_labels={'answered': self.t('chart_item_answered')})
            await js.window.PSY.chart.render(item_node, to_js(json.loads(figures_to_json(fig_items)),
                                                              dict_converter=js.Object.fromEntries))
        except Exception as exc:
            dom.set_badge('warn', self.t('chart_fallback_note'))
            self.render_bar_fallback(item_node, items, payload)
            dom.add(item_node, dom.h('p', cls='hint', text=f'{type(exc).__name__}: {exc}'))
        self._item_chart_rendered = True

    def render_bar_fallback(self, target, items, payload):
        grid = dom.h('div', cls='chart-fallback')
        cap = max(max(o.value for o in it.options) for it in items)
        for item, value in zip(items, payload['answers']):
            row = dom.h('div', cls='bar')
            track = dom.h('div', cls='bar-track')
            fill = dom.h('div', cls='bar-fill')
            fill.style.width = f'{float(value) / cap * 100}%'
            dom.add(track, fill)
            dom.add(row, dom.h('span', text=f'Q{item.q_id}'), track, dom.h('span', text=str(value)))
            dom.add(grid, row)
        dom.add(target, grid)

    def render_actions(self, root, scale, items, payload):
        bar = dom.h('div', cls='card stack')
        dom.add(bar, dom.h('h2', text=self.t('download_menu')))
        row = dom.h('div', cls='btn-row')
        result_obj = self.rehydrate(scale, items, payload)
        for label, kind in ((self.t('download_report'), 'std'),
                            (self.t('download_report_detail'), 'detail'),
                            (self.t('download_csv'), 'csv')):
            button = dom.h('button', cls='btn btn-ghost', text=label)
            self.bag.on(button, 'click', lambda *_ , kind=kind: self.download(kind, scale, items, result_obj, payload))
            dom.add(row, button)

        # Toy 环境：增加分享结果按钮（错误隔离：Toy 相关代码不影响正常流程）
        try:
            if hasattr(js.window, 'toy'):
                share_btn = dom.h('button', cls='btn btn-primary', text='📤 分享结果图')
                self.bag.on(share_btn, 'click', lambda *_: self.share_result(result_obj))
                dom.add(row, share_btn)
        except Exception:
            pass  # Toy 检测失败不阻塞正常渲染

        retry = dom.h('button', cls='btn btn-primary', text=self.t('btn_retry'))
        self.bag.on(retry, 'click', lambda *_: spawn(self.begin()))
        dom.add(bar, row, retry, dom.h('p', cls='hint', text=self.t('disclaimer')))
        dom.add(root, bar)

    def share_result(self, result_obj):
        """在 Toy 环境分享结果图，错误隔离不影响主流程"""
        try:
            if not hasattr(js.window, 'toy'):
                return
        except Exception:
            return

        import asyncio

        async def _do_share():
            try:
                await asyncio.sleep(0.5)
                chart_node = js.document.querySelector('.chart-holder svg')
                if not chart_node:
                    return
                js_code = """
                (function() {
                    var svg = document.querySelector('.chart-holder svg');
                    if (!svg) return null;
                    var svgData = new XMLSerializer().serializeToString(svg);
                    var canvas = document.createElement('canvas');
                    var ctx = canvas.getContext('2d');
                    var img = new Image();
                    img.onload = function() {
                        canvas.width = img.width * 2;
                        canvas.height = img.height * 2;
                        ctx.drawImage(img, 0, 0);
                        window._toyShareData = canvas.toDataURL('image/png');
                    };
                    img.src = 'data:image/svg+xml;base64,' + btoa(unescape(encodeURIComponent(svgData)));
                })();
                """
                js.window.eval(js_code)
                await asyncio.sleep(0.3)
                base64_data = getattr(js.window, '_toyShareData', None)
                if base64_data and hasattr(js.window.toy, 'sharePicture'):
                    await js.window.toy.sharePicture({"base64Data": base64_data})
            except Exception:
                pass  # 分享失败不弹窗

        asyncio.ensure_future(_do_share())

    def download(self, kind, scale, items, result_obj, payload):
        bridge = js.window.PSY
        day = time.strftime('%Y-%m-%d')
        if kind == 'csv':
            text = report_mod.detail_csv(result_obj, items, headers=self.t('csv_headers').split(','), generated=day)
            bridge.download(f"{payload['scaleId']}-detail-{day}.csv", 'text/csv;charset=utf-8', '\ufeff' + text)
        elif kind == 'detail':
            bridge.download(f"{payload['scaleId']}-report-detail-{day}.json", 'application/json',
                            report_mod.report_json(result_obj, with_answers=True, generated=day))
        else:
            bridge.download(f"{payload['scaleId']}-report-{day}.json", 'application/json',
                            report_mod.report_json(result_obj, generated=day))

    # ------------------------------------------------------------ Plotly 惰性准备
    _plotly_ready = False

    async def ensure_plotly_python(self):
        if Shell._plotly_ready:
            return
        import pyodide_js

        try:
            import asyncio
            # 移动端网络可能较慢，给 micropip 安装设置超时
            async def _install():
                await pyodide_js.loadPackage(to_js(['micropip']))
                import micropip
                await micropip.install('plotly')

            await asyncio.wait_for(_install(), timeout=60.0)
            Shell._plotly_ready = True
        except asyncio.TimeoutError:
            raise ChartError('Plotly 安装超时，请检查网络连接')
        except Exception as exc:
            raise ChartError(f'Plotly 安装失败：{exc}')


def figures_to_json(fig):
    return charts.figure_to_json(fig)
