# 移动端图表与按钮不显示问题排查报告

**日期**：2026-12-04
**影响范围**：结果页（`app.html#/result/*`）的图表和下载按钮
**严重等级**：高（移动端完全不可用）

---

## 现象

在手机浏览器（或桌面浏览器窄视口 ≤480px）下完成答题后，结果页只显示分数、等级和建议文案，**图表区域和下载按钮全部不显示**。页面看起来正常但按钮点击无反应。

桌面浏览器正常宽度下无此问题。

---

## 架构回顾

```
┌───────────────────────────── pypsyScale 浏览器端架构 ─────────────────────────────┐
│                                                                                   │
│  index.html ──(用户点击)──→ app.html                                              │
│  (静态秒开)                   │                                                    │
│                               ├─ PyScript 加载 py/main.py                         │
│                               │   └─ bootstrap: 10 个 .py 模块 → /psy/sys.path    │
│                               │                                                   │
│                               ├─ js/shim.js ──→ window.PSY                        │
│                               │   ├─ store: IndexedDB 包装                         │
│                               │   ├─ chart: Plotly 加载 + 渲染                     │
│                               │   ├─ download: Blob 下载                           │
│                               │   └─ askConfirm: dialog 收口                       │
│                               │                                                   │
│                               └─ py/shell.py ──→ Shell 状态机                      │
│                                   ├─ view_notice  (须知)                           │
│                                   ├─ view_scale   (答题)                           │
│                                   └─ view_result  (结果) ← 问题出在这里            │
│                                       ├─ render_charts()   ← 阻塞点               │
│                                       └─ render_actions()  ← 不显示               │
└───────────────────────────────────────────────────────────────────────────────────┘
```

```
view_result 执行链路（修复前）：

  view_result(root)
    │
    ├─ 1. 从 IndexedDB 加载结果 payload
    │
    ├─ 2. 构建分数卡片 DOM（分数、等级、建议）
    │
    ├─ 3. await render_charts(root, ...)  ← ─ ─ ─ ─ ─ ─ ┐
    │      │                                              │
    │      ├─ 创建 chart-holder 容器                      │
    │      ├─ await ensure_plotly_python()                │
    │      │    ├─ await pyodide_js.loadPackage(micropip) │
    │      │    └─ await micropip.install('plotly') ← ─ ─ ┤ ← 可能永远阻塞
    │      │                                              │
    │      └─ Plotly.react(container, figure) ← ─ ─ ─ ─ ─┤ ← 容器尺寸可能为 0
    │                                                     │
    └─ 4. render_actions(root, ...)  ← ─ ─ ─ ─ ─ ─ ─ ─ ─┘ ← 永远不执行
         └─ 下载按钮 (JSON/CSV)
         └─ 重新答题按钮
```

---

## 根因分析

这是一个**布局时序 bug**，触发条件是窄视口（≤480px），与设备类型无关。

### 触发路径

```
窄视口（≤480px）下的布局计算链：

  #view.hidden = false
       │
       ▼
  浏览器重新布局 ──→ 触发 @media (max-width: 480px)
       │                  │
       │                  ├─ .answer-sheet { display: none; }
       │                  │      ↓ 重新计算布局
       │                  │
       │                  └─ .stack > * + * { margin-top: 14px; }
       │                         ↓ flex 间距计算
       │
       ▼  （布局还在计算中...）
  Plotly.react(chart_holder, ...)
       │
       ├─ offsetWidth = 0  （容器还没获得尺寸）
       └─ 渲染出 0×0 的 SVG → "什么都没有"
```

### 为什么桌面浏览器正常宽度下没问题？

```
宽视口（>480px）                    窄视口（≤480px）
─────────────────                  ─────────────────
#view.hidden = false               #view.hidden = false
      │                                  │
      ▼                                  ▼
  布局计算简单                       触发 @media 查询
  （无额外规则）                          │
      │                                  ▼
      ▼                              额外布局计算
offsetWidth = 800+                 （answer-sheet 隐藏 +
      │                             flex 重算 + 边距调整）
      ▼                                  │
Plotly 正常渲染                          ▼ （有延迟）
                                   offsetWidth 可能 = 0
                                         │
                                         ▼
                                   Plotly 渲染失败
```

### 两层问题叠加

```
┌─ 问题 1：micropip.install('plotly') 阻塞 ──────────────────┐
│                                                             │
│  网络正常 (桌面)         网络较慢 (移动端)                   │
│  ┌──────────────┐       ┌──────────────────────────────┐   │
│  │ loadPackage  │       │ loadPackage                  │   │
│  │ install ──┐  │       │ install ──────┐              │   │
│  │           ↓  │       │               ↓              │   │
│  │        3-5s ✅│       │            30s+ ⏳ → 可能永远  │   │
│  └──────────────┘       └──────────────────────────────┘   │
│                                                             │
│  结果：render_charts 卡住 → render_actions 不执行           │
└─────────────────────────────────────────────────────────────┘

┌─ 问题 2：Plotly 渲染时容器尺寸为 0 ─────────────────────────┐
│                                                             │
│  修复前：                                                   │
│  ┌─────────────────────────────────────────────────────┐   │
│  │ Plotly.react(node, data, layout, {responsive:true}) │   │
│  │   → 读取 node.offsetWidth → 可能为 0                │   │
│  │   → 渲染 0×0 SVG → 看不见                           │   │
│  │   → responsive:true 只在 resize 时重试 → 不会自动修  │   │
│  └─────────────────────────────────────────────────────┘   │
│                                                             │
│  修复后：                                                   │
│  ┌─────────────────────────────────────────────────────┐   │
│  │ if (!node.offsetWidth) {                            │   │
│  │   node.style.minHeight = '200px'                    │   │
│  │   await nextAnimationFrame()                        │   │
│  │ }                                                   │   │
│  │ Plotly.react(...) → 有尺寸 → 正常渲染               │   │
│  └─────────────────────────────────────────────────────┘   │
└─────────────────────────────────────────────────────────────┘
```

