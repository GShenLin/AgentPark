import sys
import threading
from types import SimpleNamespace

import pytest

if sys.platform != 'win32':
    pytest.skip('Windows COM binding', allow_module_level=True)

import comtypes
from src.computer_use.contracts import ComputerUseError, PatternUnavailable
from src.computer_use.windows_uia_native import AutomationClient, _bstr


def client():
    value = object.__new__(AutomationClient)
    value._owner = threading.get_ident()
    value._closed = False
    value._types = SimpleNamespace(UIA_ValuePatternId=10002, IUIAutomationValuePattern=object())
    value._control_types = {50004: 'Edit'}
    return value


@pytest.mark.parametrize('hresult', [0x80040201, 0x80131505, 0x80004005])
def test_provider_failures_are_not_masked_as_unsupported(hresult):
    def fail(_pattern):
        raise comtypes.COMError(hresult - 2**32, 'provider failed', None)
    with pytest.raises(comtypes.COMError) as captured:
        client().pattern(SimpleNamespace(GetCurrentPattern=fail), 'Value')
    assert captured.value.hresult & 0xffffffff == hresult


def test_only_explicitly_unsupported_pattern_is_optional():
    def unsupported(_pattern):
        raise comtypes.COMError(0x80040204 - 2**32, 'not supported', None)
    for getter in (unsupported, lambda _pattern: None):
        with pytest.raises(PatternUnavailable):
            client().pattern(SimpleNamespace(GetCurrentPattern=getter), 'Value')


def test_pattern_query_interface_failure_is_not_optional():
    def fail(_interface):
        raise comtypes.COMError(-2147467262, 'no interface', None)
    element = SimpleNamespace(GetCurrentPattern=lambda _id: SimpleNamespace(QueryInterface=fail))
    with pytest.raises(comtypes.COMError):
        client().pattern(element, 'Value')


def test_password_snapshot_never_reads_name_or_value():
    class Password:
        CurrentIsPassword = True
        CurrentBoundingRectangle = SimpleNamespace(left=0, top=0, right=100, bottom=20)
        CurrentControlType = 50004
        CurrentAutomationId = None
        CurrentIsEnabled = True
        CurrentIsOffscreen = False

        def GetRuntimeId(self):
            return (42, 1)

        @property
        def CurrentName(self):
            pytest.fail('Password name accessed')

        def GetCurrentPattern(self, _pattern):
            pytest.fail('Password text pattern accessed')

    binding = client()
    assert binding.record(Password(), 0)['name'] == '[password]'
    for operation in (lambda: binding.value(Password(), 10), lambda: binding.text(Password()),
                      lambda: binding.set_value(Password(), 'secret')):
        with pytest.raises(ComputerUseError, match='Password'):
            operation()


def test_null_bstr_is_empty_but_invalid_types_raise():
    assert _bstr(None) == _bstr('') == ''
    assert _bstr('中文 😀') == '中文 😀'
    with pytest.raises(TypeError):
        _bstr(12)


def test_client_rejects_access_from_another_thread():
    binding = client()
    binding._owner = -1
    with pytest.raises(RuntimeError, match='owning thread'):
        binding.runtime_id(object())


@pytest.mark.parametrize('index,unsafe', [
    (0, True), (1, False), (2, False), (3, 91), (4, 88), (5, 50004), (6, (42, 9)),
    (7, True), (8, True), (9, True), (0, None), (7, None),
])
def test_realtime_refresh_never_reuses_the_previous_verdict(index, unsafe):
    binding = client()
    binding._focus_request = object()
    binding._focus_properties = list(range(10))
    binding._surface = binding._surface_owner = None
    owner = object()
    values = [False, True, True, 17, 62, 50032, (42, 62), False, False, False]
    lookups, queries = [], []
    def refresh(request):
        queries.append(request)
        return SimpleNamespace(GetCachedPropertyValue=values.__getitem__)
    def focus():
        lookups.append(1)
        return SimpleNamespace(BuildUpdatedCache=refresh)
    binding.focused = focus
    def check(session):
        return binding.control_surface(62, 17, (42, 62), (50032,), session)
    assert check(owner) and check(owner)
    assert len(lookups) == 1 and len(queries) == 2
    old, values[index] = values[index], unsafe
    assert not check(owner)
    assert len(lookups) == 1 and len(queries) == 3 and binding._surface is None
    values[index] = old
    assert check(owner) and check(object())
    assert len(lookups) == 3 and len(queries) == 5


def test_close_releases_interfaces_before_com_and_balances_dpi(monkeypatch):
    import src.computer_use.windows_uia_native as native
    binding = client()
    binding._previous_dpi = 123
    binding._uia = binding._condition = object()
    events = []

    def collect():
        assert binding._uia is None and binding._condition is None
        events.append('released')

    monkeypatch.setattr(native.gc, 'collect', collect)
    monkeypatch.setattr(native, '_set_dpi_context', lambda value: events.append(value))
    monkeypatch.setattr(comtypes, 'CoUninitialize', lambda: events.append('uninitialize'))
    binding.close()
    binding.close()
    assert events == ['released', 123, 'uninitialize']
