"""Real P08/P07/P09 boundary tests using synthetic sources and accounts only."""
from copy import deepcopy
import asyncio
import json
import sys
from types import SimpleNamespace

import pytest
from tests.helpers.xingchi_protocol import gateway as g

USAGE={"input_tokens":8,"output_tokens":3,"total_tokens":11}
COUNTS={"prompt_tokens":8,"completion_tokens":3,"total_tokens":11}

def terminal(output=None,status="completed",**extra):
    return {"type":"response."+status,"response":{"status":status,"output":[] if output is None else output,"usage":dict(USAGE),**extra}}

def message(text="exact 中文"):
    return {"type":"message","id":"msg","role":"assistant","content":[{"type":"output_text","text":text}]}

def wire(events): return b"".join(g._sse(event) for event in events)

def objects(raw):
    values=[]
    for frame in raw.split(b"\n\n"):
        if frame.startswith(b"data: ") and frame[6:]!=b"[DONE]": values.append(json.loads(frame[6:]))
    return values

class Source:
    def __init__(self,parts): self.parts=iter(parts);self.reads=self.closes=0
    def read1(self,_size=65536):
        self.reads+=1
        value=next(self.parts,b"")
        if isinstance(value,BaseException): raise value
        return value
    def read(self,_size=-1): return self.read1()
    def close(self): self.closes+=1

class Sink(dict):
    def __init__(self): super().__init__();self.updates=0
    def update(self,*args,**kw): self.updates+=1;super().update(*args,**kw)

class State(dict):
    def clear(self): raise AssertionError("shared state must not be cleared")

async def relay(source,state,sink,include=False,**kw):
    return b"".join([part async for part in g._relay(source,mode="chat",model="synthetic",response_state=state,usage_sink=sink,chat_include_usage=include,**kw)])

@pytest.mark.parametrize("style",["terminal_only","delta_done"])
@pytest.mark.parametrize("include",[False,True])
@pytest.mark.parametrize("status",["completed","incomplete","failed","cancelled"])
def test_chat_egress_drain_then_aggregate_keeps_usage_and_state(monkeypatch,style,include,status):
    events=[]
    if style=="delta_done":
        events=[{"type":"response.output_text.delta","delta":"exa","output_index":0},
                {"type":"response.output_text.done","text":"exact 中文","output_index":0}]
    extra={"incomplete_details":{"reason":"max_output_tokens"}} if status=="incomplete" else {}
    if status in {"failed","cancelled"}: extra["error"]={"message":"synthetic failure","type":"server_error","code":"synthetic_failure","param":"input"}
    events.append(terminal([message()],status,**extra))
    source=Source([wire(events),AssertionError("read after terminal")])
    state,sink=State(),Sink()
    certifications=[]
    real=g._terminal_status
    def certified(event): certifications.append(event);return real(event)
    monkeypatch.setattr(g,"_terminal_status",certified)
    raw=g._drain(source,response_state=state,usage_sink=sink)
    before=dict(state);count=len(certifications)
    assert before["terminal_received"] and before["status"]==status
    assert sink==COUNTS and sink.updates==1
    result=g._aggregate(raw,{"stream_options":{"include_usage":include}},"chat","synthetic",sink,response_state=state)
    assert len(certifications)==count and sink.updates==1 and sink==COUNTS
    assert state==before and source.reads==source.closes==1
    stream_state,stream_sink=State(),Sink()
    stream_source=Source([wire(events),AssertionError("read after terminal")])
    output=asyncio.run(relay(stream_source,stream_state,stream_sink,include))
    parsed=objects(output)
    assert stream_sink==sink and stream_sink.updates==1
    # Streaming records the first downstream byte; drain/aggregate does not
    # produce downstream bytes and therefore has no corresponding timestamp.
    assert {k:v for k,v in stream_state.items() if k!="first_byte_at"}==state
    assert isinstance(stream_state.get("first_byte_at"),float)
    assert "first_byte_at" not in state
    assert stream_source.reads==stream_source.closes==1
    assert output.count(b"data: [DONE]")==1
    if status in {"failed","cancelled"}:
        assert result.status_code==502
        assert json.loads(result.body)["error"]==extra["error"]
        assert [v["error"] for v in parsed if "error" in v]==[extra["error"]]
        assert not [c for v in parsed for c in v.get("choices",[]) if c.get("finish_reason")]
    else:
        body=json.loads(result.body)
        assert result.status_code==200 and body["usage"]==COUNTS
        assert body["choices"][0]["message"]=={"role":"assistant","content":"exact 中文"}
        assert "".join(c.get("delta",{}).get("content","") for v in parsed for c in v.get("choices",[]))=="exact 中文"
        if include:
            assert parsed[-1]["choices"]==[] and parsed[-1]["usage"]==COUNTS
            assert all(v["usage"] is None for v in parsed[:-1])
        else: assert all("usage" not in v for v in parsed)

