from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nexus_channel_wechat import audio_win
from nexus_channel_wechat.audio_win import AudioDeviceError, ensure_cable_capture_defaults

CAPTURE_NAME = "CABLE Output (VB-Audio Virtual"
CABLE = SimpleNamespace(id="cable", FriendlyName="CABLE Output (VB-Audio Virtual Cable)")
MIC = SimpleNamespace(id="mic", FriendlyName="Microphone (HyperX)")
ROLES = (audio_win.ERole.eConsole, audio_win.ERole.eMultimedia, audio_win.ERole.eCommunications)


@pytest.fixture
def capture_defaults(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[int, str], Mock, Mock]:
    defaults = {role.value: "mic" for role in ROLES}
    list_devices = Mock(return_value=[CABLE, MIC])
    enumerator = Mock()

    def get_default(flow: int, role: int) -> Mock:
        assert flow == audio_win.EDataFlow.eCapture.value
        return Mock(GetId=Mock(return_value=defaults[role]))

    def set_defaults(endpoint_id: str, roles: list[audio_win.ERole]) -> None:
        for role in roles:
            defaults[role.value] = endpoint_id

    enumerator.GetDefaultAudioEndpoint.side_effect = get_default
    setter = Mock(side_effect=set_defaults)
    monkeypatch.setattr(audio_win.AudioUtilities, "GetAllDevices", list_devices)
    monkeypatch.setattr(audio_win.AudioUtilities, "GetDeviceEnumerator", lambda: enumerator)
    monkeypatch.setattr(audio_win.AudioUtilities, "SetDefaultDevice", setter)
    return defaults, list_devices, setter


def test_aligns_only_outdated_recording_roles_and_is_idempotent(
    capture_defaults: tuple[dict[int, str], Mock, Mock],
) -> None:
    defaults, list_devices, setter = capture_defaults
    defaults[audio_win.ERole.eMultimedia.value] = "cable"

    list_devices.return_value.insert(0, SimpleNamespace(id="unnamed", FriendlyName=None))
    assert ensure_cable_capture_defaults(CAPTURE_NAME) == (CABLE.FriendlyName, True)
    assert set(defaults.values()) == {"cable"}
    assert ensure_cable_capture_defaults(CAPTURE_NAME) == (CABLE.FriendlyName, False)
    setter.assert_called_once_with(
        "cable", [audio_win.ERole.eConsole, audio_win.ERole.eCommunications]
    )
    list_devices.assert_called_with(
        audio_win.EDataFlow.eCapture.value, audio_win.DEVICE_STATE.ACTIVE.value
    )


@pytest.mark.parametrize(
    ("devices", "code"),
    [
        ([MIC], "cable_capture_missing"),
        (
            [CABLE, SimpleNamespace(id="other-cable", FriendlyName=CABLE.FriendlyName)],
            "cable_capture_ambiguous",
        ),
    ],
)
def test_requires_one_matching_active_capture_endpoint(
    capture_defaults: tuple[dict[int, str], Mock, Mock],
    devices: list[SimpleNamespace],
    code: str,
) -> None:
    _, list_devices, setter = capture_defaults
    list_devices.return_value = devices
    with pytest.raises(AudioDeviceError, match=code):
        ensure_cable_capture_defaults(CAPTURE_NAME)
    setter.assert_not_called()


@pytest.mark.parametrize("raise_after_first", [True, False])
def test_restores_changed_roles_after_a_partial_switch(
    capture_defaults: tuple[dict[int, str], Mock, Mock],
    raise_after_first: bool,
) -> None:
    defaults, _, setter = capture_defaults
    default_setter = setter.side_effect

    def fail_after_first(endpoint_id: str, roles: list[audio_win.ERole]) -> None:
        if endpoint_id == "cable":
            default_setter(endpoint_id, roles[:1])
            if raise_after_first:
                raise OSError("device switched off")
            return
        default_setter(endpoint_id, roles)

    setter.side_effect = fail_after_first
    with pytest.raises(AudioDeviceError, match="cable_capture_switch_failed"):
        ensure_cable_capture_defaults(CAPTURE_NAME)
    assert set(defaults.values()) == {"mic"}
    assert setter.call_count == 2
