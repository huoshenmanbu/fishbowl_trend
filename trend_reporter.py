# -*- coding: utf-8 -*-
"""
趋势报告生成模块 - 生成文本报告和微信推送
"""
import logging
from datetime import datetime
from html import escape
from tabulate import tabulate
from instrument_catalog import GROUP_NAMES, METRIC_NOTES
from report_fields import FIELDS, format_field

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger('trend_reporter')

class TrendReporter:
    """趋势报告生成器"""
    
    def __init__(self, notifier=None):
        self.notifier = notifier
    
    def generate_text_report(self, results, title="鱼盆趋势模型v2.0"):
        sections = [title, '数据仅供市场历史风格趋势观察，不提供投资建议']
        for group in dict.fromkeys(r.get('group', 'market') for r in results):
            rows = [r for r in results if r.get('group', 'market') == group]
            date = rows[0].get('report_date', '未知')
            sections.append(f"{GROUP_NAMES.get(group, group)} · 日期：{date}")
            sections.append(tabulate([[format_field(row, key) for key, _ in FIELDS] for row in rows],
                                     headers=[label for _, label in FIELDS], tablefmt='simple', disable_numparse=True))
            for row in rows:
                if row.get('error_reason'):
                    sections.append(f"{row['index_name']}：{row['error_reason']}")
        sections.append(METRIC_NOTES)
        return '\n\n'.join(sections)

    def generate_simple_report(self, results, summary=None):
        return self.generate_text_report(results)

    def generate_html_report(self, results, title="鱼盆趋势模型v2.0"):
        sections = []
        for group in dict.fromkeys(r.get('group', 'market') for r in results):
            rows = [r for r in results if r.get('group', 'market') == group]
            heading = escape(GROUP_NAMES.get(group, group))
            date = escape(str(rows[0].get('report_date', '未知')))
            body = []
            for row in rows:
                cells = []
                for key, _ in FIELDS:
                    css = ''
                    if key in ('price_change_pct', 'deviation_rate', 'interval_change_pct') and row.get(key) is not None:
                        css = 'positive' if row[key] >= 0 else 'negative'
                        if key == 'deviation_rate':
                            css += ' deviation'
                    cells.append(f'<td class="{css}">{escape(format_field(row, key))}</td>')
                css = 'changed' if row.get('is_status_change') else ''
                note = escape(row.get('error_reason') or row.get('history_note') or '')
                body.append(f'<tr class="{css}" title="{note}">' + ''.join(cells) + '</tr>')
            headers = ''.join(f'<th scope="col">{escape(label)}</th>' for _, label in FIELDS)
            notes = ''.join(f"<li>{escape(row['index_name'])}：{escape(row['error_reason'])}</li>" for row in rows if row.get('error_reason'))
            sections.append(f'<section><h2>{heading} · {date}</h2><div class="scroll"><table><thead><tr>{headers}</tr></thead><tbody>{"".join(body)}</tbody></table></div><ul>{notes}</ul></section>')
        return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{escape(title)}</title>
<style>
body{{font:14px/1.5 system-ui,sans-serif;background:#f5f7fa;color:#18212b;margin:24px}}
h1{{font-size:25px}}h2{{font-size:18px;margin-top:28px}}.scroll{{overflow-x:auto;background:white}}
table{{border-collapse:collapse;white-space:nowrap;width:100%}}td,th{{padding:9px 12px;border-bottom:1px solid #dfe4ea;text-align:right}}
th{{background:#e2e7ec}}td:nth-child(2),td:nth-child(3){{text-align:left}}
.positive{{color:#b32636}}.negative{{color:#17734f}}.deviation.positive{{background:#f9d6dc}}
.deviation.negative{{background:#d3e8b2}}tr.changed td{{background:#fff3a3}}
.note{{max-width:1100px;color:#536170}}li{{color:#88510b}}section{{margin-bottom:24px}}
</style></head><body><h1>{escape(title)}</h1>
<p>数据仅供市场历史风格趋势观察，不提供投资建议</p>{''.join(sections)}
<p class="note">{escape(METRIC_NOTES)}</p></body></html>'''

    def send_wechat_report(self, results, summary=None):
        """发送微信报告"""
        if not self.notifier:
            logger.warning("未配置微信通知器，跳过推送")
            return
        
        try:
            self.notifier.start()
            report = self.generate_simple_report(results, summary)
            
            # 微信消息有长度限制，可能需要分段发送
            max_length = 2000
            if len(report) > max_length:
                # 分段发送
                parts = [report[i:i+max_length] for i in range(0, len(report), max_length)]
                for i, part in enumerate(parts):
                    message = {'content': f"【第{i+1}/{len(parts)}部分】\n{part}"}
                    self.notifier.add_message(message)
                    if i < len(parts) - 1:  # 不是最后一条消息
                        import time
                        time.sleep(60)  # 每条消息间隔1分钟
            else:
                message = {'content': report}
                self.notifier.add_message(message)
            
            import time
            time.sleep(10)
            self.notifier.stop()
            logger.info("趋势报告已推送至微信")
        except Exception as e:
            logger.error(f"微信推送失败: {str(e)}")

