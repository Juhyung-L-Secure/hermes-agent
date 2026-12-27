from __future__ import annotations

from typing import TYPE_CHECKING

from tests.signal_scout.browser_tools.test_native_integration import SETUP
from tests.signal_scout.support.model_fixture import FAKE_MAIN

if TYPE_CHECKING:
    from tests.signal_scout.support.browser import WebFixture


def test_BR_007_native_actions_reuse_socket_attachments_and_isolate_idle_events(
    fixture_web: WebFixture,
) -> None:
    stack, _, _, _ = fixture_web
    evidence = stack.browser_probe(SETUP + FAKE_MAIN + r'''
cdp=importlib.import_module('plugins.signal-scout.scout_runtime.browser._cdp')
with Browser(config) as browser:
    tab=open_fixture(browser);gate=browser.session(target_id=tab)
    config['browser']['observation_timeout']=.4
    native_connect=cdp.connect;native_init=g._CDP.__init__;native_command=g._CDP.command;native_event=g._CDP._event
    wires=[];owners=[];commands=[];idle=[];refs=[];results=[]
    def connect(*args,**kwargs):
        connection=native_connect(*args,**kwargs);wires.append(connection);return connection
    def init(self,*args,**kwargs):
        native_init(self,*args,**kwargs)
        if self.authority is not None: owners.append((self,self.authority))
    def command(self,method,params=None,session=None,**kwargs):
        if self.authority is not None:
            commands.append((id(self.connection),self.sequence+1,method,params,session,self.authority.call_id))
        return native_command(self,method,params,session,**kwargs)
    def event(self,response):
        if response.get('method')=='Page.navigatedWithinDocument': idle.append(response)
        return native_event(self,response)
    def action(name,args=None): return response([tool({'action':name,'args':args or {}})],content='')
    def plan(index,kwargs):
        if index==1: return action('snapshot')
        result=model_result(wire_tool_replies(kwargs)[-1]);results.append(result)
        if index==2:
            assert result['status']=='success',result
            refs.append(reference(result['data']['snapshot'],'Below fold'))
            return action('click',{'ref':refs[0]})
        if index==3:
            assert result['status']=='success' and browser.command('eval','window.counts.click')['result']==1,result
            old,authority=owners[0];before=authority.facts()
            old.abort();old.close();authority.revoke();authority._shutdown()
            assert old._connection is None and authority.completed and authority.facts()==before
            high=wires[0].recv_messages.high
            assert isinstance(high,int) and high>0
            events=high*8
            browser.command('eval',f"for(let i=0;i<{events};i++) history.replaceState({{}},'', '/evidence?idle='+i);true")
            deadline=time.monotonic()+5
            while not wires[0].recv_messages.paused:
                assert time.monotonic()<deadline,'Idle event queue never exceeded receiver high watermark'
                time.sleep(.01)
            assert wires[0].recv_messages.frames.qsize()>high
            return action('navigate',{'url':'http://public.test/parser-stall/reuse-idle'})
        if index==4:
            assert result['status']=='incomplete' and len(idle)>=wires[0].recv_messages.high*8,result
            observed=result['data']['observation']
            assert observed['state']=='observation_timeout' and observed['ready_state']=='loading',result
            assert observed['url']=='http://public.test/parser-stall/reuse-idle',result
            assert 'Visible partial document' in result['data']['snapshot']
            browser.command('eval',"fetch('/observation-release/reuse-idle');true")
            return action('navigate',{'url':'http://public.test/evidence'})
        if index==5:
            assert result['status']=='success',result
            assert result['data']['target_id']==tab and result['data']['observation']['url']=='http://public.test/evidence'
            return action('click',{'ref':refs[0]})
        if index==6:
            assert result['status']=='rejected' and result['execution_started'] is False,result
            assert browser.command('eval','window.counts.click')['result']==0
            browser.command('eval',"document.querySelector('#cross').remove();true")
            return action('reload')
        if index==7:
            assert result['status']=='success',result
            fresh=reference(result['data']['snapshot'],'Below fold');assert fresh!=refs[0]
            return action('click',{'ref':fresh})
        if index==8:
            assert result['status']=='success' and browser.command('eval','window.counts.click')['result']==1,result
            assert len(wires)==1 and len({row[0] for row in commands})==1
            ids=[row[1] for row in commands];assert ids==list(range(1,len(ids)+1))
            assert len([row for row in commands if row[2]=='Target.attachToTarget' and row[3]['targetId']==tab])==1
            assert len({id(authority) for _,authority in owners})==7
            assert all(authority.completed and controller._connection is None for controller,authority in owners)
            assert all(controller._observation is None and controller.capture_deadline is None for controller,_ in owners)
            return action('close')
        assert index==9 and result['data']['closed'] is True,result
        assert gate._requests.idle is None and wires[0].socket.fileno()==-1
        return response()
    with patch.object(cdp,'connect',connect),patch.object(g._CDP,'__init__',init), \
         patch.object(g._CDP,'command',command),patch.object(g._CDP,'_event',event),fake_main(plan,iterations=12) as (agent,requests):
        agent._api_max_retries=1
        with adapter.bind_browser(gate,action_reference=action_reference,on_fatal=partial(agent.interrupt,hard_cancel=True)):
            outcome=agent.run_conversation('Observe, click, handle idle events, reload and reject stale refs without replay.')
            assert outcome.get('completed') and not outcome.get('interrupted'),outcome
            stable_requests(requests)
    print(json.dumps({'wire_connections':len(wires),'requests':len(owners),'commands':len(commands),
                      'idle_events':len(idle),'selected_target_attaches':len([row for row in commands
                          if row[2]=='Target.attachToTarget' and row[3]['targetId']==tab]),
                      'successful_clicks':len([row for row in results if row['status']=='success'
                          and row['data'].get('observation',{}).get('state')=='current'])}))
''', timeout=180)
    print(evidence)


