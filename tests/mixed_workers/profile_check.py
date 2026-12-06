"""Check actual ACP session identity and finalized DBs, not just worker exit codes."""

import json
import sqlite3

from worker_profiling import report_measurements


def verify(tmp, task, bundle, manager_rc, workers):
    store = tmp / 'profiler'
    expected = {'pbench-worker1': 'copilot-cli', 'pbench-worker2': 'codex'}
    assert manager_rc == 0
    status = report_measurements({task: str(store)}, expected, 0, manager_rc, bundle / 'worker/agent-profiler')[task]
    assert status['recording_verified'], status
    dbs = set(store.glob('recordings/*/*/recording.sqlite'))
    assert len(dbs) == 2
    for (name, provider), worker in zip(expected.items(), workers, strict=True):
        [boot] = status['workers'][name]
        assert all(m['valid_frames'] > 0 for segment in boot['coverage'] for m in segment['metrics'].values()), boot['coverage']
        worker['full_metric_coverage'] = all(c['complete'] for c in boot['coverage'])
        refs = boot['recordings']
        assert len(refs) == 2 and len({r['session'] for r in refs}) == 1, refs
        folder = store / 'recordings' / provider / refs[0]['session']
        dbs.remove(folder / 'recording.sqlite')
        for file in ('recording.sqlite', 'analysis.sqlite'):
            with sqlite3.connect((folder / file).as_uri()+'?mode=ro', uri=True) as db:
                assert db.execute('pragma quick_check').fetchone() == ('ok',)
                if file == 'recording.sqlite':
                    session = json.loads(db.execute('select data from session').fetchone()[0])
                    assert (session['provider'], session['native_id']) == (provider, worker['session']), session
                    segments = {row[0] for row in db.execute('select id from segments')}
                    assert segments == {r['segment'] for r in refs}
                    calls = dict(db.execute("""select s.id,count(*) from llm_calls c join segments s on s.key=c.segment
                                             where c.end_event!='' and c.ended>=c.started and c.ambiguous=0 group by s.id"""))
                    assert [calls.get(r['segment']) for r in refs] == [2, 1], (provider, calls)
                    worker['completed_llm_calls'] = sum(calls.values())
                    if provider == 'codex':
                        # Fresh registrations use native hooks, not an OTLP exporter.
                        # Both turns and the resumed turn must belong to this recording.
                        hooks = db.execute("""select json_extract(envelope,'$.session'),
                            json_extract(envelope,'$.segment'), json_extract(envelope,'$.llm.phase'), count(*)
                            from event_records where json_extract(envelope,'$.source')='codex:native-hook'
                            and json_extract(envelope,'$.llm.phase') in ('start','end') group by 1,2,3""")
                        assert set(hooks) == {(r['session'], r['segment'], phase, n)
                                             for r, n in zip(refs, (2, 1), strict=True)
                                             for phase in ('start', 'end')}
    assert not dbs
