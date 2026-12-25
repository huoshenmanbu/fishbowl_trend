# -*- coding: utf-8 -*-
"""
鱼盆趋势模型主程序
实时分析各大指数趋势，生成YES/NO状态报告
"""
import os
import sys
import json
import argparse
from atomic_json import collection_lock, write_json, write_latest_report
import logging
from datetime import datetime

# 创建日志目录
os.makedirs('logs', exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.FileHandler('logs/main_trend.log'), logging.StreamHandler()]
)
logger = logging.getLogger('main_trend')

# 导入模块
from index_data_source import IndexDataSource
from index_trend_analyzer import IndexTrendAnalyzer
from trend_reporter import TrendReporter
from instrument_catalog import GROUP_NAMES, METRIC_NOTES

# 可选：导入原有的微信通知器
WECHAT_AVAILABLE = False
try:
    # 尝试从父目录导入微信通知器
    parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sys.path.append(os.path.join(parent_dir, 'fishvowl'))
    from wechat_notifier import WechatNotifier
    WECHAT_AVAILABLE = True
    logger.info("微信通知器加载成功")
except Exception as e:
    logger.warning(f"微信通知器不可用: {str(e)}")

def load_index_config():
    """加载指数配置"""
    config_file = 'config/index_config.json'
    if not os.path.exists(config_file):
        logger.error(f"配置文件{config_file}不存在")
        return None
    
    try:
        with open(config_file, 'r', encoding='utf-8') as f:
            config = json.load(f)
        logger.info(f"配置加载成功，共{len(config['indices'])}个指数")
        return config
    except Exception as e:
        logger.error(f"配置加载失败: {str(e)}")
        return None