@pytest.mark.parametrize("case",["unsupported","conflict","unknown_incomplete","malformed_incomplete"])
@pytest.mark.parametrize("stream",[False,True])
def test_chat_egress_protocol_rejection_invalidates_completed_state(monkeypatch,case,stream):
    events=[];expected="upstream_protocol_error"
    if case=="unsupported": final=terminal([{"type":"web_search_call","result":"synthetic"}])
    elif case=="conflict":
        item={"type":"function_call","id":"fn","call_id":"call","name":"tool","arguments":"{}"}
        events=[{"type":"response.output_item.added","output_index":0,"item":item}]
        final=terminal([{**item,"arguments":'{"value":1}'}])
    else:
        reason="future_reason" if case=="unknown_incomplete" else []
        expected="upstream_incomplete_response" if isinstance(reason,str) else expected
        final=terminal(status="incomplete",incomplete_details={"reason":reason})
    events.append(final)
    state,sink=State(),Sink();source=Source([wire(events),AssertionError("read after terminal")])
    if stream:
        raw=asyncio.run(relay(source,state,sink,True))
        parsed=objects(raw)
        assert [v["error"]["code"] for v in parsed if "error" in v]==[expected]
        assert raw.count(b"data: [DONE]")==1
        assert not [c for v in parsed for c in v.get("choices",[]) if c.get("finish_reason")]
    else:
        raw=g._drain(source,response_state=state,usage_sink=sink)
        assert state["terminal_received"] and state["status"] in {"completed","incomplete"}
        result=g._aggregate(raw,{},"chat","synthetic",sink,response_state=state)
        assert result.status_code==502 and json.loads(result.body)["error"]["code"]==expected
    assert state["error_kind"]==expected and sink==COUNTS
    if expected=="upstream_protocol_error": assert state["status"]=="error" and not state["terminal_received"]
    assert source.reads==source.closes==1


def install_forward(monkeypatch,events):
    actions=[];bills=[];sent=[];sources=[]
    monkeypatch.setattr(g,"SessionLocal",lambda:SimpleNamespace(close=lambda:actions.append("db-close")))
    account=SimpleNamespace(id=7)
    for name,fn in {"pick":lambda *a,**k:actions.append("pick") or account,"hold":lambda *a:actions.append("hold"),
        "release":lambda *a:actions.append("release"),"mark_used":lambda *a:None,"sticky_set":lambda *a:None,
        "export_record":lambda *a:{"key":"synthetic-only","round_used":0},"inflight_of":lambda *a:1,
        "account_inflight_limit":lambda:1,"cooldown":lambda *a:actions.append("cooldown")}.items(): monkeypatch.setattr(g.xaccounts,name,fn)
    monkeypatch.setattr(g.observe,"start",lambda *a,**k:None)
    monkeypatch.setattr(g,"_bill",lambda _request,_acc,_model,usage,**kw:bills.append((dict(usage),kw.get("error",""))))
    async def opened(_key,body):
        sent.append(deepcopy(body));source=Source([wire(events),AssertionError("read after terminal")]);sources.append(source)
        return source,body
    monkeypatch.setattr(g,"_open_upstream",opened)
    return actions,bills,sent,sources

