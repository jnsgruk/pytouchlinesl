import json
from unittest.mock import AsyncMock

import pytest

from pytouchlinesl import Module, OperatingMode, TouchlineSL
from pytouchlinesl.client import RothAPI, RothAPIError
from pytouchlinesl.client.models import ModuleModel

from .fake_client import FakeRothAPI, data_dir


@pytest.fixture
def snapshot():
    return json.loads((data_dir / "module.json").read_text())


@pytest.fixture
def client(monkeypatch):
    client = FakeRothAPI()
    monkeypatch.setattr(client, "module", AsyncMock(wraps=client.module))
    return client


@pytest.fixture
async def module(client):
    return (await TouchlineSL(client=client).modules())[0]


@pytest.mark.parametrize(
    "value,name", [(0, "NORMAL"), (1, "HOLIDAY"), (2, "ECONOMY"), (3, "COMFORT"), (99, None)]
)
async def test_read_cached_mode(client, module, snapshot, value, name):
    snapshot["zones"]["controllerParameters"]["controllerMode"]["value"] = value
    client.module.return_value = ModuleModel.model_validate(snapshot)

    await module.zones(refresh=True)
    await module.schedules()
    assert await module.supports_operating_mode()
    assert await module.operating_mode() is (OperatingMode[name] if name else None)
    client.module.assert_awaited_once_with(module.id)

    snapshot["zones"]["controllerParameters"]["controllerMode"]["value"] = 2
    client.module.return_value = ModuleModel.model_validate(snapshot)
    assert await module.operating_mode(refresh=True) is OperatingMode.ECONOMY
    assert client.module.await_count == 2


@pytest.mark.parametrize("metadata", [None, {}, {"controllerMode": {}}, {"controllerMode": None}])
async def test_missing_mode_does_not_break_module(client, module, snapshot, metadata):
    snapshot["zones"].pop("controllerParameters")
    if metadata is not None:
        snapshot["zones"]["controllerParameters"] = metadata
    client.module.return_value = ModuleModel.model_validate(snapshot)
    assert not await module.supports_operating_mode()
    assert await module.operating_mode() is None
    assert await module.zones()
    assert await module.schedules()
    with pytest.raises(NotImplementedError):
        await module.set_operating_mode(OperatingMode.HOLIDAY)


async def test_other_controller_type_is_unsupported(client, module, snapshot):
    snapshot["zones"]["controllerParameters"]["controllerMode"]["type"] = 109
    client.module.return_value = ModuleModel.model_validate(snapshot)
    assert not await module.supports_operating_mode()
    assert await module.operating_mode() is None
    with pytest.raises(NotImplementedError):
        await module.set_operating_mode(OperatingMode.HOLIDAY)


@pytest.mark.parametrize("value", [0, True, "holiday", None])
async def test_invalid_mode_rejected_before_fetch(client, module, value):
    with pytest.raises(TypeError):
        await module.set_operating_mode(value)
    client.module.assert_not_awaited()


@pytest.mark.parametrize("value", list(range(4)))
async def test_write_invalidates_only_target_module(client, module, monkeypatch, snapshot, value):
    other = Module(
        client=client, module_data=(await client.modules())[0].model_copy(update={"udid": "other"})
    )
    controller = snapshot["zones"]["controllerParameters"]["controllerMode"]
    controller["menuId"] = 7012
    client.module.return_value = ModuleModel.model_validate(snapshot)
    write = AsyncMock()
    monkeypatch.setattr(client, "set_operating_mode", write, raising=False)
    assert await module.operating_mode() is OperatingMode.NORMAL
    assert await other.operating_mode() is OperatingMode.NORMAL
    await module.set_operating_mode(OperatingMode(value))
    write.assert_awaited_once_with(module.id, 7012, value)
    controller["value"] = value
    client.module.return_value = ModuleModel.model_validate(snapshot)
    assert await module.operating_mode() is OperatingMode(value)
    assert await other.operating_mode() is OperatingMode.NORMAL
    assert [call.args for call in client.module.await_args_list] == [
        (module.id,),
        (other.id,),
        (module.id,),
    ]


