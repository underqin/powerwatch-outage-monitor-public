#!/usr/bin/env python3
"""Explicit legacy-preview upgrade. Does not dispatch or publish any notification."""
import argparse,json,time,sys
from pathlib import Path
root=Path(__file__).resolve().parents[1]
if (root/'monitor').is_dir():sys.path.insert(0,str(root))
from monitor.llm import ModelClassifier
from monitor.store import Store
from monitor.notice_layout import grounded_scope_sections


def main():
    p=argparse.ArgumentParser(description='仅为已保存通知补齐模型排版，不重新识别、不发送通知')
    p.add_argument('--data-dir',default='/data')
    p.add_argument('--event',required=True)
    args=p.parse_args();directory=Path(args.data_dir)
    database=directory/'monitor.sqlite3'
    if not database.is_file():
        raise ValueError('监控数据库不存在，未创建新数据库')
    store=Store(database)
    try:
        source=store.preview_layout_source(args.event)
        scope=source['power_details'].get('impact_scope','')
        groups=grounded_scope_sections(source['power_details'].get('impact_scope_sections'),scope)
        if groups and all('style' in x for x in groups):
            print(json.dumps({'id':args.event,'status':'already_formatted'},ensure_ascii=False));return
        before={name:[dict(x) for x in store.db.execute('SELECT * FROM '+name+' WHERE '+('id' if name=='model_jobs' else 'event_id')+'=?',(args.event,))]
                for name in ['outbox','customer_alert_feed','model_jobs']}
        started=time.monotonic()
        groups=ModelClassifier(json.loads((directory/'model.json').read_text())).format_saved_scope(source,scope)
        changed=store.save_preview_layout(args.event,scope,groups)
        after={name:[dict(x) for x in store.db.execute('SELECT * FROM '+name+' WHERE '+('id' if name=='model_jobs' else 'event_id')+'=?',(args.event,))] for name in before}
        assert before==after,'排版不允许修改识别任务、群消息或API快照'
        print(json.dumps({'id':args.event,'status':'formatted' if changed else 'source_changed',
                          'groups':len(groups),'seconds':round(time.monotonic()-started,2),'queues_and_snapshots_unchanged':True},ensure_ascii=False))
    finally:store.db.close()


if __name__=='__main__':main()
