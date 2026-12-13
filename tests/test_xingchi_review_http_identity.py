"""HTTP balance errors share native SSE identity and maintenance guards."""
import json

import pytest

from tests import test_xingchi_lease_integration as lease
from tests.test_xingchi_lease_integration import h, native_lease_modules
from tests.test_xingchi_balance_combination import combined


@pytest.mark.parametrize('wrapped', [False, True])
@pytest.mark.parametrize('retired', [False, True])
def test_http_balance_error_cannot_invalidate_replacement_identity(combined, wrapped, retired):
    c, h, xa = combined, combined.h, lease.xa
    identity = xa.account_identity_of(1)
    error = dict(code=' insufficient_balance ', message='synthetic balance error')
    def fail(*args, **kwargs):
        if retired:
            xa.retire_account_identity(1)
        raise lease.gw.client.UpstreamError(403, json.dumps({'error': error} if wrapped else error))
    h.transport = fail
    async def check():
        response = await h.forward()
        assert response.status_code == 503
        assert len(h.opens) == 1
        assert xa.inflight_snapshot()['counts'] == {}
        assert xa.balance_unavailable(1) is (not retired)
        assert c.balance._REQUESTED == set()
        assert xa.balance_failure_strikes(1) == (0 if retired else 1)
        assert (xa.account_identity_of(1) != identity) is retired
        assert not xa._BALANCE_PENDING and c.calls == []
    h.run(check())


def test_second_http_balance_error_queues_deep_confirmation(combined):
    c, h, xa = combined, combined.h, lease.xa
    error = dict(code='INSUFFICIENT_BALANCE', message='synthetic balance error')
    h.transport = lambda *args, **kwargs: (_ for _ in ()).throw(
        lease.gw.client.UpstreamError(403, json.dumps({'error': error})))
    async def check():
        first = await h.forward()
        assert first.status_code == 503
        assert xa.balance_failure_strikes(1) == 1
        assert xa.balance_unavailable(1) and not c.balance._REQUESTED

        # A positive live balance observation reopens admission but is not a
        # successful model terminal, so the failure streak remains.
        c.balance.queue_refresh(1)
        assert c.balance.run_account(1)['ok']
        assert not xa.balance_unavailable(1) and xa.balance_failure_strikes(1) == 1

        second = await h.forward()
        assert second.status_code == 503
        assert xa.balance_failure_strikes(1) == 2
        assert xa.balance_unavailable(1) and c.balance._REQUESTED == {1}
        assert len(h.opens) == 2 and not xa._BALANCE_PENDING
    h.run(check())


@pytest.mark.parametrize('wire,expected', [
    (lease.wire(lease.event()), 0),
    (b'', 1),
])
def test_success_terminal_clears_strikes_but_open_200_without_terminal_does_not(
        combined, wire, expected):
    h, xa = combined.h, lease.xa
    lease.seed_balance_failure_strike()
    async def check():
        response = await h.forward(lease.Source(wire), stream=True)
        await lease.consume(response)
        assert xa.balance_failure_strikes(1) == expected
    h.run(check())


def test_other_403_preserves_account_switch_rule(combined):
    c, h = combined, combined.h
    h.reset_pool([{}, {}])
    error = dict(code='policy_denied', message='synthetic policy denial', type='permission_error')
    success = lease.Source(lease.wire(lease.event()))
    def fail(*args, **kwargs):
        if len(h.opens) == 1:
            raise lease.gw.client.UpstreamError(403, json.dumps({'error': error}))
        return success
    h.transport = fail
    async def check():
        response = await h.forward()
        assert response.status_code == 200
        assert len(h.opens) == 2 and h.opens[0]['key'] != h.opens[1]['key']
        assert lease.xa.inflight_snapshot()['counts'] == {}
        assert not lease.xa.balance_unavailable(1) and not c.balance._REQUESTED
    h.run(check())


def test_stateful_owner_is_scoped_on_real_forward_path(combined):
    h, g = combined.h, lease.gw
    g.stateful.reset()
    event = lease.event('completed', id='private-id', output=[])
    async def check():
        response = await h.forward(lease.Source(lease.wire(event)))
        assert response.status_code == 200
        owner = g._affinity_key_of('stateful', h.key)
        assert g.stateful.recall('private-id', owner=owner) is not None
        assert g.stateful.recall('private-id') is None
        response = await h.forward(lease.Source(lease.wire(lease.event('completed'))),
                                   body=dict(previous_response_id='private-id'))
        assert response.status_code == 200 and len(h.opens) == 2
        assert 'previous_response_id' not in h.opens[-1]['body']
        assert g._STATEFUL_OWNER.get() == ''
    h.run(check())