async def test_failed_write_leaves_cache(client, module, monkeypatch):
    write = AsyncMock(side_effect=RothAPIError(503))
    monkeypatch.setattr(client, "set_operating_mode", write, raising=False)
    assert await module.operating_mode() is OperatingMode.NORMAL
    with pytest.raises(RothAPIError):
        await module.set_operating_mode(OperatingMode.HOLIDAY)
    assert await module.operating_mode() is OperatingMode.NORMAL
    client.module.assert_awaited_once_with(module.id)


@pytest.fixture
def transport(monkeypatch):
    class Response:
        def __init__(self, body, status=200):
            self.status = status
            self.ok = status < 400
            self.json = AsyncMock(return_value=body)

    entry = {
        "menuType": "MI",
        "id": 7012,
        "type": 111,
        "access": True,
        "duringChange": None,
        "params": {"options": [{"value": n} for n in range(4)]},
    }
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.get.return_value = Response({"status": "success", "data": {"elements": [entry]}})
    session.post.side_effect = [
        Response({"user_id": 123, "token": "fake-token"}),
        Response({"status": "success"}),
    ]
    monkeypatch.setattr("pytouchlinesl.client.client.aiohttp.ClientSession", lambda: session)
    return session, entry, Response


@pytest.mark.parametrize("access", [True, False])
async def test_writable_modes(client, snapshot, monkeypatch, transport, access):
    session, entry, _ = transport
    snapshot["zones"]["controllerParameters"]["controllerMode"]["menuId"] = entry["id"]
    api = RothAPI("user", "password")
    monkeypatch.setattr(
        api, "module", AsyncMock(return_value=ModuleModel.model_validate(snapshot))
    )
    module = Module(client=api, module_data=(await client.modules())[0])
    entry["access"] = access
    entry["params"]["options"] = [{"value": 3}, {"value": 99}, {"value": 0}]
    assert await module.supports_operating_mode()
    expected = (OperatingMode.NORMAL, OperatingMode.COMFORT) if access else ()
    assert await module.writable_operating_modes() == expected
    session.get.assert_awaited_once()
    assert session.post.await_count == 1  # Authentication only, no write.


@pytest.mark.parametrize("value", list(range(4)))
async def test_write_http_contract(transport, value):
    session, _, _ = transport
    await RothAPI("user", "password").set_operating_mode("module", 7012, value)
    base = "https://roth-touchlinesl.com/api/v1"
    headers = {"authorization": "Bearer fake-token"}
    session.get.assert_awaited_once_with(
        f"{base}/users/123/modules/module/menu/MI", headers=headers
    )
    assert session.post.await_count == 2
    session.post.assert_awaited_with(
        f"{base}/users/123/modules/module/menu/MI/ido/7012", headers=headers, json={"value": value}
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("access", False),
        ("type", 109),
        ("id", 8),
        ("duringChange", "t"),
        ("params", {"options": [{"value": 0}]}),
    ],
)
async def test_unusable_menu_item_prevents_write(transport, field, value):
    session, entry, _ = transport
    entry[field] = value
    with pytest.raises(RothAPIError):
        await RothAPI("user", "password").set_operating_mode("module", 7012, 1)
    assert session.post.await_count == 1


@pytest.mark.parametrize(
    "status,body", [(403, {}), (200, {"status": "error"}), (200, {"message": "not accepted"})]
)
async def test_write_errors_propagate(transport, status, body):
    session, _, response = transport
    session.post.side_effect = [
        response({"user_id": 123, "token": "fake-token"}),
        response(body, status),
    ]
    with pytest.raises(RothAPIError) as exc:
        await RothAPI("user", "password").set_operating_mode("module", 7012, 1)
    assert exc.value.status == status


async def test_login_error_prevents_menu_access(transport):
    session, _, response = transport
    session.post.side_effect = [response({}, 401)]
    with pytest.raises(RothAPIError) as exc:
        await RothAPI("user", "password").set_operating_mode("module", 7012, 1)
    assert exc.value.status == 401
    session.get.assert_not_awaited()