@pytest.mark.parametrize("option",[None,False,True])
@pytest.mark.parametrize("stream",[False,True])
@pytest.mark.parametrize("failure",[False,True])
def test_chat_egress_forward_uses_validated_local_include_usage(monkeypatch,option,stream,failure):
    final=terminal([message()])
    if failure: final=terminal(status="failed",error={"code":"synthetic_failure"})
    actions,bills,sent,sources=install_forward(monkeypatch,[final])
    converted=[];relayed=[];real_convert=g.chat_to_responses;real_relay=g._relay
    def convert(body): converted.append(deepcopy(body));actions.append("convert");return real_convert(body)
    def linked(*a,**kw): relayed.append(kw["chat_include_usage"]);return real_relay(*a,**kw)
    monkeypatch.setattr(g,"chat_to_responses",convert);monkeypatch.setattr(g,"_relay",linked)
    body={"model":"synthetic","messages":[{"role":"user","content":"input"}],"stream":stream,"prompt_cache_key":"synthetic-pck"}
    if option is not None: body["stream_options"]={"include_usage":option}
    original=deepcopy(body)
    async def run():
        result=await g._forward(SimpleNamespace(headers={},client=None),"/v1/chat/completions",body,mode="chat")
        if stream:
            output=b"".join([part async for part in result.body_iterator]);parsed=objects(output)
            assert relayed==[option is True]
            if not failure:
                if option is True:
                    assert parsed[-1]["choices"]==[] and parsed[-1]["usage"]==COUNTS
                    assert all(v["usage"] is None for v in parsed[:-1])
                else: assert all("usage" not in v for v in parsed)
            else: assert [v["error"]["code"] for v in parsed if "error" in v]==["synthetic_failure"]
        else:
            assert relayed==[]
            assert result.status_code==(502 if failure else 200)
            if not failure: assert json.loads(result.body)["usage"]==COUNTS
    asyncio.run(run())
    assert converted==[original] and body==original
    assert actions.index("convert")<actions.index("pick") and actions.count("release")==1
    assert len(sent)==1 and sent[0]["stream"] is True and "stream_options" not in sent[0]
    assert sent[0]["prompt_cache_key"]==original["prompt_cache_key"]
    assert sources[0].reads==sources[0].closes==1
    assert bills==[(COUNTS,"synthetic_failure" if failure else "")]

def test_chat_egress_invalid_option_is_rejected_before_account_pick(monkeypatch):
    actions,bills,sent,_=install_forward(monkeypatch,[])
    body={"messages":[{"role":"user","content":"input"}],"stream":True,"stream_options":{"include_usage":1}}
    out=asyncio.run(g._forward(None,"/v1/chat/completions",body,mode="chat"))
    assert out.status_code==422 and json.loads(out.body)["error"]["param"]=="stream_options.include_usage"
    assert "pick" not in actions and bills==sent==[]

def test_chat_egress_prepared_body_is_copied_per_preopen_attempt(monkeypatch):
    actions,bills,sent,sources=install_forward(monkeypatch,[terminal()]);opened=g._open_upstream;attempts=[]
    async def retry(key,body):
        attempts.append(deepcopy(body))
        if len(attempts)==1:
            body["input"][0]["content"][0]["text"]="mutated"
            raise g.client.UpstreamError(401,"synthetic account failure")
        return await opened(key,body)
    monkeypatch.setattr(g,"_open_upstream",retry)
    body={"messages":[{"role":"user","content":"input"}],"stream":False};before=deepcopy(body)
    out=asyncio.run(g._forward(None,"/v1/chat/completions",body,mode="chat"))
    assert out.status_code==200 and len(attempts)==2 and attempts[0]==attempts[1]
    assert body==before and actions.count("release")==2 and len(bills)==1 and sources[0].closes==1

@pytest.mark.parametrize("stream",[False,True])
def test_chat_egress_native_json_is_not_new_chat_conversion(stream):
    raw=json.dumps(terminal([message()])["response"]).encode()
    if not stream:
        out=g._aggregate(raw,{},"chat","synthetic")
        assert out.status_code==502
    else:
        state={};output=asyncio.run(relay(Source([raw]),state,{}))
        assert state.get("error_kind") and output.count(b"data: [DONE]")==1
