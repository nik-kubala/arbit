"""Offline refresh_local regression with real SourceViews and no upstream requests."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

from . import runtime
from .refresh import RefreshRequest, STATUS_SOURCE_UNAVAILABLE, STATUS_UNSUPPORTED
from .store import SourceView


def run():
    adapter = Mock(info=SimpleNamespace(bookmaker='Tipos'))
    adapter.status.return_value = {}
    adapter.refresh.return_value = False
    runner = SimpleNamespace(adapter=adapter, store=Mock())
    with patch.dict(runtime._RUNNERS, {'tipos': runner}, clear=True):
        for state, usable, label in [('ok', True, 'HEALTHY'), ('stale', False, 'STALE'), ('blocked', False, 'BLOCKED'), ('no_data', False, 'NO_DATA'), ('stopped', False, 'ACCESS_STOP')]:
            adapter.refresh.reset_mock()
            view = SourceView('Tipos', 'prematch', usable, state, (), 0., (), None, {}, (), 'test', 1)
            runner.store.sources.return_value = (view,)
            result = runtime.refresh_local(RefreshRequest(bookmaker='Tipos', fixture_id=state, force_fresh=True))
            assert result.status == (STATUS_UNSUPPORTED if usable else STATUS_SOURCE_UNAVAILABLE), result
            assert result.source_state == label and adapter.refresh.call_count == int(usable)
        from dataclasses import replace
        runner.store.sources.return_value = (replace(view, fixtures=(SimpleNamespace(id='held'),)), replace(view, source='live', usable=True, state='ok'))
        result = runtime.refresh_local(RefreshRequest(bookmaker='Tipos', fixture_id='held', force_fresh=True))
        assert result.status == STATUS_SOURCE_UNAVAILABLE and result.source_state == 'ACCESS_STOP'
    print('refresh_local: healthy/stale/no_data/blocked/stopped/mixed OK')


if __name__ == '__main__':
    run()
