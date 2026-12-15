"""Read-only status card. Only the projected fields leave the plugin for T2I."""

from __future__ import annotations

from .card_renderer import SOURCE_LABELS
from .models import SourceKind, SourceState

DETAIL_COMMAND = "/marketwatch status text"


def build_status_request(
    *,
    scheduler_state: str,
    last_success: str,
    enabled_sources: set[SourceKind],
    sources: dict[str, SourceState],
    pending: int,
    throttled: int,
    exhausted: int,
    previous_pending: int | None,
) -> tuple[str, dict[str, object], dict[str, object]]:
    schedule = {
        "running": ("自动检查开启", "ok"),
        "disabled": ("自动检查关闭", "off"),
        "stopped": ("检查调度已停止", "alert"),
    }
    label, tone = schedule[scheduler_state]
    rows = []
    for kind in (SourceKind.MARKET, SourceKind.GITHUB_DISCOVERY):
        source = sources.get(kind.value)
        if kind not in enabled_sources:
            status, color = "未启用", "off"
        elif source is None:
            status, color = "尚未检查", "off"
        elif not source.complete or source.error_code:
            status, color = "异常", "alert"
        else:
            status, color = "正常", "ok"
        rows.append((SOURCE_LABELS[kind.value], status, color))

    data = {
        "schedule": label,
        "tone": tone,
        "last_success": last_success,
        "sources": rows,
        "pending": pending,
        "throttled": throttled,
        "exhausted": exhausted,
        "previous_pending": previous_pending,
        "detail_command": DETAIL_COMMAND,
    }
    options = {
        "viewport_width": 760,
        "viewport_height": 320,
        "full_page": True,
        "wait_until": "domcontentloaded",
        "type": "jpeg",
        "quality": 92,
    }
    return STATUS_TEMPLATE, data, options


STATUS_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>插件市场观察器</title>
  <style>
    * { box-sizing: border-box; }
    html, body { margin: 0; min-height: 0; background: #e8e5de; }
    body {
      width: min(100%, 760px);
      padding: 20px;
      color: #22263a;
      font: 28px/1.4 "Avenir Next", "PingFang SC", "Microsoft YaHei", sans-serif;
      font-variant-numeric: tabular-nums;
    }
    main { background: white; border-radius: 24px; overflow: hidden; }
    header, .row, footer {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }
    header { padding: 30px 32px 20px; }
    h1, h2 { color: #202b6b; margin: 0; }
    h1 { font: bold 40px/1.25 "Iowan Old Style", "Songti SC", serif; }
    h2 { font-size: 29px; }
    .ok { color: #176a47; }
    .off, .history { color: #616579; }
    .alert { color: #9b3a18; }
    header strong { padding: 6px 16px; border-radius: 24px; font-size: 26px; }
    header .ok { background: #e8f5ee; }
    header .off { background: #eceef3; }
    header .alert, .source.alert { background: #fff0e5; }
    .row { padding: 9px 32px; }
    .queue { margin-top: 18px; padding: 22px 32px; background: #f1f3fb; }
    dl { display: flex; justify-content: space-between; margin: 12px 0 0; }
    dt, .history, footer { font-size: 25px; }
    dd { margin: 0; font-size: 42px; font-weight: 700; line-height: 1.2; }
    .history { padding: 18px 0 0; }
    footer { padding: 20px 32px; color: #3346a8; }
    @media (max-width: 540px) {
      body { padding: 10px; font-size: 16px; }
      header, .row, footer, .queue { padding: 10px 16px; }
      h1 { font-size: 21px; }
      h2 { font-size: 17px; }
      header strong, dt, .history, footer { font-size: 14px; }
      header strong { padding: 4px 8px; }
      dd { font-size: 24px; }
      .queue { margin-top: 6px; }
      .history { padding: 12px 0 0; }
    }
  </style>
</head>
<body>
  <main>
    <header>
      <h1>插件市场观察器</h1>
      <strong class="{{ tone|e }}">{{ schedule|e }}</strong>
    </header>
    <div class="row"><span>最近成功检查</span><b>{{ last_success|e }}</b></div>
    {% for name, status, color in sources %}
    <div class="row source {{ color|e }}">
      <span>{{ name|e }}</span><strong>{{ status|e }}</strong>
    </div>
    {% endfor %}
    <section class="queue">
      <h2>当前队列（按目标计）</h2>
      <dl>
        <div><dt>待投递</dt><dd>{{ pending|e }}</dd></div>
        <div><dt>其中节流</dt><dd>{{ throttled|e }}</dd></div>
        <div><dt>永久失败</dt><dd{% if exhausted %} class="alert"{% endif %}>
          {{ exhausted|e }}</dd></div>
      </dl>
      <div class="row history">
        <span>上次检查报告（历史）</span>
        {% if previous_pending is none %}<span>暂无报告</span>
        {% else %}<span>当时待投递 {{ previous_pending|e }}</span>{% endif %}
      </div>
    </section>
    <footer><span>完整诊断文本</span><b>{{ detail_command|e }}</b></footer>
  </main>
</body>
</html>"""
