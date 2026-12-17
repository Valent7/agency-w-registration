import asyncio
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import patch
import neonia_group_catalog as catalog
import neonia_selected_source as src

def test_topics_and_public_metadata():
    now=datetime.now(timezone.utc)
    assert len(set(topic for topic,_ in catalog.QUERIES)) == 8
    for extra in ({'scam':True},{'fake':True},{'megagroup':False},{'username':''},
                  {'title':'чат о рыбалке'},{'title':'Казино бизнес'}):
        item=SimpleNamespace(**(dict(id=11,title='Бизнес клуб',username='group11',megagroup=True)|extra))
        assert not catalog.entry(item,'test',now)


def test_rotation_excludes_stale_and_favors_unread():
    now=datetime.now(timezone.utc)
    groups={str(i):dict(chat_id=i,public_username='group'+str(i),title='Бизнес клуб',
                        topic=str(i%8),verified=now.isoformat()) for i in range(1,111)}
    groups['5']['verified']=(now-timedelta(days=30)).isoformat()
    seed=dict(chat_id=200,title='Golden Connect',username='golden')
    pool=catalog.rotate(groups,seed,{},now)
    assert len(pool)==110 and len({g['topic'] for g in pool[:8]})==8
    assert sum(g['chat_id']==200 for g in pool)==1
    scores={}
    catalog.update_scores(scores,dict(group_results=[dict(chat_id=g['chat_id'],found=0) for g in pool[:8]]),'2026-12-17')
    new=catalog.rotate(groups,seed,scores,now)
    assert not {g['chat_id'] for g in new[:8]} & {g['chat_id'] for g in pool[:8]}


def test_catalog_fallback_repeat_freshness_and_results():
    groups=[dict(chat_id=i,public_username=f'group{i}',title='Бизнес') for i in range(1,12)]
    async def read(session,api,secret,group,excluded,**kwargs):
        i=group['chat_id']
        assert kwargs['public_only']
        if i==1:
            raise ValueError()
        uid=30 if i==4 else i*10
        text='Я владелица онлайн-школы, обучаю партнёров'
        return [dict(telegram_id=uid,username=f'user{uid}',name='Тест',source_chat_id=i,
                professional_messages=[dict(text=text,url=f'https://t.me/group{i}/1',
                    timestamp=datetime.now(timezone.utc).timestamp()-(200000 if i==2 else 0))])],2
    with patch.object(src.storage,'_telegram_api_credentials',return_value=(1,'test')),patch(
            'neonia_chat_daily_worker._read_active_group_authors',side_effect=read):
        cards,stats=asyncio.run(src._additional_public_cards('test',0,{'summary':'владельцы бизнеса'},
            set(),set(),5,pool=groups))
    assert [c['telegram_id'] for c in cards]==[30,50,60,70,80]
    assert stats['additional_errors']==1 and len(stats['group_results'])==8
    assert sum(d['found'] for d in stats['group_results'])==5


def test_prune_preserves_archive_and_removes_duplicate_handles():
    now=datetime.now(timezone.utc)
    public=dict(chat_id=1,title='Бизнес клуб',public_username='clubone',verified=now.isoformat())
    state={'groups':{'1':public,'2':dict(public,chat_id=2,public_username='ClubOne'),
                     '3':dict(public,chat_id=3,title='Взаим пиар и бизнес',public_username='clubthree')}}
    catalog.prune(state,now)
    assert set(state['groups'])=={'1'}
    assert set(state['archived'])=={'2','3'}


def test_continuous_passes_stop_resume_and_explicit_extension():
    from neonia_passes import request,pending,record,target
    point={}
    day="2026-12-17"
    groups=[dict(chat_id=i) for i in range(1,27)]
    for start in [2,10,18,26]:
        batch=pending(point,groups,day,[1])[:8]
        assert batch[0]["chat_id"]==start
        record(point,{"group_results":[dict(g,latest=42) for g in batch]},groups)
    assert not pending(point,groups,day)
    token=request.set("extra")
    try:
        extra=pending(point,groups,day)
        assert len(extra)==25 and all(g["min_post"]==42 for g in extra)
        state={}
        assert target(state,5)==10 and target(state,10)==10
        assert target({},3)==5
        record(point,{"group_results":[dict(chat_id=2,paused=True)]},groups)
        assert pending(point,groups,day)[0]["chat_id"]==2
        for _ in range(2):
            record(point,{"group_results":[dict(chat_id=2,failed=True)]},groups)
        assert pending(point,groups,day)[0]["chat_id"]==3
    finally:
        request.reset(token)
    assert len(pending(point,groups,"2026-12-18"))==26