def main():
    """主程序"""
    # Redirected Windows consoles may default to GBK, which cannot encode emoji.
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description='鱼盆趋势模型 - 实时信号分析系统')
    parser.add_argument('--task', default='analyze', 
                       choices=['analyze', 'report', 'push', 'html'],
                       help='任务类型: analyze-分析并保存, report-生成文本报告, push-推送微信, html-生成HTML报告')
    parser.add_argument('--output', default='console',
                       choices=['console', 'file', 'both'],
                       help='输出方式: console-控制台, file-文件, both-两者都输出')
    parser.add_argument('--force-refresh', action='store_true',
                       help='强制刷新数据，忽略缓存')
    parser.add_argument('--date', help='历史报告截止日期 YYYY-MM-DD；不读取未来行情')
    parser.add_argument('--include-additional', action='store_true', help='包含原有光伏ETF、中证新能、中证银行自选组')
    args = parser.parse_args()
    if args.date:
        try:
            requested = datetime.strptime(args.date, '%Y-%m-%d')
            if requested.date() > datetime.now().date():
                parser.error('--date 不能晚于今天')
        except ValueError:
            parser.error('--date 格式应为 YYYY-MM-DD')
    
    logger.info("="*50)
    logger.info(f"鱼盆趋势模型启动 - 任务类型: {args.task}")
    logger.info("="*50)
    
    # 加载配置
    config = load_index_config()
    if not config:
        logger.error("配置加载失败，程序退出")
        return
    
    # 初始化组件
    logger.info("初始化数据源...")
    data_source = IndexDataSource()
    
    logger.info("初始化趋势分析器...")
    analyzer = IndexTrendAnalyzer(data_source, ma_period=config.get('ma_period', 20))
    
    notifier = None
    if WECHAT_AVAILABLE and config.get('notification', {}).get('wechat_enabled', False):
        logger.info("初始化微信通知器...")
        notifier = WechatNotifier()
    
    reporter = TrendReporter(notifier)
    
    # 执行分析
    logger.info(f"开始分析{len(config['indices'])}个指数...")
    instruments = [dict(item, group='market') for item in config['indices']]
    instruments += [dict(item, group='sector') for item in config.get('sectors', [])]
    if args.include_additional:
        instruments += [dict(item, group='additional') for item in config.get('additional_indices', [])]
    results = analyzer.analyze_all_indices(instruments, force_refresh=args.force_refresh, as_of=args.date)
    
    if not results:
        logger.error("分析失败，无结果")
        return
    
    logger.info(f"分析完成，共{len(results)}个标的，{sum(r['status'] != 'MISSING' for r in results)}个有效")
    
    # 获取摘要信息
    summary = analyzer.get_status_change_summary(results)
    logger.info(f"市场概况: YES={summary['yes_count']}, NO={summary['no_count']}")
    if summary['new_yes']:
        logger.info(f"新转YES: {', '.join(summary['new_yes'])}")
    if summary['new_no']:
        logger.info(f"新转NO: {', '.join(summary['new_no'])}")
    
    # 根据任务类型处理结果
    report_date = results[0]['report_date']
    payload = {
        'schema_version': 3, 'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'report_date': report_date, 'requested_date': args.date or datetime.now().strftime('%Y-%m-%d'),
        'summary': summary, 'results': results, 'metric_notes': METRIC_NOTES,
        'groups': [{'id': group, 'name': name} for group, name in GROUP_NAMES.items()
                   if any(row['group'] == group for row in results)],
    }
    # Historical reports never replace the live dashboard. Use an atomic replacement for readers.
    filename = f'trend_result_{args.date}.json' if args.date else 'latest_trend_result.json'
    result_file = os.path.join('data/trend_status', filename)
    os.makedirs(os.path.dirname(result_file), exist_ok=True)
    if args.date:
        write_json(result_file, payload)
    else:
        write_latest_report(result_file, payload)
    if args.task == 'analyze':
        # 输出文本报告到控制台
        print("\n" + reporter.generate_text_report(results, title="鱼盆趋势模型v2.0"))
    
    elif args.task == 'report':
        # 生成文本报告
        report = reporter.generate_text_report(results)
        
        if args.output in ['console', 'both']:
            print("\n" + report)
        
        if args.output in ['file', 'both']:
            report_file = f"data/trend_status/trend_report_{report_date.replace('-', '')}.txt"
            os.makedirs(os.path.dirname(report_file), exist_ok=True)
            with open(report_file, 'w', encoding='utf-8') as f:
                f.write(report)
            logger.info(f"报告已保存至{report_file}")
    
    elif args.task == 'html':
        # 生成HTML报告
        html_report = reporter.generate_html_report(results)
        html_file = f"data/trend_status/trend_report_{report_date.replace('-', '')}.html"
        os.makedirs(os.path.dirname(html_file), exist_ok=True)
        with open(html_file, 'w', encoding='utf-8') as f:
            f.write(html_report)
        logger.info(f"HTML报告已保存至{html_file}")
        
        if args.output == 'console':
            print(f"\nHTML报告已生成: {html_file}")
            print("请在浏览器中打开查看")
    
    elif args.task == 'push':
        # 推送微信
        if not WECHAT_AVAILABLE:
            logger.error("微信通知器不可用，无法推送")
            print("❌ 微信通知器不可用，请检查配置")
            return
        
        if not config.get('notification', {}).get('wechat_enabled', False):
            logger.warning("微信推送未启用")
            print("⚠️ 微信推送未启用，请在配置文件中启用")
            return
        
        logger.info("开始推送微信报告...")
        reporter.send_wechat_report(results, summary)
        logger.info("微信推送完成")
        print("✅ 微信推送完成")
    
    logger.info("程序执行完成")
    print("\n✅ 任务执行完成!")

if __name__ == "__main__":
    try:
        with collection_lock('data/trend_status', timeout=90) as acquired:
            if not acquired:
                raise TimeoutError('Scheduled collection is still running')
            main()
    except KeyboardInterrupt:
        logger.info("程序被用户中断")
        print("\n⚠️ 程序被用户中断")
    except Exception as e:
        logger.error(f"程序执行出错: {str(e)}", exc_info=True)
        print(f"\n❌ 程序执行出错: {str(e)}")
        sys.exit(1)

