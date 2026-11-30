"""SOLEIL PyISPyB client, data adapter and LIMS object (no network)."""

import json
from collections import namedtuple
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from mxcubecore import HardwareRepository as HWR
from mxcubecore.HardwareObjects.abstract.AbstractBeam import BeamShape
from mxcubecore.HardwareObjects.abstract.PyISPyBRestClient import (
    PyISPyBRestClient,
)
from mxcubecore.HardwareObjects.SOLEIL.SOLEILISPyBLims import SOLEILISPyBLims
from mxcubecore.HardwareObjects.SOLEIL.SOLEILPyISPyB import (
    SOLEILPyISPyBDataAdapter,
    SOLEILPyISPyBRestClient,
)
from mxcubecore.model.lims_session import LimsSessionManager, Proposal, Session

KEYCLOAK_URL = "https://keycloak/token"


def response(status_code=200, json_data=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = str(json_data)
    resp.url = "https://ispyb/api/v1/x"
    resp.json.return_value = json_data
    return resp


# Client


@pytest.fixture
def rest_client():
    client = SOLEILPyISPyBRestClient(
        " https://ispyb/api/v1/\n", KEYCLOAK_URL, "mxcube", "secret"
    )
    client._session = MagicMock()
    client._session.headers = {}
    return client


def test_client_gets_service_account_token(rest_client):
    rest_client._session.post.return_value = response(
        json_data={"access_token": "abc", "expires_in": 300}
    )

    rest_client.authenticate()

    rest_client._session.post.assert_called_once_with(
        KEYCLOAK_URL,
        data={
            "grant_type": "client_credentials",
            "client_id": "mxcube",
            "client_secret": "secret",
        },
        timeout=30,
    )
    assert rest_client._session.headers["Authorization"] == "Bearer abc"
    assert rest_client._rest_root == "https://ispyb/api/v1/"


def test_client_authenticates_on_first_request(rest_client):
    rest_client._session.post.return_value = response(
        json_data={"access_token": "abc", "expires_in": 300}
    )
    rest_client._session.get.return_value = response(json_data=[{"proposalId": 1}])

    assert rest_client.get("proposals") == [{"proposalId": 1}]
    rest_client._session.post.assert_called_once()


def test_client_reauthenticates_on_401(rest_client):
    rest_client._session.post.return_value = response(
        json_data={"access_token": "abc", "expires_in": 300}
    )
    rest_client._session.get.side_effect = [
        response(401, {"detail": "expired"}),
        response(json_data={"ok": True}),
    ]

    assert rest_client.get("sessions") == {"ok": True}
    # once before the request, once after the 401
    assert rest_client._session.post.call_count == 2


# Data adapter


@pytest.fixture
def client():
    return Mock(spec=PyISPyBRestClient)


@pytest.fixture
def adapter(client):
    adapter = SOLEILPyISPyBDataAdapter(client=client, beamline_name="PROXIMA2A")
    adapter.logger = Mock()
    return adapter


def _dc_post(endpoint, json):  # noqa: ARG001
    if endpoint == "datacollections/group":
        return {"dataCollectionGroupId": 77}
    return {"dataCollectionId": 10, "dataCollectionGroupId": 77}


def _collect_dict():
    return {
        "sessionId": 123,
        "experiment_type": "OSC",
        "status": "Running",
        "resolution": {"upper": 1.8},
        "wavelength": 0.98,
        "blSampleId": -1,
        "beamShape": BeamShape.ELLIPTICAL,
        "oscillation_sequence": [
            {
                "start": 10.0,
                "range": 0.1,
                "offset": 0,
                "number_of_images": 100,
                "start_image_number": 1,
                "number_of_passes": 1,
                "exposure_time": 0.02,
            }
        ],
        "fileinfo": {
            "directory": "/data/raw",
            "prefix": "ref-x",
            "template": "ref-x_1_%06d.h5",
            "run_number": 1,
        },
    }


def test_group_from_collect_dict(adapter, client):
    client.post.return_value = {"dataCollectionGroupId": 5}
    collect = {
        "sessionId": "47118",
        "experiment_type": "Characterization",
        "blSampleId": -1,
        "actualContainerSlotInSC": 5,
        "fileinfo": {"directory": "/data/raw"},
    }

    assert adapter._store_data_collection_group(collect) == 5
    client.post.assert_called_once_with(
        "datacollections/group",
        json={
            "sessionId": 47118,
            "experimentType": "Characterization",
            "actualContainerSlotInSC": 5,
        },
    )


def test_store_data_collection_payload(adapter, client):
    collect = _collect_dict()
    client.post.side_effect = _dc_post

    assert adapter.store_data_collection(collect) == (10, 0)

    assert collect["group_id"] == 77
    assert client.post.call_args.args == ("datacollections/datacollection",)
    payload = client.post.call_args.kwargs["json"]
    json.dumps(payload, allow_nan=False)
    assert payload["dataCollectionGroupId"] == 77
    assert payload["resolution"] == 1.8
    assert payload["axisStart"] == 10.0
    assert payload["axisEnd"] == pytest.approx(20.0)
    assert payload["overlap"] == 0
    assert payload["beamShape"] == BeamShape.ELLIPTICAL.value
    assert payload["imageDirectory"] == "/data/raw"
    assert payload["runStatus"] == "Running"
    assert "experimentType" not in payload
    assert "blSampleId" not in payload
    assert "dataCollectionId" not in payload


def test_store_data_collection_offset(adapter, client):
    collect = _collect_dict()
    collect["oscillation_sequence"][0].update(
        {"offset": 90.0, "range": 1.0, "number_of_images": 2}
    )
    client.post.side_effect = _dc_post

    adapter.store_data_collection(collect)

    payload = client.post.call_args.kwargs["json"]
    assert payload["axisEnd"] == pytest.approx(10.0 + 2 * 91.0)
    assert payload["overlap"] == -90.0


def test_update_data_collection_reuses_group_and_id(adapter, client):
    collect = {**_collect_dict(), "collection_id": 10, "group_id": 77}
    client.post.side_effect = _dc_post

    assert adapter._update_data_collection(collect) == (10, 77)
    client.post.assert_called_once()
    assert client.post.call_args.kwargs["json"]["dataCollectionId"] == 10


def test_update_data_collection_without_id(adapter, client):
    assert adapter._update_data_collection({"collection_id": None}) == (0, 0)
    client.post.assert_not_called()


def test_store_image_drops_local_keys(adapter, client):
    client.post.return_value = {"imageId": 9}
    image = {
        "dataCollectionId": 10,
        "imageNumber": 1,
        "fileName": "a_000001.h5",
        "jpegFileOrigPath": "/local/a.jpeg",
    }

    assert adapter.store_image(image) == 9
    client.post.assert_called_once_with(
        "images/image",
        json={"dataCollectionId": 10, "imageNumber": 1, "fileName": "a_000001.h5"},
    )


def test_store_robot_action(adapter, client):
    client.post.return_value = {"robotActionId": 4}
    robot_action = {
        "actionType": "LOAD",
        "sampleId": -1,
        "sessionId": "47118",
        "startTime": "2026-11-20 14:00:00",
        "endTime": "2026-11-20 14:01:00",
        "status": "SUCCESS",
    }

    assert adapter.store_robot_action(robot_action) == 4
    client.post.assert_called_once_with(
        "events/robot-action",
        json={
            "actionType": "LOAD",
            "sessionId": 47118,
            "status": "SUCCESS",
            "startTimestamp": "2026-11-20 14:00:00",
            "endTimestamp": "2026-11-20 14:01:00",
        },
    )


@pytest.mark.parametrize(
    "entry",
    [{"energyScanId": -1, "blSampleId": 1}, {"energyScanId": 125, "blSampleId": -1}],
)
def test_energy_scan_association_needs_lims_ids(adapter, client, entry):
    assert adapter.associate_bl_sample_and_energy_scan(entry) == -1
    client.patch.assert_not_called()


def test_samples_without_diffraction_plan(adapter, client):
    client.get.return_value = [
        {
            "blSampleId": 1,
            "code": "c",
            "name": "s1",
            "location": 2,
            "Container": {"sampleChangerLocation": "3", "code": "puck"},
            "Crystal": {
                "Protein": {"acronym": "lyso"},
                "crystalId": 7,
                "space_group": "P1",
                "cell_a": 1,
                "cell_alpha": 90,
                "cell_b": 1,
                "cell_beta": 90,
                "cell_c": 1,
                "cell_gamma": 90,
            },
            "DiffractionPlan": None,
        }
    ]

    samples = adapter.get_samples_by_code_and_number("mx", "20231234")

    client.get.assert_called_once_with(
        "samples?proposal=mx20231234&beamLineName=PROXIMA2A", timeout=10
    )
    assert samples[0]["sampleId"] == 1
    assert samples[0]["diffractionPlan"] is None


# LIMS object


@pytest.fixture
def lims(monkeypatch):
    monkeypatch.delenv("NO_ISPYB", raising=False)
    monkeypatch.setattr(
        HWR, "beamline", SimpleNamespace(session=SimpleNamespace()), raising=False
    )
    lims = SOLEILISPyBLims("lims")
    lims.beamline_name = "PROXIMA2A"
    lims.adapter = Mock(spec=SOLEILPyISPyBDataAdapter)
    return lims


def _session(**kwargs):
    now = datetime.now()
    return Session(
        session_id="501",
        proposal_id="9",
        proposal_name="MX20231234",
        code="MX",
        number="20231234",
        start_datetime=now - timedelta(hours=1),
        end_datetime=now + timedelta(hours=1),
        **kwargs,
    )


def test_login_uses_the_session_running_now(lims):
    lims.adapter.get_sessions_by_code_and_number.return_value = LimsSessionManager(
        sessions=[_session(is_scheduled_time=True)]
    )

    manager = lims.login("mx20231234", "pw")

    lims.adapter.get_sessions_by_code_and_number.assert_called_once_with(
        "mx", "20231234", "PROXIMA2A"
    )
    assert manager.active_session.session_id == "501"
    assert manager.active_session.proposal_name == "mx20231234"
    assert HWR.beamline.session.session_id == "501"
    assert HWR.beamline.session.proposal_number == "20231234"
    assert lims.is_connected()


def test_login_creates_a_session_when_none_runs(lims):
    lims.adapter.get_sessions_by_code_and_number.return_value = LimsSessionManager(
        sessions=[]
    )
    lims.adapter.find_proposal.return_value = Proposal(
        code="MX", number="20231234", proposal_id="9", title="Lysozyme"
    )
    lims.adapter.create_session.return_value = _session()

    manager = lims.login("20231234")

    lims.adapter.create_session.assert_called_once()
    assert manager.active_session.title == "Lysozyme"


def test_offline_login(lims, monkeypatch):
    monkeypatch.setenv("NO_ISPYB", "1")

    manager = lims.login("20231234")

    lims.adapter.get_sessions_by_code_and_number.assert_not_called()
    assert manager.active_session.proposal_name == "mx20231234"
    assert lims.get_samples() == []
    assert not lims.is_connected()


def test_store_data_collection_converts_beamline_config(lims):
    config = namedtuple("BeamlineConfig", ["synchrotron_name", "undulators"])
    lims.adapter.store_data_collection.return_value = (10, 0)

    assert lims.store_data_collection({}, config("SOLEIL", [object()])) == (10, 0)
    lims.adapter.store_data_collection.assert_called_once_with(
        {}, {"synchrotron_name": "SOLEIL"}
    )
