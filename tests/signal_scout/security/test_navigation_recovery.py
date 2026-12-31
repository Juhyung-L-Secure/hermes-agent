from __future__ import annotations

import importlib
import json
import logging
from collections.abc import Iterable
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from tests.signal_scout.support.unit_browser import is_action_failure, navigation, page_transport, transport

if TYPE_CHECKING:
    from scout_runtime.browser._cdp import _CDP, _DocumentKey, _NavigationOutcome, _ObservedEffect, _Page
    from scout_runtime.browser.session import _FrameScan

    from tests.signal_scout.support.model import JsonObject
    from tests.signal_scout.support.unit_browser import BrowserBoundary, InvokeEffect

cdp_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser._cdp')
session_module = importlib.import_module('plugins.signal-scout.scout_runtime.browser.session')


def reply(number: int = 1, **result: object) -> JsonObject:
    return {'id':number,'sessionId':'owned','result':{'frameId':'root',**result}}


def load(loader: str = 'current', **params: object) -> JsonObject:
    return {'sessionId':'owned','method':'Page.lifecycleEvent',
            'params':{'frameId':'root','name':'DOMContentLoaded','loaderId':loader,**params}}


@pytest.mark.parametrize('before', [True, False])
def test_AG_008_reply_pins_loader_despite_old_same_root_events(before: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    old = [reply(99, loaderId='old'), load('old'),
        {'sessionId':'owned','method':'Page.frameNavigated',
         'params':{'frame':{'id':'root','loaderId':'old'},'type':'BackForwardCacheRestore'}},
        {'sessionId':'owned','method':'Page.navigatedWithinDocument','params':{'frameId':'root'}},
        {**load(),'sessionId':'other'}, load(frameId='child')]
    messages = old + [load(),reply(loaderId='current')] if before else [reply(loaderId='current')] + old + [load()]
    cdp, sent = transport(messages)
    received=[];native=cdp.connection.recv
    def receive(*, timeout: float) -> str:
        raw = native(timeout=timeout)
        assert isinstance(raw, str)
        received.append(json.loads(raw))
        return raw
    monkeypatch.setattr(cdp.connection, 'recv', receive)
    assert navigation(cdp, 'http://public.test/original', 'owned', 'root').value == 'ready'
    assert received==messages
    assert sent == [{'id':1,'sessionId':'owned','method':'Page.navigate','params':{'url':'http://public.test/original'}}]


@pytest.mark.parametrize('events,loader', [
    ([load('old')], 'current'),
    ([load('old')], 'old'),
    ([load()], 'old'),
    ([load(frameId='child')], 'current'),
    ([{**load(), 'sessionId': 'other'}], 'current'),
    ([{'sessionId': 'owned', 'method': 'Page.navigatedWithinDocument',
       'params': {'frameId': 'root'}}], 'current'),
    ([{'sessionId': 'owned', 'method': 'Page.frameNavigated',
       'params': {'frame': {'id': 'root', 'loaderId': 'old'}, 'type': 'BackForwardCacheRestore'}}], 'old'),
])
@pytest.mark.parametrize('before_ack', [True, False])
def test_AG_008_old_events_cannot_finish_acknowledged_load(
    events: list[JsonObject], loader: str, before_ack: bool
) -> None:
    ack = reply(loaderId='current')
    cdp, sent = transport([*events, ack] if before_ack else [ack, *events])
    assert navigation(cdp, loader=loader).value == 'observation_timeout'
    assert [item['method'] for item in sent] == ['Page.navigate']


def test_AG_008_SR_022_observation_deadline_is_not_missing_command_reply(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cdp,_=transport([reply(loaderId='current')])
    with caplog.at_level(logging.INFO):
        assert navigation(cdp).value=='observation_timeout'
    record,=[row for row in caplog.records if row.name==cdp_module.__name__ and 'Browser observation deadline' in row.getMessage()]
    assert record.exc_info is None and record.levelno == logging.INFO
    assert 'response_received=True' in record.getMessage() and 'wait_state=document_observation' in record.getMessage()


@pytest.mark.parametrize('result,expected', [({},'same_document'),
    ({'frameId': 'other'}, 'unconfirmed'),
    ({'frameId': 'other', 'loaderId': 'current'}, 'observation_timeout'),
    ({'errorText':'net::ERR_NAME_NOT_RESOLVED'},'loading_error'),
    ({'errorText':'net::ERR_ABORTED','isDownload':True},'download_denied'),
    ({'errorText':'net::ERR_ABORTED','isDownload':False},'loading_error')])
def test_AG_008_native_navigation_facts(result: JsonObject, expected: str) -> None:
    messages = [reply(**result)]
    if 'loaderId' in result:
        messages.append(load(frameId=result['frameId']))
    cdp, _ = transport(messages)
    assert navigation(cdp, 'http://public.test/', 'owned', 'root').value == expected


@pytest.mark.parametrize('messages,error', [([],TimeoutError),
    ([reply(99,loaderId='old'),load('old')],TimeoutError),
    ([reply(loaderId=None)],ValueError), ([reply(loaderId=12)],ValueError),
    ([{'id':1,'sessionId':'other','result':{'frameId':'root','loaderId':'new'}}],ValueError),
    ([{'id': 1, 'sessionId': 'owned', 'result': {}}], ValueError),
    ([reply(frameId='')], ValueError), ([reply(frameId=42)], ValueError),
    ([reply(loaderId='')], ValueError), ([reply(errorText=False)], ValueError),
    ([reply(errorText='')], ValueError), ([reply(isDownload=True)], ValueError),
    ([reply(exceptionDetails={'text': 'unexpected response'})], ValueError),
    ([reply(errorText='native',isDownload='true')],ValueError),
    ([reply(loaderId='new'),load(loaderId=None)],ValueError),
    ([reply(loaderId='new'),reply(loaderId='different')],ValueError),
    ([{'id':1,'sessionId':'owned','error':{'code':-32601,'message':'unsupported'}}],cdp_module._ProtocolError)])
def test_AG_008_unacknowledged_or_malformed_navigation_has_no_completed_effect(
    messages: list[JsonObject], error: type[Exception]
) -> None:
    cdp, sent = transport(messages)
    with pytest.raises(error):
        navigation(cdp, 'http://public.test/', 'owned', 'root')
    assert [item['method'] for item in sent] == ['Page.navigate']


def test_AG_008_sequential_attempt_ignores_late_previous_reply_and_load(monkeypatch: pytest.MonkeyPatch) -> None:
    cdp, sent = transport([reply(loaderId='old')])
    assert navigation(cdp, 'http://public.test/', 'owned', 'root').value == 'observation_timeout'
    messages=[reply(loaderId='old'),load('old'),reply(2,loaderId='new'),load('old'),load('new')]
    pending = iter(messages);received=[]
    def receive(**_: object) -> str:
        value=next(pending);received.append(value);return json.dumps(value)
    monkeypatch.setattr(cdp.connection, 'recv', receive)
    assert navigation(cdp, 'http://public.test/', 'owned', 'root', loader='new').value == 'ready'
    assert received==messages
    assert [item['id'] for item in sent] == [1,2]


def observed(outcome: _NavigationOutcome, page: _Page) -> _ObservedEffect:
    return cdp_module._ObservedEffect(outcome, 'unknown', page, 5, 5)


def recovery_boundary(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, outcomes: Iterable[str | Exception],
    retries: int = 1,
) -> JsonObject:
    boundary.session._navigation_retries = retries
    boundary.session._cdp = transport()[0]
    boundary.browser.verify_control = lambda: None
    monkeypatch.setattr(boundary.session, '_frames', lambda _: session_module._FrameScan({'root':SimpleNamespace(parent=None,session='owned')}))
    monkeypatch.setattr(boundary.session, '_inspect_snapshot', lambda _: '- heading "Current incomplete observation"')
    key = cdp_module._DocumentKey('owned', 'root', 'current', 2)
    monkeypatch.setattr(boundary.session, '_page', lambda target: cdp_module._Page(key,
        boundary.session._inspect_snapshot(target), 'http://public.test/current', 'loading'))
    pending = iter(outcomes)
    def execute(action: str, args: dict[str, str], invoke: InvokeEffect) -> _ObservedEffect:
        def effect() -> _ObservedEffect:
            boundary.calls.append(("execute",deepcopy(args)))
            boundary.effects.append((action,deepcopy(args)))
            value = next(pending)
            if isinstance(value,Exception):
                raise value
            assert boundary.session._authority is not None
            boundary.session._authority.action_acknowledged = True
            outcome = cdp_module._NavigationOutcome(value)
            if outcome is cdp_module._NavigationOutcome.SAME_DOCUMENT:
                state = cdp_module._PageState(key, args['url'], 'complete')
                return cdp_module._ObservedEffect(outcome, 'same', state, 5, 0.125)
            return observed(outcome, boundary.session._navigation_page(boundary.session._cdp))
        value = invoke(effect)
        if boundary.session._cdp is None:
            raise session_module.BrowserFailure('Browser control unavailable.')
        return value
    monkeypatch.setattr(boundary.session, '_execute', execute)
    return {'action':'navigate','args':{'url':'http://public.test/original'},'activity':'Inspect original'}


@pytest.mark.parametrize('retries', [0,1,4])
def test_AG_008_timeout_returns_first_observation_without_retry(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, retries: int
) -> None:
    request = recovery_boundary(boundary,monkeypatch,['observation_timeout']*(retries+1),retries)
    snapshots=[]
    def snapshot(target: str) -> str:
        snapshots.append(target)
        return f'- heading "Navigation observation {len(snapshots)}"'
    monkeypatch.setattr(boundary.session, '_inspect_snapshot', snapshot)
    result=boundary.session.dispatch(request)
    assert result['status']=='incomplete' and result['execution_started'] is True
    assert result['data']['snapshot']=='- heading "Navigation observation 1"'
    assert result['data']['target_id']=='owned-page'
    assert result['reason']=='Browser document observation deadline reached after 5 seconds.'
    assert result['data']['observation']['state']=='observation_timeout'
    assert snapshots==['owned-page']
    assert boundary.effects==[('navigate',{'url':'http://public.test/original'})]
    assert [item[0] for item in boundary.calls]==['execute']
    assert not boundary.closed and boundary.browser.ready


@pytest.mark.parametrize('retries', [0,1,4])
def test_AG_008_configured_budget_exhausts_with_current_ax(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, retries: int
) -> None:
    request = recovery_boundary(boundary,monkeypatch,['loading_error']*(retries+1),retries)
    result = boundary.session.dispatch(request)
    assert result['status']=='incomplete' and result['execution_started'] is True
    assert result['reason']=='Browser navigation reported a loading error.'
    assert result['data']['snapshot']=='- heading "Current incomplete observation"'
    assert result['data']['target_id']=='owned-page'
    assert result['data']['requested_url']=='http://public.test/original'
    assert boundary.effects == [('navigate',{'url':'http://public.test/original'})]*(retries+1)
    assert [item[0] for item in boundary.calls] == ['execute']*(retries+1)
    assert not boundary.closed and boundary.browser.ready


def test_AG_008_load_error_then_timeout_returns_timeout_observation(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    request=recovery_boundary(boundary,monkeypatch,['loading_error','observation_timeout','ready'],4)
    snapshots=[]
    def snapshot(target: str) -> str:
        snapshots.append(target)
        return f'- heading "Navigation observation {len(snapshots)}"'
    monkeypatch.setattr(boundary.session, '_inspect_snapshot', snapshot)
    result=boundary.session.dispatch(request)
    assert result['status']=='incomplete' and result['execution_started'] is True
    assert result['data']['snapshot']=='- heading "Navigation observation 2"'
    assert result['data']['observation']['state']=='observation_timeout'
    assert snapshots==['owned-page','owned-page']
    assert boundary.effects==[('navigate',{'url':'http://public.test/original'})]*2
    assert [item[0] for item in boundary.calls]==['execute']*2
    assert not boundary.closed and boundary.browser.ready


@pytest.mark.parametrize('failure', ['snapshot','frames','control','missing_connection','changed_connection',
    'interrupt_before','interrupt_after','connection_after','browser_after'])
def test_AG_008_timeout_observation_distinguishes_control_loss_and_terminal_identity(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from tools.context import set_interrupt
    request=recovery_boundary(boundary,monkeypatch,['observation_timeout','ready'],4)
    native_execute=boundary.session._execute
    def broken(*args: object) -> None:
        raise OSError('private observation failure')
    def snapshot(target: str) -> str:
        if failure=='snapshot': broken()
        if failure=='interrupt_after': set_interrupt(True)
        if failure=='connection_after': monkeypatch.setattr(boundary.session, '_cdp', object())
        if failure=='browser_after': boundary.browser.failed=True
        return '- heading "Must not return unverified observation"'
    monkeypatch.setattr(boundary.session, '_inspect_snapshot', snapshot)
    def execute(action: str, args: dict[str, str], invoke: InvokeEffect) -> _ObservedEffect:
        result = native_execute(action, args, invoke)
        assert isinstance(result, cdp_module._ObservedEffect)
        if failure=='frames': monkeypatch.setattr(boundary.session, '_page', broken)
        if failure=='control': boundary.browser.verify_control=broken
        if failure=='missing_connection': boundary.session._cdp=None
        if failure=='changed_connection': monkeypatch.setattr(boundary.session, '_cdp', object())
        if failure=='interrupt_before': set_interrupt(True)
        return observed(result.outcome, boundary.session._navigation_page(connection))
    connection=boundary.session._cdp
    monkeypatch.setattr(boundary.session,'_execute',execute)
    result=boundary.session.dispatch(request)
    recoverable = failure not in {'interrupt_before', 'interrupt_after', 'browser_after'}
    assert result['status'] == ('incomplete' if recoverable else 'fatal')
    assert result['execution_started'] is True and 'private' not in repr(result)
    assert boundary.effects == [('navigate', {'url':'http://public.test/original'})]
    if recoverable:
        assert result['data']['failure']['kind'] == ('ownership' if failure in {'missing_connection','changed_connection','connection_after'} else 'control_lost')
        assert result['data']['capture']['state'] == 'unavailable'
        assert not boundary.closed and boundary.browser.ready
        if failure in {'missing_connection','changed_connection','connection_after'}:
            return
        boundary.browser.verify_control = lambda: None
        monkeypatch.setattr(boundary.session, '_inspect_snapshot', lambda _: '- heading "Fresh after control feedback"')
        monkeypatch.setattr(boundary.session, '_page', lambda _: cdp_module._Page(
            cdp_module._DocumentKey('owned','root','current',2),
            '- heading "Fresh after control feedback"', 'http://public.test/current', 'complete'))
        boundary.session._execute = native_execute
        continued = boundary.session.dispatch(request)
        assert continued['status'] == 'success'
        assert continued['data']['snapshot'] == '- heading "Fresh after control feedback"'
        assert len(boundary.effects) == 2
    else:
        assert result['data'] == {} and boundary.closed == [True]
        assert boundary.session.dispatch(request) == {**result, 'execution_started':False}
        assert len(boundary.effects) == 1 and boundary.closed == [True]


@pytest.mark.parametrize('action,args', [('click',{'ref':'@s1'}),('type',{'ref':'@s1','text':'hello'}),
    ('keypress',{'key':'Enter'}),('back',{}),('scroll',{'direction':'down'}),('snapshot',{})])
def test_AG_008_other_action_errors_never_retry(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, action: str, args: JsonObject
) -> None:
    request=recovery_boundary(boundary,monkeypatch,[TimeoutError('native deadline')])
    request.update(action=action,args=args)
    result=boundary.session.dispatch(request)
    assert result['status']=='incomplete' and result['execution_started'] is True
    assert result['data']['failure']['kind']=='command_timeout'
    assert boundary.effects==[(action,args)] and not boundary.closed


@pytest.mark.parametrize('outcome', ['ready','same_document','download_denied'])
def test_AG_008_first_complete_attempt_returns_without_retry(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    request=recovery_boundary(boundary,monkeypatch,[outcome])
    result=boundary.session.dispatch(request)
    assert result['status']=='success' and result['reason'] is None and result['execution_started'] is True
    assert result['data']['target_id']=='owned-page'
    if outcome=='same_document':
        assert 'snapshot' not in result['data']
        assert result['data']['observation']['document_relation']=='same'
    else:
        assert result['data']['snapshot']=='- heading "Current incomplete observation"'
    assert result['data']['observation']['state']==outcome
    assert len(boundary.effects)==1 and [item[0] for item in boundary.calls]==['execute']


def test_AG_008_same_document_retry_preserves_incomplete_observation(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = recovery_boundary(boundary, monkeypatch, ['loading_error', 'same_document', 'ready'], retries=2)
    url = 'http://public.test/original#section'
    request['args'] = {'url': url}
    key = cdp_module._DocumentKey('owned', 'root', 'current', 2)
    pages = iter([
        cdp_module._Page(key, 'Initial loading error', 'http://public.test/original', 'loading'),
        cdp_module._Page(key, 'Still on the original page', url, 'complete'),
    ])
    monkeypatch.setattr(boundary.session, '_page', lambda _: next(pages))
    result = boundary.session.dispatch(request)
    assert result['status'] == 'incomplete' and result['execution_started'] is True
    assert result['reason'] == 'Browser navigation recovery did not establish document readiness.'
    assert boundary.effects == [('navigate', {'url': url})] * 2
    assert result['data']['requested_url'] == url
    assert result['data']['snapshot'] == 'Still on the original page'
    assert result['data']['target_id'] == 'owned-page'
    assert result['data']['observation'] == {
        'state': 'same_document', 'document_relation': 'same', 'url': url, 'ready_state': 'complete',
        'commands_acknowledged': True, 'action_completed': False, 'timeout_seconds': 5, 'elapsed_seconds': 0.125,
    }


def test_AG_008_later_execution_failure_preserves_aggregate_started(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch
) -> None:
    request=recovery_boundary(boundary,monkeypatch,['loading_error',OSError('private transport')])
    result=boundary.session.dispatch(request)
    assert result['status']=='incomplete' and result['execution_started'] is True
    assert result['data']['failure']['kind']=='control_lost'
    assert len(boundary.effects)==2 and not boundary.closed


def test_AG_008_required_retry_setting_has_no_missing_key_default(tmp_path: Path) -> None:
    from tests.signal_scout.support.unit_browser import settings,CONFIG
    import yaml
    config=settings.load_settings(CONFIG)
    del config['browser']['navigation_retries']
    target=tmp_path/'config.yaml'
    target.write_text(yaml.safe_dump(config))
    with pytest.raises(ValueError,match='Invalid Scout operating settings.'):
        settings.load_settings(target)


def test_AG_008_document_ready_does_not_wait_for_pending_image_load() -> None:
    cdp, sent = transport([reply(loaderId='current'), load(name='DOMContentLoaded')])
    assert navigation(cdp, 'http://public.test/stalled-image', 'owned', 'root').value == 'ready'
    assert len(sent) == 1


def effect_observation(
    cdp: _CDP, *, methods: tuple[str, ...] = ('Input.dispatchMouseEvent', 'Input.dispatchMouseEvent'),
    inspect_key: _DocumentKey | None = None, capture_key: _DocumentKey | None = None, interaction: bool = True,
) -> _ObservedEffect:
    baseline=cdp_module._DocumentKey('owned','root','baseline',1)
    key=inspect_key or cdp_module._DocumentKey('owned','root','current',2)
    def effect() -> None:
        for method in methods:
            cdp.command(method, {}, 'owned')
    return cdp.observe(effect, baseline, lambda: key,
        lambda: cdp_module._Page(capture_key or key, '- heading "Visible"','http://public.test/current','interactive'),
        interaction=interaction)


@pytest.mark.parametrize('events_first', [False, True])
@pytest.mark.parametrize('order,expected', [
    ('start commit history ready', 'ready'),
    ('start commit ready history', 'ready'),
    ('start commit history', 'observation_timeout'),
    ('history', 'same_document'),
])
def test_AG_008_history_changes_use_the_selected_documents_readiness(
    order: str, expected: str, events_first: bool,
) -> None:
    events = {
        'start': {'sessionId': 'owned', 'method': 'Page.frameStartedNavigating',
                  'params': {'frameId': 'root', 'loaderId': 'current'}},
        'commit': {'sessionId': 'owned', 'method': 'Page.frameNavigated',
                   'params': {'frame': {'id': 'root', 'loaderId': 'current'}}},
        'history': {'sessionId': 'owned', 'method': 'Page.navigatedWithinDocument', 'params': {'frameId': 'root'}},
        'ready': load(),
    }
    packets = [events[name] for name in order.split()]
    replies = [{'id': i, 'sessionId': 'owned', 'result': {}} for i in (1, 2)]
    cdp, sent = transport(packets + replies if events_first else replies + packets,
                          receive_error=AssertionError('Unexpected wait') if order == 'history' else None)
    key = cdp_module._DocumentKey('owned', 'root', 'baseline', 1) if order == 'history' else None
    result = effect_observation(cdp, inspect_key=key)
    assert result.outcome.value == expected
    assert result.document_relation == ('same' if order == 'history' else 'changed')
    assert [row['method'] for row in sent] == ['Input.dispatchMouseEvent'] * 2


@pytest.mark.parametrize('kind', ['missing','wrong_session','error','duplicate','invalid_result'])
@pytest.mark.parametrize('method', ['Input.dispatchMouseEvent','Input.dispatchKeyEvent'])
def test_AG_008_compound_input_requires_every_ack_even_after_ready(kind: str, method: str) -> None:
    messages=[load(), {'sessionId':'owned','method':'Page.frameStartedNavigating',
        'params':{'frameId':'root','loaderId':'current'}},
        {'sessionId':'owned','method':'Page.frameNavigated','params':{'frame':{'id':'root','loaderId':'current'}}},
        {'id':1,'sessionId':'owned','result':{}}]
    messages += {'missing':[], 'wrong_session':[{'id':2,'sessionId':'other','result':{}}],
        'error':[{'id':2,'sessionId':'owned','error':{'code':-32601,'message':'unsupported'}}],
        'duplicate':[{'id':1,'sessionId':'owned','result':{}}],
        'invalid_result':[{'id':2,'sessionId':'owned','result':None}]}[kind]
    cdp,sent=transport(messages)
    with pytest.raises((TimeoutError,ValueError,cdp_module._ProtocolError)):
        effect_observation(cdp,methods=(method,method))
    assert [item['id'] for item in sent]==[1,2] and cdp._observation is None


@pytest.mark.parametrize('started,actual,captured,expected', [
    (True,'current','current','ready'), (False,'current','current','observation_timeout'),
    (True,'baseline','baseline','observation_timeout'),
    (True,'current','different','unconfirmed'),
])
def test_AG_008_successor_lineage_and_final_capture_must_match(
    started: bool, actual: str, captured: str, expected: str
) -> None:
    events: list[JsonObject] = []
    if started:
        events.append({'sessionId':'owned','method':'Page.frameStartedNavigating',
            'params':{'frameId':'root','loaderId':'current'}})
    events += [{'sessionId':'owned','method':'Page.frameNavigated',
        'params':{'frame':{'id':'root','loaderId':'current'}}}, load(),
        {'id':1,'sessionId':'owned','result':{}},{'id':2,'sessionId':'owned','result':{}}]
    cdp,_=transport(events)
    key=lambda loader: cdp_module._DocumentKey('owned','root',loader,1 if loader=='baseline' else 2)
    result=effect_observation(cdp,inspect_key=key(actual),capture_key=key(captured))
    assert result.outcome.value==expected and result.page.key==key(captured)


def test_AG_008_interaction_current_page_uses_short_interval_and_never_replays(monkeypatch: pytest.MonkeyPatch) -> None:
    baseline=cdp_module._DocumentKey('owned','root','baseline',1)
    cdp,sent=transport([{'id':1,'sessionId':'owned','result':{}},{'id':2,'sessionId':'owned','result':{}}])
    waits=[];native=cdp.connection.recv
    def receive(*, timeout: float) -> str:
        waits.append(timeout)
        raw = native(timeout=timeout)
        assert isinstance(raw, str)
        return raw
    monkeypatch.setattr(cdp.connection, 'recv', receive)
    result=effect_observation(cdp,inspect_key=baseline,capture_key=baseline)
    assert result.outcome.value=='current' and 0 < waits[-1] <= .25
    assert len(sent)==2


def test_AG_008_final_ack_anchors_one_absolute_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    clock=[0.0];waits=[]
    cdp,sent=transport()
    monkeypatch.setattr(cdp_module,'time',SimpleNamespace(monotonic=lambda:clock[0]))
    messages=[{'id':1,'sessionId':'owned','result':{}},load(),
        {'id':2,'sessionId':'owned','result':{}},{'method':'unrelated','params':{}},
        {'sessionId':'owned','method':'Page.frameStartedNavigating','params':{'frameId':'root','loaderId':'current'}},
        {'method':'unrelated','params':{}}]
    pending=iter(zip([10.0,11.0,20.0,20.1,20.2,24.9],messages))
    def receive(*, timeout: float) -> str:
        waits.append((clock[0],timeout))
        try: tick,message=next(pending)
        except StopIteration:
            clock[0]=25.0;raise TimeoutError('observation')
        clock[0]=tick;return json.dumps(message)
    monkeypatch.setattr(cdp.connection, 'recv', receive)
    result=effect_observation(cdp)
    assert result.outcome.value=='observation_timeout' and len(sent)==2
    assert waits[3]==(20.0,.25)
    assert waits[-1][0]+waits[-1][1]==25.0
    assert result.elapsed==5 and cdp._observation is None


def test_AG_008_SR_022_native_metadata_correlates_without_raw_packets(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    cdp,_=transport([{'sessionId':'owned','method':'Page.javascriptDialogOpening',
        'params':{'type':'alert','message':'private-dialog-marker'}},reply(loaderId='current'),load()])
    monkeypatch.setattr(cdp.connection, 'local_address', ('172.30.242.3',43210), raising=False)
    monkeypatch.setattr(cdp.connection, 'remote_address', ('172.30.242.4',9223), raising=False)
    with caplog.at_level(logging.INFO):
        assert navigation(cdp).value=='ready'
    for token in ['utc=','43210','9223','id=1','session=owned','frame=root','loader=current','DOMContentLoaded','type=alert']:
        assert token in caplog.text
    assert 'private-dialog-marker' not in caplog.text


@pytest.mark.parametrize('changed', [False,True])
def test_AG_008_page_capture_binds_ax_url_readiness_to_one_document(changed: bool) -> None:
    browser=SimpleNamespace(failed=False)
    adapter=session_module.BrowserSession(browser)
    def frame(document: int) -> dict[str, SimpleNamespace]:
        return {'root':SimpleNamespace(target='tab',session='owned',loader='current',document=document,parent=None)}
    pending=iter([frame(2),frame(3 if changed else 2)])
    adapter._frames=lambda _: session_module._FrameScan(next(pending))
    calls=[]
    def accessibility(scan: _FrameScan) -> dict[str, list[JsonObject]]:
        calls.append(('tab',scan.frames['root'].document));return {}
    adapter._accessibility=accessibility
    adapter._snapshot_text=lambda *args: '- heading "Coherent AX"'
    adapter._evaluate=lambda *args, **kwargs: {'value':{'url':'http://public.test/current','readyState':'loading'}}
    if changed:
        with pytest.raises(session_module.BrowserFailure,match='Browser document changed during observation.'):
            adapter._page('tab')
        assert not browser.failed
    else:
        page=adapter._page('tab')
        assert page.snapshot=='- heading "Coherent AX"' and page.url=='http://public.test/current'
        assert page.key==cdp_module._DocumentKey('owned','root','current',2) and page.ready_state=='loading'
        assert not browser.failed
    assert calls==[('tab',2)]


def test_AG_008_long_replay_instrumentation_installs_against_current_private_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util
    import sys
    from pathlib import Path
    import httpx
    monkeypatch.setitem(sys.modules,'inference_helpers',SimpleNamespace(
        _review_case=lambda *args: None,
        _message=lambda *args: None,_reply=lambda *args: None,_result=lambda *args: None,_tool=lambda *args: None))
    monkeypatch.setattr(httpx.Client,'send',httpx.Client.send)
    spec=importlib.util.spec_from_file_location('scout_replay_instrumentation',
        Path(__file__).parents[1]/'support'/'inactivity_fixture.py')
    assert spec is not None and spec.loader is not None
    replay = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules,spec.name,replay)
    spec.loader.exec_module(replay)
    NativeBrowser = importlib.import_module('plugins.signal-scout.scout_runtime.browser.generation').NativeBrowser
    monkeypatch.setattr(replay,'_installed',False)
    events: list[tuple[str, JsonObject]] = []
    monkeypatch.setattr(replay,'observe',lambda event,**values: events.append((event,values)))
    monkeypatch.setattr(replay,'state',lambda *args,**kwargs: {})
    monkeypatch.setattr(NativeBrowser,'close',NativeBrowser.close)
    native_command=cdp_module._CDP.command;native_observe=cdp_module._CDP.observe
    monkeypatch.setattr(cdp_module._CDP,'command',native_command)
    monkeypatch.setattr(cdp_module._CDP,'observe',native_observe)
    monkeypatch.setattr(session_module.BrowserSession,'request',session_module.BrowserSession.request)
    replay.install_observers()
    NativeBrowser('ws://owned-offline').close()
    assert [name for name, _ in events if name.startswith('native-cleanup-')] == [
        'native-cleanup-start', 'native-cleanup-end']
    cdp,_=transport([reply(loaderId='current'),load()])
    assert navigation(cdp).value=='ready' and cdp.observation_timeout==60
    observations=[(event,values) for event,values in events if event.startswith('document-observ')]
    assert [event for event,_ in observations]==['document-observation-start','document-observed']
    assert all(values['explicit'] is True for _,values in observations)
    assert observations[-1][1]['outcome']=='ready'


@pytest.mark.parametrize('messages', [[reply(loaderId='current'), load()], [reply()]])
@pytest.mark.parametrize('document,url', [(3, 'http://public.test/current'), (2, 'about:blank')])
def test_AG_008_ready_loader_cannot_certify_another_backend_document(
    messages: list[JsonObject], document: int, url: str
) -> None:
    cdp, sent = transport(messages)
    inspected = cdp_module._DocumentKey('owned', 'root', 'current', 2)
    captured = cdp_module._DocumentKey('owned', 'root', 'current', document)
    args = {'url': 'http://public.test/current'}
    result = cdp.observe(lambda: cdp.command('Page.navigate', args, 'owned'), 'owned', lambda: inspected,
        lambda: cdp_module._Page(captured, '- heading "Observed"', url, 'complete'), explicit=True)
    assert result.outcome.value == 'unconfirmed' and result.page.key == captured
    assert result.document_relation == 'unknown'
    assert [row['params'] for row in sent] == [args]


@pytest.mark.parametrize('navigated,requested_suffix,url,expected', [
    ('child', '?q=1#section', 'http://public.test/current?q=1#section', 'success'),
    ('root', '?q=1#section', 'http://public.test/current?q=1#section', 'incomplete'),
    ('child', '?q=1#section', 'http://public.test/current?q=1#old', 'incomplete'),
    ('child', '?q=1#section', 'http://other.test/current?q=1#section', 'incomplete'),
    ('child', '?q=1#section', 'http://public.test/current?q=2#section', 'incomplete'),
    ('child', '?q=1#section', 'http://public.test//current?q=1#section', 'incomplete'),
    ('child', '?', 'http://public.test/current', 'incomplete'),
    ('child', '#', 'http://public.test/current', 'incomplete'),
    ('child', '?#', 'http://public.test/current', 'incomplete'),
    ('child', '?', 'http://public.test/current#', 'incomplete'),
    ('child', '?#section?', 'http://public.test/current#section?', 'incomplete'),
    ('child', '?#', 'http://public.test/current?#', 'success'),
])
def test_AG_008_same_document_requires_matching_root_and_requested_url(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    navigated: str, requested_suffix: str, url: str, expected: str,
) -> None:
    gate = boundary.session
    del gate._execute
    monkeypatch.setattr(cdp_module, 'time', SimpleNamespace(monotonic=lambda: 10.0))
    loader = 'new' if navigated == 'root' else 'current'
    gate._cdp, sent = page_transport([
        reply(3),
        {'sessionId': 'owned', 'method': 'Page.frameNavigated',
         'params': {'frame': {'id': navigated, 'loaderId': 'new'}}},
        {'id': 4, 'sessionId': 'owned', 'result': {
            'frameTree': {'frame': {'id': 'root', 'loaderId': loader}}}},
    ], receive_error=AssertionError('Unexpected wait after same-document reply'))
    def frames(tab: str, *, root_only: bool) -> _FrameScan:
        frame = gate._command('Page.getFrameTree', session='owned')['frameTree']['frame']
        return session_module._FrameScan({frame['id']: SimpleNamespace(
            parent=None, session='owned', loader=frame['loaderId'], document=2)})
    monkeypatch.setattr(gate, '_frames', frames)
    key = cdp_module._DocumentKey('owned', 'root', loader, 2)
    captures: list[str] = []
    def page(target: str) -> _Page:
        captures.append(target)
        return cdp_module._Page(key, '- heading "Observed"', url, 'complete')
    monkeypatch.setattr(gate, '_current_page', lambda: cdp_module._PageState(key, url, 'complete'))
    monkeypatch.setattr(gate, '_page', page)
    args = {'url': 'http://PUBLIC.TEST:80/path/../current' + requested_suffix}
    with caplog.at_level(logging.INFO):
        result = gate.dispatch({'action': 'navigate', 'args': args})
    assert result['status'] == expected and result['execution_started'] is True, result
    data = result['data']
    assert data['target_id'] == 'owned-page'
    assert data['requested_url'] == args['url']
    observation = data['observation']
    assert observation['url'] == url and observation['commands_acknowledged'] is True
    assert observation['action_completed'] is (expected == 'success')
    assert observation['elapsed_seconds'] < observation['timeout_seconds']
    assert observation['document_relation'] == ('same' if expected == 'success' else 'unknown')
    if expected == 'success':
        assert observation['state'] == 'same_document' and result['reason'] is None
        assert 'snapshot' not in data and captures == []
    else:
        assert observation['state'] == 'unconfirmed', result
        assert data['snapshot'] == '- heading "Observed"' and captures == ['owned-page']
        assert result['reason'] is not None
        reason = result['reason'].lower()
        assert reason and 'deadline' not in reason and 'timeout' not in reason
    assert 'Browser observation deadline' not in caplog.text
    assert [(row['method'], row['params']) for row in sent[2:]] == [
        ('Page.navigate', args), ('Page.getFrameTree', {})]


def test_AG_008_unrelated_packets_cannot_extend_missing_ack_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    cdp,sent=transport()
    cdp.timeout=1
    clock=[0.0];calls=[]
    monkeypatch.setattr(cdp_module,'time',SimpleNamespace(monotonic=lambda:clock[0]))
    def receive(*, timeout: float) -> str:
        calls.append(timeout);clock[0]+=.4
        return json.dumps({'method':'unrelated','params':{}})
    monkeypatch.setattr(cdp.connection, 'recv', receive)
    with pytest.raises(TimeoutError,match='Browser receive deadline reached.'):
        navigation(cdp)
    assert len(sent)==1 and len(calls)==3 and cdp._observation is None


@pytest.mark.parametrize('sequence,expected', [
    ('ack start commit ready', 'ready'),
    ('ack commit ready', 'observation_timeout'),
    ('ack start ready', 'observation_timeout'),
    ('start commit ready ack', 'observation_timeout'),
    ('start ack commit ready', 'observation_timeout'),
    ('ready ack start commit', 'observation_timeout'),
    ('ack start ready commit', 'observation_timeout'),
])
def test_AG_008_explicit_redirect_requires_observed_successor_identity(sequence: str, expected: str) -> None:
    events = {
        'ack': reply(loaderId='requested'),
        'start': {'sessionId': 'owned', 'method': 'Page.frameStartedNavigating',
                  'params': {'frameId': 'root', 'loaderId': 'successor'}},
        'commit': {'sessionId': 'owned', 'method': 'Page.frameNavigated',
                   'params': {'frame': {'id': 'root', 'loaderId': 'successor'}}},
        'ready': load('successor'),
    }
    cdp, sent = transport([events[name] for name in sequence.split()])
    assert navigation(cdp, loader='successor').value == expected
    assert [row['method'] for row in sent] == ['Page.navigate']


@pytest.mark.parametrize('unavailable', ['selected-child','other-tab-iframe'])
def test_AG_008_AE_007_root_readiness_and_partial_child_capture(unavailable: str) -> None:
    browser=SimpleNamespace(failed=False)
    adapter=session_module.BrowserSession(browser)
    adapter._cdp = transport()[0]
    def command(
        method: str, params: JsonObject | None = None, session: str | None = None, **kwargs: object
    ) -> JsonObject:
        params = {} if params is None else params
        if method=='Target.getTargets':
            targets=[{'targetId':'tab','type':'page'}]
            if unavailable=='other-tab-iframe': targets.append({'targetId':'foreign','type':'iframe'})
            return {'targetInfos':targets}
        if method=='Target.attachToTarget': return {'sessionId':'owned' if params['targetId']=='tab' else 'foreign'}
        if method=='Page.getFrameTree':
            if session=='foreign': raise cdp_module._ProtocolError({'code':-32602,'message':'No frame for given id found'})
            tree={'frame':{'id':'root','loaderId':'current'}}
            if unavailable=='selected-child':
                tree['childFrames']=[{'frame':{'id':'missing-child','loaderId':'child','parentId':'root'}}]
            return {'frameTree':tree}
        if method=='Page.createIsolatedWorld':
            if params['frameId']!='root': raise cdp_module._ProtocolError({'code':-32602,'message':'No frame for given id found'})
            return {'executionContextId':10}
        if method=='Runtime.evaluate':
            return {'result':{'objectId':'root-document'}} if params['expression']=='document' else {
                'result':{'value':{'url':'http://public.test/current','readyState':'complete'}}}
        if method=='DOM.describeNode': return {'node':{'backendNodeId':2}}
        if method=='Accessibility.getFullAXTree':
            return {'nodes':[{'nodeId':'heading','frameId':'root','role':{'value':'heading'},'name':{'value':'Available root'}}]}
        assert method=='Runtime.releaseObject'
        return {}
    adapter._command=command
    key=adapter._document_key(adapter._frames('tab',root_only=True).frames)
    assert key==cdp_module._DocumentKey('owned','root','current',2) and not browser.failed
    page=adapter._page('tab')
    notice = ('1 unavailable frame branch omitted' if unavailable=='selected-child'
              else '1 iframe target unavailable or unassociated')
    assert page.snapshot=='[Scout inspection incomplete: '+notice+'.]\n- heading "Available root"'
    assert page.key==key and page.url=='http://public.test/current' and page.ready_state=='complete'
    assert not browser.failed


@pytest.mark.parametrize('selected', [[], [{'targetId': 'owned-page', 'type': 'iframe'}]])
def test_AG_002_AG_008_navigation_requires_selected_page(
    boundary: BrowserBoundary, selected: list[dict[str, str]]
) -> None:
    gate = boundary.session
    del gate._execute
    targets = [{'targetId': 'popup', 'type': 'page'}, *selected]
    gate._cdp, sent = transport([{'id': 1, 'result': {'targetInfos': targets}}])
    assert gate._cdp._connection is not None
    gate._cdp._connection.sessions['owned-page'] = 'owned'
    result = gate.dispatch({'action': 'navigate', 'args': {'url': 'http://public.test/current'}})
    assert result == {'status': 'rejected', 'reason': 'Browser context changed.',
                      'execution_started': False, 'data': {}}
    assert [item['method'] for item in sent] == ['Target.getTargets']


@pytest.mark.parametrize('when', ['before_reply', 'during_setup', 'after_setup'])
def test_AG_008_gate_observes_ready_root_without_child_inspection(
    boundary: BrowserBoundary, when: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = boundary.session
    del gate._execute
    messages = [reply(3, loaderId='current'), {'id': 4, 'sessionId': 'owned', 'result': {}},
                {'id': 5, 'sessionId': 'owned', 'result': {}}]
    messages.insert({'before_reply': 0, 'during_setup': 2, 'after_setup': 3}[when], load())
    gate._cdp, sent = page_transport(messages)
    args = {'url': 'http://public.test/current'}
    def frames(tab: str, *, root_only: bool = False) -> _FrameScan:
        if not root_only or not any(row['method'] == 'Page.navigate' for row in sent):
            pytest.fail('Navigation inspected the previous document or required a child frame')
        assert tab == 'owned-page'
        return session_module._FrameScan({'root': SimpleNamespace(
            parent=None, session='owned', loader='current', document=2)})
    monkeypatch.setattr(gate, '_frames', frames)
    monkeypatch.setattr(gate, '_page', lambda _: cdp_module._Page(cdp_module._DocumentKey('owned', 'root', 'current', 2),
        '- heading "Selected ready document"', 'http://public.test/current', 'interactive'))
    result = gate.dispatch({'action': 'navigate', 'args': args})
    assert result['status'] == 'success' and result['execution_started'] is True
    data = result['data']
    assert data['snapshot'] == '- heading "Selected ready document"' and data['target_id'] == 'owned-page'
    assert data['observation']['state'] == 'ready' and data['observation']['document_relation'] == 'changed'
    assert data['observation']['url'] == data['requested_url'] == args['url']
    assert sent[1]['params'] == {'targetId': 'owned-page', 'flatten': True}
    assert [(row['method'], row['params'], row['sessionId']) for row in sent[2:]] == [
        ('Page.navigate', args, 'owned'), ('Page.enable', {}, 'owned'),
        ('Page.setLifecycleEventsEnabled', {'enabled': True}, 'owned')]


@pytest.mark.parametrize('failed', ['Page.enable', 'Page.setLifecycleEventsEnabled'])
def test_AG_005_AG_008_navigation_setup_failure_preserves_ack(
    boundary: BrowserBoundary, failed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = boundary.session
    del gate._execute
    messages = [reply(3, loaderId='current')]
    if failed == 'Page.setLifecycleEventsEnabled':
        messages.append({'id': 4, 'sessionId': 'owned', 'result': {}})
    gate._cdp, sent = page_transport(messages)
    monkeypatch.setattr(gate, '_inspect_snapshot', lambda _: '- heading "Current after setup failure"')
    result = gate.dispatch({'action': 'navigate', 'args': {'url': 'http://public.test/current'}})
    assert result['status'] == 'incomplete' and result['execution_started'] is True
    failure = result['data']['failure']
    assert is_action_failure(failure)
    assert failure['phase'] == 'observation' and failure['kind'] == 'command_timeout'
    assert 'method' in failure['command'] and 'acknowledged' in failure['command']
    assert failure['command']['method'] == failed and failure['command']['acknowledged'] is False
    assert failure['action_acknowledged'] is True and failure['remote_effects'] == 'acknowledged'
    assert failure['effect_commands_sent'] == failure['effect_commands_acknowledged'] == 1
    assert result['data']['snapshot'] == '- heading "Current after setup failure"'
    assert [row['params'] for row in sent if row['method'] == 'Page.navigate'] == [{'url': 'http://public.test/current'}]


@pytest.mark.parametrize('arrival,loader,expected,relation', [
    (14.9, 'current', 'ready', 'changed'),
    (15.1, 'current', 'observation_timeout', 'changed'),
    (14.9, 'previous', 'observation_timeout', 'unknown'),
])
def test_AG_008_explicit_observation_deadline_starts_at_navigation_reply(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, arrival: float, loader: str, expected: str,
    relation: str,
) -> None:
    gate = boundary.session
    del gate._execute
    gate._cdp, sent = page_transport([
        reply(3, loaderId='current'), {'id': 4, 'sessionId': 'owned', 'result': {}},
        load(), {'id': 5, 'sessionId': 'owned', 'result': {}},
    ])
    clock = [0.0]
    monkeypatch.setattr(cdp_module, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    ticks = iter([0, 0, 10, 12, arrival, 16])
    native = gate._cdp.connection.recv
    def receive(*, timeout: float) -> str:
        clock[0] = next(ticks)
        raw = native(timeout=timeout)
        assert isinstance(raw, str)
        return raw
    monkeypatch.setattr(gate._cdp.connection, 'recv', receive)
    monkeypatch.setattr(gate, '_frames', lambda _, **kwargs: session_module._FrameScan({'root': SimpleNamespace(
        parent=None, session='owned', loader=loader, document=2)}))
    url = 'about:blank' if loader == 'previous' else 'http://public.test/current'
    monkeypatch.setattr(gate, '_page', lambda _: cdp_module._Page(cdp_module._DocumentKey('owned', 'root', loader, 2),
        '- heading "Observed"', url, 'complete'))
    result = gate.dispatch({'action': 'navigate', 'args': {'url': 'http://public.test/current'}})
    assert result['status'] == ('success' if expected == 'ready' else 'incomplete')
    observation = result['data']['observation']
    assert observation['state'] == expected and observation['elapsed_seconds'] == 6
    assert observation['document_relation'] == relation and observation['url'] == url
    assert observation['action_completed'] is (expected == 'ready')
    assert result['data']['requested_url'] == 'http://public.test/current'
    assert observation['commands_acknowledged'] is True and observation['timeout_seconds'] == 5
    if expected == 'observation_timeout':
        assert result['reason'] == 'Browser document observation deadline reached after 5 seconds.'
    assert [row['method'] for row in sent].count('Page.navigate') == 1


@pytest.mark.parametrize('change', ['blocked', 'control', 'connection', 'interrupt'])
def test_AG_008_retry_rejection_and_control_loss_return_facts_terminal_identity_stops(
    boundary: BrowserBoundary, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from tools.context import set_interrupt
    request = recovery_boundary(boundary, monkeypatch, ['loading_error', 'ready'])
    native = boundary.session._execute
    def execute(action: str, args: dict[str, str], invoke: InvokeEffect) -> _ObservedEffect:
        result = native(action, args, invoke)
        assert isinstance(result, cdp_module._ObservedEffect)
        if len(boundary.effects) == 1:
            if change == 'blocked': boundary.session._permissions['navigate'] = 'blocked'
            if change == 'control': boundary.browser.verify_control = lambda: (_ for _ in ()).throw(OSError('private control'))
            if change == 'connection': boundary.session._cdp = None
            if change == 'interrupt': set_interrupt(True)
        return result
    monkeypatch.setattr(boundary.session, '_execute', execute)
    result = boundary.session.dispatch(request)
    assert result['status'] == ('fatal' if change == 'interrupt' else 'incomplete')
    assert result['execution_started'] is True
    assert boundary.effects == [('navigate', {'url':'http://public.test/original'})]
    assert bool(boundary.closed) is (change == 'interrupt')
    if change == 'blocked':
        assert result['data']['snapshot'] == '- heading "Current incomplete observation"'