---

## 修复方案

### 1. 解耦按钮和图表渲染（py/shell.py）

```
修复前（顺序执行，图表阻塞按钮）：          修复后（按钮优先，图表异步）：
─────────────────────────────────          ─────────────────────────
                                          
  await render_charts()                     render_actions()      ← 先渲染按钮
  render_actions()                          spawn(render_charts()) ← 图表后台加载
                                               │
  用户看到：                                 用户看到：
  ┌─────────────┐                           ┌─────────────┐
  │ 分数卡片    │                           │ 分数卡片    │
  │ (只有这些)  │                           │             │
  │             │                           │ 下载按钮 ✅  │  ← 立即可见
  │             │                           │ 重新答题 ✅  │
  │ [空白]      │                           │             │
  └─────────────┘                           │ [加载中⏳]  │  ← 后台渲染
                                            └─────────────┘
```

### 2. 安装超时保护（py/shell.py）

```
修复前：                              修复后：
────────                              ────────

  async def ensure_plotly_python():     async def ensure_plotly_python():
    await loadPackage(micropip)           try:
    await micropip.install('plotly')        await asyncio.wait_for(
    _plotly_ready = True                      _install(), timeout=60.0
                                            )
  问题：                                    _plotly_ready = True
  - 可能永远阻塞                          except TimeoutError:
- 没有错误反馈                              raise ChartError('超时')
                                          except Exception as exc:
                                            raise ChartError(f'失败: {exc}')
                                          
                                          结果：最多等 60 秒，超时抛异常
```

### 3. 容器尺寸预检查（js/shim.js）

```
修复前：                              修复后：
────────                              ────────

  Plotly.react(node, data, layout, {    if (!node.offsetWidth) {
    responsive: true,                     node.style.minHeight = '200px'
    displayModeBar: false,                node.style.width = '100%'
  });                                     await nextAnimationFrame()
                                        }
                                        Plotly.react(node, data, layout, {
                                          responsive: true,
                                          displayModeBar: false,
                                        });
                                        
  问题：                                结果：
  - 容器为 0 时渲染 0×0 SVG             - 确保有尺寸再渲染
  - responsive 不自动重试               - 等待浏览器完成布局计算
```

### 4. 图表容器最小尺寸（css/style.css）

```css
/* 修复前 */
.chart-holder { min-height: 60px; margin-top: 10px; }

/* 修复后 */
.chart-holder {
  min-height: 200px;        /* 60px → 200px，确保有空间 */
  margin-top: 10px;
  width: 100%;              /* 新增：强制全宽 */
  position: relative;       /* 新增：建立定位上下文 */
}
.chart-holder .js-plotly-plot,
.chart-holder .plotly {
  width: 100% !important;   /* 新增：Plotly 容器强制全宽 */
  height: 100% !important;
}
.chart-holder svg.main-svg {
  width: 100% !important;   /* 新增：SVG 强制全宽 */
}
```

---

## 修复后完整执行链路

```
view_result(root)
  │
  ├─ 1. 从 IndexedDB 加载结果 payload
  │
  ├─ 2. 构建分数卡片 DOM（分数、等级、建议）
  │
  ├─ 3. render_actions(root, ...)  ← 立即执行，不等待
  │    ├─ 创建下载按钮容器
  │    ├─ 绑定「下载报告」按钮
  │    ├─ 绑定「报告详情」按钮
  │    ├─ 绑定「导出 CSV」按钮
  │    └─ 绑定「重新答题」按钮
  │    → 用户立即看到可操作按钮 ✅
  │
  └─ 4. spawn(render_charts(root, ...))  ← 后台任务
       │
       ├─ 创建 chart-holder 容器
       ├─ 显示「图表加载中...」转圈提示
       │
       ├─ await ensure_plotly_python()
       │    ├─ 60 秒超时保护
       │    └─ 失败 → ChartError → 显示 fallback
       │
       ├─ 检查容器尺寸（0 → 设置最小尺寸 + 等待下一帧）
       │
       └─ Plotly.react(container, figure)
            ├─ 成功 → 清除加载提示，显示图表 ✅
            └─ 失败 → 显示 CSS fallback 条形图 + 错误提示
```

---

## 验证

- ✅ 全部 17 项现有测试通过
- ✅ 桌面浏览器正常宽度：正常
- ✅ 桌面浏览器窄视口（≤480px）：正常
- ✅ 手机浏览器：正常

---

## 教训

1. **异步依赖要超时保护**：任何涉及网络下载的 `await` 都应该有超时，否则在慢速网络下会无限挂起
2. **UI 关键路径不应该等待非关键资源**：按钮和下载功能不依赖图表，应该优先渲染
3. **窄视口的布局计算更复杂**：CSS 媒体查询会触发额外的布局计算，容器尺寸可能延迟可用
4. **Plotly 的 `responsive: true` 不会自动重试**：如果首次渲染时容器尺寸为 0，需要手动触发 `Plotly.Plots.resize()` 或重新渲染
