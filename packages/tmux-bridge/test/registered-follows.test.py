"""Owner-bound registrations and useful wake control; isolated stores, no live sends."""
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
import unittest
from unittest.mock import patch

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location('safety_follows', HERE / 'event-safety.test.py')
safety = importlib.util.module_from_spec(spec);spec.loader.exec_module(safety)
c = safety.c
from mesh_follows import change_follow, registrations, follower_context
from mesh_event_dispatch import attribution, event_entries, observe_turn, scan_events
from mesh_group_store import GroupActor


class Follows(unittest.TestCase):
    def setUp(self):
        self.s = safety.EventSafety('test_event_add_without_lead_is_atomic_refusal');self.s.setUp()
        self.addCleanup(self.s.doCleanups)
        self.b = self.s.b
        self.owner = safety.fixture.FIRST
        self.child = safety.fixture.WORKER
        self.item = safety.fixture.ITEM
        self.b.graph['links'] = []
        self.parents = {self.child: {self.owner}}

    def register(self, **kw):
        return change_follow(self.b.store, self.b.catalog, self.owner, self.item, now=10, **kw)

    def test_synthetic_relation_rules_and_liveness(self):
        from mesh_follows import result_policy,wake_delay
        cases=json.loads((HERE/'fixtures/registered-follows-cases.json').read_text())
        for case in cases:
            with self.subTest(case=case['case']):
                owner=case.get('owner','codex:owner');child=case.get('child','codex:child')
                activity={owner:case['activity'],child:case.get('child_activity',{})}
                parents={child:[owner]} if case.get('recorded',True) else {}
                if case.get('ambiguous'):parents[child].append('codex:other')
                relations={child:{owner:case.get('relation','native')}}
                event={'source_session':child,'time':100,'observed_at':100,'turn_kind':case.get('turn_kind','REPLY')}
                now=case.get('now',600)
                receipt,_=result_policy(event,activity,[owner],parents,relations,now,300,1800)
                self.assertEqual(receipt,case.get('receipt'))
                if receipt is None:
                    events=[{'event':event}]+[{'event':{**event,'time':at,'observed_at':at}} for at in case.get('more',[])]
                    self.assertEqual(wake_delay(events,activity,[owner],now,300,parents=parents,relations=relations),case.get('delay'))

    def test_owner_claim_and_lifecycle_bound_identity(self):
        row = self.register(children=True)
        self.assertEqual(self.register(children=True), row)
        with self.assertRaises(ValueError):
            change_follow(self.b.store, self.b.catalog, self.child, self.item, children=True, now=10)
        with self.assertRaises(ValueError):
            change_follow(self.b.store, self.b.catalog, safety.fixture.SECOND, self.item, remove=row['id'], now=11)
        self.assertTrue(registrations(self.b.store, self.b.catalog, 11)[0]['active'])
        self.b.catalog['sessions'][1]['claims'][0]['id'] = 'new-claim'
        self.assertFalse(registrations(self.b.store, self.b.catalog, 12)[0]['active'])
        self.b.catalog['sessions'][1]['claims'][0]['id'] = row['claim_id']
        self.b.catalog['sessions'][1]['status'] = 'closed'
        self.assertFalse(registrations(self.b.store, self.b.catalog, 13)[0]['active'])
        change_follow(self.b.store, self.b.catalog, self.owner, None, remove=row['id'])
        self.assertEqual(registrations(self.b.store, self.b.catalog, 14), [])

    def test_precedence_conflicts_one_level_and_no_history(self):
        self.register(children=True)
        rows = registrations(self.b.store, self.b.catalog, 11)
        self.assertIsNone(attribution(None, self.b.catalog, self.b.graph, {self.item}, self.parents, rows, 11)[0])
        self.assertEqual(attribution(self.child, self.b.catalog, self.b.graph, {self.item}, self.parents, rows, 11), (self.item, 'follow'))
        self.assertEqual(attribution(self.child, self.b.catalog, self.b.graph, {self.item}, self.parents, rows, 9)[1], 'parent')
        nested = 'codex:55555555-5555-4555-8555-555555555555'
        parents = {**self.parents, nested: {self.child}}
        self.assertIsNone(attribution(nested, self.b.catalog, self.b.graph, {self.item}, parents, rows, 11)[0])
        ambiguous = {self.child: {self.owner, safety.fixture.SECOND}}
        self.assertEqual(attribution(self.child, self.b.catalog, self.b.graph, {self.item}, ambiguous, rows, 11)[1], 'ambiguous')
        self.b.graph['links'] = [{'session': self.child, 'ref': 'work:own-link', 'until': None}]
        self.assertEqual(attribution(self.child, self.b.catalog, self.b.graph, {self.item}, self.parents, rows, 11)[0], 'work:own-link')
        self.b.graph['links'] = []
        direct = {**rows[0], 'children': 0, 'target': self.child, 'item_ref': 'work:other'}
        self.assertEqual(attribution(self.child, self.b.catalog, self.b.graph, {self.item}, self.parents, rows+[direct], 11), ('work:other', 'follow'))
        self.assertEqual(attribution(self.child, self.b.catalog, self.b.graph, {self.item}, self.parents, rows+[direct,{**direct,'item_ref':'work:conflict'}], 11)[1], 'ambiguous')

    def test_parent_registration_precedes_parent_item(self):
        self.register(target=self.owner)
        self.b.graph['links'] = [{'session': self.owner, 'ref': 'work:parent-link', 'until': None}]
        rows = registrations(self.b.store, self.b.catalog, 11)
        self.assertEqual(attribution(self.child, self.b.catalog, self.b.graph, {self.item}, self.parents, rows, 11)[0], self.item)

    def test_unknown_identity_requires_current_exact_follow_evidence(self):
        unknown = 'codex:55555555-5555-4555-8555-555555555555'
        self.b.graph['links'] = [{'session': unknown, 'ref': self.item, 'until': None}]
        parents = {unknown: {self.owner}}
        self.assertEqual(attribution(unknown, self.b.catalog, self.b.graph, {self.item}, parents), (None, 'unattributed'))
        self.register(children=True)
        rows = registrations(self.b.store, self.b.catalog, 11)
        self.assertEqual(attribution(unknown, self.b.catalog, self.b.graph, {self.item}, parents, rows, 11), (self.item, 'link'))
        self.b.graph['links'] = []
        self.assertEqual(attribution(unknown, self.b.catalog, self.b.graph, {self.item}, parents, rows, 11), (self.item, 'follow'))

    def test_native_index_edges_and_source_are_read_without_scope_escape(self):
        import os,sqlite3
        spec=importlib.util.spec_from_file_location('watch_follow_test',HERE.parent/'bin/agent-watch.py')
        watch=importlib.util.module_from_spec(spec);spec.loader.exec_module(watch)
        dbpath=self.b.root/'native.sqlite'
        with sqlite3.connect(dbpath) as db:
            db.execute('CREATE TABLE threads (id TEXT,name TEXT,title TEXT,cwd TEXT,source TEXT,thread_source TEXT,archived INTEGER,is_pinned INTEGER)')
            db.execute('CREATE TABLE thread_spawn_edges (parent_thread_id TEXT,child_thread_id TEXT)')
            source=json.dumps({'subagent':{'thread_spawn':{'parent_thread_id':'source-parent'}}})
            db.execute('INSERT INTO threads VALUES (?,?,?,?,?,?,?,?)',('child','','','',source,'subagent',0,0))
            db.execute('INSERT INTO thread_spawn_edges VALUES (?,?)',('edge-parent','child'))
        with patch.dict(os.environ,{'CODEX_STATE_DB':str(dbpath),'CODEX_SESSION_ROOT':str(self.b.root)}):
            self.assertEqual(set(watch.codex_metadata()['child']['native_parents']),{'source-parent','edge-parent'})
        with patch.dict(os.environ,{'CODEX_SESSION_ROOT':str(self.b.root)}):
            os.environ.pop('CODEX_STATE_DB',None)
            with patch.object(watch.sqlite3,'connect',side_effect=AssertionError('escaped isolated transcript root')):
                self.assertEqual(watch.codex_metadata(),{})

    def test_exact_native_and_bridge_parent_projection(self):
        graph = {'nodes': [{'id': 'o', 'agent': 'claude', 'runtimeUuid': self.owner.split(':')[1]},
                           {'id': 'native', 'agent': 'codex', 'runtimeUuid': safety.fixture.SECOND.split(':')[1]},
                           {'id': 'c', 'agent': 'codex', 'runtimeUuid': self.child.split(':')[1]}], 'edges': [], 'links': []}
        _, parents = follower_context(graph, {self.child.split(':')[1]: {'native_parents': [safety.fixture.SECOND.split(':')[1]]}}, {})
        self.assertEqual(parents[self.child], {safety.fixture.SECOND})
        _, parents = follower_context(graph, {}, {self.child: self.owner})
        self.assertEqual(parents[self.child], {self.owner})

    def test_bridge_child_absent_from_graph_uses_runtime_evidence_and_keeps_conflicts(self):
        unknown = 'claude:55555555-5555-4555-8555-555555555555'
        graph = {'nodes': [{'id':'owner','agent':'claude','runtimeUuid':self.owner.partition(':')[2]}]}
        _, parents = follower_context(graph, {}, {unknown:{self.owner,safety.fixture.SECOND}})
        self.assertEqual(parents[unknown],{self.owner,safety.fixture.SECOND})
        _, parents = follower_context(graph, {unknown.partition(':')[2]:{}}, {unknown.partition(':')[2]:self.owner})
        self.assertEqual(parents['codex:'+unknown.partition(':')[2]],{self.owner})

    def test_exact_bridge_projection_retains_runtime_and_all_spawn_callers(self):
        import os
        spec=importlib.util.spec_from_file_location('watch_bridge_follows',HERE.parent/'bin/agent-watch.py')
        watch=importlib.util.module_from_spec(spec);spec.loader.exec_module(watch)
        child = '55555555-5555-4555-8555-555555555555'
        rows = []
        for launch, caller in [('first',self.owner),('second',safety.fixture.SECOND)]:
            rows.extend([{'event':'launch.started','launchId':launch,'agent':'claude','caller':caller,'kind':'spawn'},
                         {'event':'launch.thread_resolved','launchId':launch,'threadId':child}])
        path=self.b.root/'bridge.jsonl'
        path.write_text(''.join(json.dumps({'schema':'agent-mesh.bridge-launch-event.v1',**row})+'\n' for row in rows))
        with patch.dict(os.environ,{'AGENT_MESH_LAUNCH_EVENTS':str(path)}):
            self.assertEqual(watch.bridge_parents(exact=True),{'claude:'+child:{self.owner,safety.fixture.SECOND}})

    def test_unknown_result_time_does_not_suppress_before_reservation_or_delivery(self):
        self.b.graph['links'] = [{'session':self.child,'ref':self.item,'until':None}]
        self.assertTrue(observe_turn(self.b.fact(timestamp=None),self.b.catalog,self.b.graph,event_entries(self.b.store),self.b.groups,{},10))
        activity = {self.child:{'last_started':9}}
        keys = scan_events(self.b.config,self.b.store,event_entries(self.b.store),self.b.groups,11,[],lambda ref:self.b.items[ref],catalog=self.b.catalog,activity=activity)
        self.assertEqual(len(keys),1)
        self.assertFalse(self.b.events()[0]['event']['receipt'])
        _,config=self.s.config();self.s.context(config,11)
        path=self.b.root/'event-snapshot.json';snapshot=c.read(path);snapshot['activity']=activity;c.save(path,snapshot)
        with patch('mesh_schedule_dispatch.native_transport',return_value={'status':'unavailable','attempted':False}) as transport:
            report=self.s.cycle(config,12)
        self.assertTrue(transport.called)
        self.assertNotEqual(report['schedules']['delivery']['status'],'suppressed')
        self.assertFalse(self.b.events()[0]['event']['receipt'])

    def test_registration_reaches_typed_event_and_responsible_transport(self):
        self.register(children=True)
        rows = registrations(self.b.store, self.b.catalog, 11)
        self.assertTrue(observe_turn(self.b.fact(), self.b.catalog, self.b.graph, event_entries(self.b.store), self.b.groups,
                                    {}, 11, self.parents, self.b.store, rows))
        self.assertEqual(len(self.b.reserve(12)), 1)
        self.assertEqual(self.b.deliver(13)['status'], 'accepted')
        self.assertEqual(self.b.calls[0][0], self.owner)

    def test_settle_busy_unknown_and_resumed_receipt(self):
        self.b.graph['links'] = [{'session': self.child, 'ref': self.item, 'until': None}]
        self.b.observe()
        config = {**self.b.config, 'event_settle_seconds': 300}
        def scan(now, activity):
            return scan_events(config, self.b.store, event_entries(self.b.store), self.b.groups, now, [],
                               lambda ref: self.b.items[ref], catalog=self.b.catalog, activity=activity)
        self.assertEqual(scan(309, {}), [])
        self.assertEqual(scan(310, {self.owner: {'active': True, 'last_growth_at':310}}), [])
        self.assertEqual(len(scan(311, {})), 1)
        event = self.b.events()[0]
        self.b.groups.event_receipt(GroupActor(manage=True), event['event_id'], 'child-resumed')
        self.assertEqual(self.b.groups.find_event(GroupActor(manage=True), event['event_id'])['receipt_reason'], 'child-resumed')
        with self.assertRaises(ValueError):
            self.b.groups.event_receipt(GroupActor(session_id=self.child), event['event_id'], 'child-resumed')

    def test_child_start_after_result_drops_pending_wake(self):
        self.b.graph['links'] = [{'session': self.child, 'ref': self.item, 'until': None}]
        self.b.observe()
        event = self.b.events()[0]
        keys = scan_events(self.b.config, self.b.store, event_entries(self.b.store), self.b.groups, 11, [],
                          lambda ref: self.b.items[ref], catalog=self.b.catalog,
                          activity={self.child: {'last_started': event['event']['time'] + 1}},parents=self.parents)
        self.assertEqual(keys, [])
        self.assertTrue(self.b.events()[0]['event']['receipt'])

    def test_parent_resume_rechecked_before_delivery_and_receipt_stays_listed(self):
        self.b.graph['links']=[{'session':self.child,'ref':self.item,'until':None}]
        at=datetime.fromtimestamp(10,timezone.utc).isoformat()
        observe_turn(self.b.fact(timestamp=at),self.b.catalog,self.b.graph,event_entries(self.b.store),self.b.groups,{},10)
        self.b.reserve(11)
        _,config=self.s.config();self.s.context(config,11)
        path=self.b.root/'event-snapshot.json';snapshot=c.read(path)
        snapshot.update(parents={self.child:[self.owner]},activity={self.owner:{'last_started':11,'active':True,'last_growth_at':11}})
        c.save(path,snapshot)
        with patch('mesh_schedule_dispatch.native_transport',side_effect=AssertionError('unexpected transport')):
            report=self.s.cycle(config,12)
        self.assertEqual(report['schedules']['delivery']['status'],'suppressed')
        listed=self.b.events()
        self.assertEqual(len(listed),1)
        self.assertEqual(listed[0]['event']['receipt_reason'],'responsible-resumed')
        self.assertEqual(report['events']['receipt_audits'][0]['delay_seconds'],1)
        self.assertEqual(self.b.store.show('events')['latest_run']['attempts'],0)

    def test_question_and_error_parent_resume_do_not_suppress_delivery(self):
        for kind in ('QUESTION','ERROR'):
            with self.subTest(kind=kind):
                b=safety.fixture.TurnEvents('test_duplicate_fact_and_append_crash_replay');b.setUp()
                try:
                    b.graph['links']=[{'session':b.fact()['ref'],'ref':safety.fixture.ITEM,'until':None}]
                    at=datetime.fromtimestamp(10,timezone.utc).isoformat()
                    observe_turn(b.fact(kind=kind,timestamp=at),b.catalog,b.graph,event_entries(b.store),b.groups,{},10)
                    b.reserve(11)
                    original=self.b;self.s.b=b
                    try:
                        _,config=self.s.config();self.s.context(config,11)
                        path=b.root/'event-snapshot.json';snapshot=c.read(path)
                        snapshot.update(parents={b.fact()['ref']:[self.owner]},activity={self.owner:{'last_started':11,'last_completed':11.5,'active':False}});c.save(path,snapshot)
                        with patch('mesh_schedule_dispatch.native_transport',return_value={'status':'unavailable','attempted':False}) as transport:
                            report=self.s.cycle(config,12)
                        self.assertTrue(transport.called)
                        self.assertNotEqual(report['schedules']['delivery']['status'],'suppressed')
                        self.assertFalse(b.events()[0]['event']['receipt'])
                    finally:self.s.b=original
                finally:b.doCleanups()

    def test_scan_and_delivery_receipt_delay_exposed_in_existing_cycle_view(self):
        self.b.graph['links']=[{'session':self.child,'ref':self.item,'until':None}]
        at=datetime.fromtimestamp(10,timezone.utc).isoformat()
        observe_turn(self.b.fact(timestamp=at),self.b.catalog,self.b.graph,event_entries(self.b.store),self.b.groups,{},10)
        _,config=self.s.config();self.s.context(config,410)
        path=self.b.root/'event-snapshot.json';snapshot=c.read(path)
        snapshot.update(parents={self.child:[self.owner]},activity={self.owner:{'last_started':410,'last_completed':410,'active':False}});c.save(path,snapshot)
        report=self.s.cycle(config,410,deliver=False)
        audit=report['events']['receipt_audits'][0]
        self.assertEqual(audit['delay_seconds'],400)
        self.assertEqual(audit['event_id'],self.b.groups.find_event(GroupActor(manage=True),audit['event_id'])['event_id'])
        self.assertEqual(c.read(config['state'])['last_cycle']['events']['receipt_audits'],[audit])

    def test_missing_typed_batch_stays_pending_without_transport(self):
        from mesh_group_store import GroupStore
        self.b.graph['links']=[{'session':self.child,'ref':self.item,'until':None}]
        self.b.observe();self.b.observe(self.b.fact('second'))
        self.b.reserve(11)
        _,config=self.s.config();self.s.context(config,11)
        # Obtain the actual persisted IDs rather than relying on fixture default names.
        complete=[row['event'] for row in self.b.events()]
        self.assertEqual(len(complete),2)
        for batch in ([],complete[:1]):
            with self.subTest(found=len(batch)),patch.object(GroupStore,'event_batch',return_value=batch), \
                 patch('mesh_schedule_dispatch.native_transport',side_effect=AssertionError('unexpected transport')):
                report=self.s.cycle(config,12)
                self.assertEqual(report['schedules']['delivery']['status'],'pending')
                self.assertIn('typed result batch incomplete',report['schedules']['delivery']['reason'])
                self.assertEqual(self.b.store.show('events')['latest_run']['state'],'pending')
                self.assertEqual(self.b.store.show('events')['latest_run']['attempts'],0)

    def test_delivery_preserves_an_existing_receipt_reason(self):
        from mesh_group_store import GroupStore
        self.b.graph['links']=[{'session':self.child,'ref':self.item,'until':None}]
        at=datetime.fromtimestamp(10,timezone.utc).isoformat()
        observe_turn(self.b.fact(timestamp=at),self.b.catalog,self.b.graph,event_entries(self.b.store),self.b.groups,{},10)
        self.b.reserve(11)
        event=self.b.events()[0]['event']
        self.b.groups.event_receipt(GroupActor(manage=True),event['event_id'],'child-resumed')
        _,config=self.s.config();self.s.context(config,11)
        path=self.b.root/'event-snapshot.json';snapshot=c.read(path)
        snapshot.update(parents={self.child:[self.owner]},activity={self.owner:{'last_started':event['time']+1}});c.save(path,snapshot)
        with patch.object(GroupStore,'event_receipt',side_effect=AssertionError('receipt rewritten')):
            report=self.s.cycle(config,12)
        self.assertEqual(report['schedules']['delivery']['status'],'suppressed')
        self.assertEqual(self.b.events()[0]['event']['receipt_reason'],'child-resumed')

    def test_bridge_end_restarts_settling_in_the_actual_scan(self):
        self.b.graph['links']=[{'session':self.child,'ref':self.item,'until':None}]
        at=datetime.fromtimestamp(100,timezone.utc).isoformat()
        observe_turn(self.b.fact(timestamp=at),self.b.catalog,self.b.graph,event_entries(self.b.store),self.b.groups,{},100)
        def scan(now):
            return scan_events({**self.b.config,'event_settle_seconds':300},self.b.store,event_entries(self.b.store),self.b.groups,now,[],lambda ref:self.b.items[ref],catalog=self.b.catalog,
                activity={self.owner:{'last_started':50,'last_completed':400,'active':False}},parents=self.parents,relations={self.child:{self.owner:'bridge'}})
        self.assertEqual(scan(650),[])
        self.assertEqual(len(scan(700)),1)

    def test_first_controller_cycle_reads_only_post_registration_follow_backlog(self):
        log,config=self.s.config()
        self.register(children=True)
        self.s.context(config,20)
        path=self.b.root/'event-snapshot.json';snapshot=c.read(path);snapshot['parents']={self.child:[self.owner]};c.save(path,snapshot)
        def when(at):return datetime.fromtimestamp(at,timezone.utc).isoformat()
        log.write_text(json.dumps(self.b.fact('before',timestamp=when(9)))+'\n'+json.dumps(self.b.fact('after',timestamp=when(11)))+'\n')
        self.s.cycle(config,20,deliver=False)
        self.assertEqual([e['event_id'] for e in self.b.events()],['after'])
        self.assertEqual(c.read(config['state'])['projects']['example'].get('pending',{}),{})

    def test_cli_metadata_roundtrip_changes_no_claim_or_group(self):
        import contextlib,io,sys
        spec=importlib.util.spec_from_file_location('follow_cli',HERE.parent/'bin/mesh-follows.py')
        cli=importlib.util.module_from_spec(spec);spec.loader.exec_module(cli)
        before=json.dumps(self.b.catalog,sort_keys=True)
        def call(action,*extra):
            output=io.StringIO()
            with patch.object(sys,'argv',['follow',action,'--session',self.owner,'--state',str(self.b.store.root),*extra]), \
                 patch.object(cli.subprocess,'check_output',return_value=json.dumps(self.b.catalog)),contextlib.redirect_stdout(output):
                cli.main()
            return json.loads(output.getvalue())
        row=call('add','--item',self.item,'--children')
        self.assertTrue(call('list')[0]['active'])
        self.assertEqual(call('remove','--id',row['id']),{'removed':row['id']})
        self.assertEqual(call('list'),[])
        self.assertEqual(json.dumps(self.b.catalog,sort_keys=True),before)

    def test_resumed_child_is_rechecked_before_reserved_delivery(self):
        self.b.graph['links'] = [{'session': self.child, 'ref': self.item, 'until': None}]
        self.b.observe();self.b.reserve(11)
        _, config = self.s.config();self.s.context(config, 11)
        path = self.b.root/'event-snapshot.json';snapshot=c.read(path)
        snapshot['parents']={self.child:[self.owner]}
        snapshot['activity']={self.child:{'last_started':self.b.events()[0]['event']['time']+1}}
        c.save(path,snapshot)
        with patch('mesh_schedule_dispatch.native_transport',side_effect=AssertionError('unexpected transport')):
            report=self.s.cycle(config,12)
        self.assertEqual(report['schedules']['delivery']['status'],'suppressed')
        self.assertEqual(self.b.store.show('events')['latest_run']['attempts'],0)

    def test_c4_registry_failure_uses_same_stable_incident(self):
        log,config=self.s.config();self.s.context(config)
        self.s.cycle(config,10,deliver=False)
        log.write_text(json.dumps(self.b.fact())+'\n')
        with patch.object(c,'ScheduleStore',side_effect=OSError('unreadable registry')):
            report=self.s.cycle(config,20,deliver=False)
            self.assertEqual(report['input_hold']['held_facts'],1)
            report=self.s.cycle(config,920,deliver=False)
        self.assertEqual(report['input_hold']['state'],'alert')
        self.assertEqual(report['input_hold']['first_held_at'],20)
        self.s.context(config,921);self.s.cycle(config,921,deliver=False)
        self.assertEqual(c.read(config['state'])['input_hold']['state'],'clear')

    def test_first_outage_baseline_preserves_a_later_director_question(self):
        other='codex:99999999-9999-4999-8999-999999999999'
        self.b.catalog['sessions'].append({'sessionId':other,'claims':[]})
        log,config=self.s.config()
        log.write_text(json.dumps(self.b.fact('history',ref=other,kind='QUESTION'))+'\n')
        self.s.context(config,10)
        path=self.b.root/'event-snapshot.json';snapshot=c.read(path);snapshot['error']='down';c.save(path,snapshot)
        self.s.cycle(config,10,deliver=False)
        with log.open('ab') as output:
            output.write(b'{broken\n[]\n\xff\n')
            output.write((json.dumps(self.b.fact('new',ref=other,kind='QUESTION'))+'\n').encode())
        self.s.context(config,11);self.s.cycle(config,11,deliver=False)
        pending=c.read(config['state'])['projects']['example']['pending']
        self.assertEqual(len(pending),1)
        self.assertEqual(next(iter(pending.values()))['value']['event_id'],'new')
        retries=c.read(config['state'])['projects']['example']['pending_event_facts']
        self.assertEqual(len(retries),3)
        self.assertIn(b'\xff\n',[row['raw'].encode('utf-8','surrogateescape') for row in retries.values()])

    def test_follower_collection_failure_becomes_durable_snapshot_error(self):
        _, config = self.s.config()
        config['follower_config'] = 'isolated-follower.json'
        with patch.object(c, 'command', side_effect=OSError('collector unavailable')):
            c.collect(config, now=10)
        self.assertIn('follower collection failed', c.read(self.b.root/'event-snapshot.json')['error'])

    def test_c4_reports_preparation_outage_before_any_facts_are_seen(self):
        _, config = self.s.config()
        with patch.object(c, 'ScheduleStore', side_effect=OSError('registry unavailable')):
            first = self.s.cycle(config, 10, deliver=False)['input_hold']
            later = self.s.cycle(config, 910, deliver=False)['input_hold']
        self.assertEqual(first['state'], 'holding')
        self.assertEqual(later['state'], 'alert')
        self.assertEqual(later['held_facts'], 0)
        self.assertEqual(later['first_blocked_at'], 10)
        self.s.context(config, 911)
        self.assertEqual(self.s.cycle(config, 911, deliver=False)['input_hold']['state'], 'clear')

    def test_alarm_projection_stays_readable_when_controller_state_is_large(self):
        _,config=self.s.config();self.s.context(config)
        c.save(config['state'],{'projects':{'example':{'pending':{'large':{'kind':'event','value':'x'*1100000}}}}})
        self.s.cycle(config,11,deliver=False)
        projection=self.b.root/'controller-alarm-state.json'
        self.assertGreater(Path(config['state']).stat().st_size,1048576)
        self.assertLess(projection.stat().st_size,1024)
        self.assertEqual(c.read(projection)['last_cycle']['at'],11)
        self.assertEqual(c.read(projection)['input_hold']['state'],'clear')

    def test_c4_stable_count_threshold_and_clear_on_recovery(self):
        log, config = self.s.config()
        self.s.context(config)
        self.s.cycle(config, 10, deliver=False)
        log.write_text(''.join(json.dumps(self.b.fact(str(i)))+'\n' for i in range(100)))
        c.save(self.b.root/'event-snapshot.json', {'error': 'outage', 'created_at': 11})
        first = self.s.cycle(config, 11, deliver=False)['input_hold']
        self.assertEqual(first['state'], 'holding');self.assertEqual(first['held_facts'], 100)
        later = self.s.cycle(config, 911, deliver=False)['input_hold']
        self.assertEqual(later['state'], 'alert');self.assertEqual(later['held_facts'], 100)
        self.assertEqual(later['first_held_at'], 11)
        self.s.context(config, 912)
        self.s.cycle(config, 912, deliver=False)
        self.assertEqual(c.read(config['state'])['input_hold']['state'], 'clear')


if __name__ == '__main__':unittest.main()
