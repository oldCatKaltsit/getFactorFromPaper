"""Local-only status page, regenerated on scheduler updates."""
import html
import json


def render(data):
    def box(label, value):
        return f'<section><small>{label}</small><strong>{html.escape(str(value))}</strong></section>'
    cards = ''.join(box(k, v) for k, v in (
        ('状态', data['phase']), ('完成文献', data['queue'].get('DONE', 0)),
        ('候选因子', data['candidates']), ('已核验证据', data['verified']),
        ('失败文献', data['queue'].get('FAILED', 0)),
        ('DSH 实测 tokens', data['spend']['dsh_tokens']),
        ('用量缺失次数', data['spend']['unavailable']),
        ('今日估算 ¥', round(data['spend']['daily_rmb'], 3))))
    detail = html.escape(json.dumps(data, ensure_ascii=False, indent=2))
    return f"""<!doctype html><html lang="zh"><meta charset="utf-8">
    <meta http-equiv="refresh" content="60"><title>论文因子提取 · 运行状态</title>
    <style>body{{max-width:960px;margin:5vh auto;padding:16px;color:#152f44;
    font:16px/1.6 system-ui;background:#f2f6f9}}main{{display:grid;gap:12px;
    grid-template-columns:repeat(auto-fit,minmax(200px,1fr))}}section,pre{{padding:20px;
    background:white;border-radius:12px}}strong{{display:block;font-size:24px;color:#00685e}}
    pre{{overflow:auto;font-size:14px}}</style><h1>论文因子提取</h1>
    <p>最近更新 {data['updated']} · 每分钟刷新。长时间无更新请检查计划任务。</p>
    <main>{cards}</main><p>DSH 实测只统计会话 usage，累计预算含旧版估算，费用请以实际账单为准。候选因子未经回测。</p>
    <pre>{detail}</pre></html>"""