def test_BR_007_malformed_reply_discards_borrowed_wire_and_reconnects_without_effect(
    fixture_web: WebFixture,
) -> None:
    stack, _, _, _ = fixture_web
    stack.browser_probe(SETUP + r'''
from unittest.mock import patch
cdp=importlib.import_module('plugins.signal-scout.scout_runtime.browser._cdp')
with Browser(config) as browser:
    tab=open_fixture(browser);gate=browser.session(target_id=tab)
    config['scout_recovery'].update(strategy='reconnect',reconnect_attempts=1,attempt_timeout=10)
    config['browser']['request_timeout']=30
    initial=gate.request({'action':'snapshot','args':{}},call_id='warm')
    assert initial['status']=='success',initial
    retired=gate._requests.idle[1];wire=retired.socket
    assert tab in retired.sessions and browser.command('eval','window.counts.click')['result']==0
    other=gate._command('Target.createTarget',{'url':'about:blank'})['targetId']
    switched=gate.request({'action':'switch_tab','args':{'target_id':other}})
    assert switched['status']=='success' and switched['data']['target_id']==other,switched
    assert gate._requests.idle[1] is retired and other in retired.sessions
    assert gate._command('Target.closeTarget',{'targetId':other})['success'] is True
    returned=gate.request({'action':'switch_tab','args':{'target_id':tab}})
    assert returned['status']=='success' and returned['data']['target_id']==tab,returned
    assert gate._requests.idle[1] is retired and other not in retired.sessions
    assert 'Research controls' in returned['data']['snapshot']
    original_receive=g._CDP._receive;original_connect=cdp.connect
    armed=[True];opened=[]
    def receive(self,deadline):
        row=original_receive(self,deadline)
        if self.authority is not None and self.authority.call_id=='malformed' and row.get('id')==self.sequence and armed[0]:
            armed[0]=False
            return {**row,'result':[]}
        return row
    def connect(*args,**kwargs):
        result=original_connect(*args,**kwargs);opened.append(result);return result
    with patch.object(g._CDP,'_receive',receive),patch.object(cdp,'connect',connect):
        result=gate.request({'action':'snapshot','args':{}},call_id='malformed')
        assert result['status']=='incomplete' and result['data']['recovery']['kind']=='reconnected',result
        assert result['data']['recovery']['action_replayed'] is False
        assert wire.socket.fileno()==-1 and retired.sessions=={} and not retired.reusable
        assert gate._requests.idle is None and len(opened)==1 and opened[0].socket.fileno()==-1
        fresh=gate.request({'action':'snapshot','args':{}},call_id='fresh')
        assert fresh['status']=='success' and fresh['data']['target_id']==tab,fresh
        assert 'Research controls' in fresh['data']['snapshot']
        assert len(opened)==2 and opened[1] is gate._requests.idle[1].socket
        assert tab in gate._requests.idle[1].sessions
        assert browser.command('eval','window.counts.click')['result']==0
    gate._requests.close()
    assert gate._requests.idle is None and opened[1].socket.fileno()==-1
''', timeout=150)


def test_BR_007_expired_idle_close_aborts_actual_socket(fixture_web: WebFixture) -> None:
    stack, _, _, _ = fixture_web
    stack.browser_probe(SETUP + r'''
from unittest.mock import patch
with Browser(config) as browser:
    tab=open_fixture(browser);gate=browser.session(target_id=tab)
    assert gate.request({'action':'snapshot','args':{}})['status']=='success'
    connection=gate._requests.idle[1];wire=connection.socket;raw=wire.socket
    native_close=wire.close;closing=threading.Event();aborted=threading.Event();owners=[]
    config['browser']['request_timeout']=2
    class Socket:
        def __getattr__(self,name): return getattr(raw,name)
        def shutdown(self,*args):
            try: return raw.shutdown(*args)
            finally: aborted.set()
    def close():
        owners.append(gate._requests.active)
        closing.set()
        assert aborted.wait(10),'Expired idle close did not abort owned socket'
        return native_close()
    wire.socket=Socket()
    with patch.object(wire,'close',close):
        result=gate.request({'action':'close','args':{}},call_id='idle-close')
    assert closing.is_set() and aborted.is_set(),result
    assert result['status']=='incomplete' and result['data']['worker']['access_revoked'] is True,result
    assert raw.fileno()==-1 and connection.sessions=={} and not connection.reusable
    assert gate._requests.idle is None and owners[0].revoked.is_set()
    assert owners[0].done.wait(30),'Expired close worker failed to settle after actual socket abort'
    assert gate.request({'action':'snapshot','args':{}})['status']=='fatal'
''', timeout=150)
