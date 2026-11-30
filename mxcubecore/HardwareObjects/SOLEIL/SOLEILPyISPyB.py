"""PyISPyB REST client and data adapter for the SOLEIL beamlines.

SOLEIL reaches py-ispyb with a Keycloak service account (client credentials);
the user's password is checked by SOLEILSession. The adapter maps the MXCuBE
collect dictionaries to the payloads the SOLEIL py-ispyb server accepts.
"""

from datetime import datetime

from mxcubecore.HardwareObjects.abstract.PyISPyBDataAdapter import PyISPyBDataAdapter
from mxcubecore.HardwareObjects.abstract.PyISPyBRestClient import (
    PyISPyBRestClient,
    PyISPyBUnsuccessfulResponse,
)

# Fields of the py-ispyb ImageCreate model (the collect adds local paths)
IMAGE_KEYS = (
    "imageId",
    "dataCollectionId",
    "imageNumber",
    "fileName",
    "fileLocation",
    "measuredIntensity",
    "jpegFileFullPath",
    "jpegThumbnailFileFullPath",
    "temperature",
    "cumulativeIntensity",
    "synchrotronCurrent",
    "comments",
    "machineMessage",
)

# Collect dictionary keys that are posted to the data collection as they are
DATA_COLLECTION_KEYS = (
    "wavelength",
    "detectorDistance",
    "resolutionAtCorner",
    "xBeam",
    "yBeam",
    "beamSizeAtSampleX",
    "beamSizeAtSampleY",
    "slitGapHorizontal",
    "slitGapVertical",
    "transmission",
    "flux",
    "flux_end",
    "synchrotronMode",
    "undulatorGap1",
    "undulatorGap2",
    "undulatorGap3",
    "xtalSnapshotFullPath1",
    "xtalSnapshotFullPath2",
    "xtalSnapshotFullPath3",
    "xtalSnapshotFullPath4",
    "imageSuffix",
    "comments",
    "beamShape",
    "totalAbsorbedDose",
    "actualSampleBarcode",
    "actualContainerBarcode",
    "actualSampleSlotInContainer",
    "actualContainerSlotInSC",
)

BEAMLINE_SETUP_KEYS = (
    "goniostatMinOscillationWidth",
    "goniostatMaxOscillationSpeed",
    "maxExpTimePerDataCollection",
    "focalSpotSizeAtSample",
    "minTransmission",
    "undulatorType1",
    "undulatorType2",
    "undulatorType3",
)


def _lims_id(value):
    """A LIMS foreign key, or None (MXCuBE uses -1 / 0 / None for "not in LIMS")."""
    return value if value and value > 0 else None


def _without_none(payload: dict) -> dict:
    return {key: value for key, value in payload.items() if value is not None}


class SOLEILPyISPyBRestClient(PyISPyBRestClient):
    """PyISPyB client authenticated with a Keycloak service account."""

    def __init__(
        self,
        rest_root: str,
        keycloak_url: str,
        client_id: str,
        client_secret: str,
        grant_type: str = "client_credentials",
        timeout: int = 30,
    ):
        # Property values can carry surrounding whitespace / newlines
        super().__init__(rest_root.strip(), timeout=timeout)
        self._keycloak_url = keycloak_url.strip()
        self._client_id = client_id
        self._client_secret = client_secret
        self._grant_type = grant_type
        # The SOLEIL servers use internal certificates. trust_env stays True,
        # so https_proxy / no_proxy are honoured as with curl.
        self._session.verify = False

    def authenticate(self, *_args, **_kwargs):
        """Get a new access token for the service account."""
        response = self._session.post(
            self._keycloak_url,
            data={
                "grant_type": self._grant_type,
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            },
            timeout=self._timeout,
        )
        self._store_tokens(self.decode_json_response(response))

    def _refresh_access_token(self):
        # A service account has no refresh token: ask for a new access token
        self.authenticate()

    def _store_tokens(self, response: dict):
        # Keycloak answers access_token / expires_in, py-ispyb token / expiresIn
        if isinstance(response, dict) and "access_token" in response:
            response = {
                "token": response["access_token"],
                "expiresIn": response.get("expires_in", 300),
            }
        super()._store_tokens(response)


class SOLEILPyISPyBDataAdapter(PyISPyBDataAdapter):
    """PyISPyB data adapter with the payloads of the SOLEIL py-ispyb server."""

    def get_samples_by_code_and_number(self, code: str, number: str) -> list[dict]:
        """Samples of the proposal on this beamline."""
        try:
            samples = self.client.get(
                "samples?proposal=%s%s&beamLineName=%s"
                % (code, number, self.beamline_name),
                timeout=10,
            )
        except PyISPyBUnsuccessfulResponse:
            self.logger.exception("Error in get_samples_by_code_and_number")
            return []
        # Samples without a diffraction plan are common at SOLEIL
        return [
            self._PyISPyBDataAdapter__to_sample(
                {
                    **sample,
                    "DiffractionPlan": sample.get("DiffractionPlan")
                    or {"diffractionPlanId": None},
                }
            )
            for sample in samples
        ]

    def _store_data_collection_group(self, group_data: dict) -> int:
        """Store a data collection group and return its id.

        Args:
            group_data: The queue entry group dictionary (experimentType) or the
                collect dictionary (experiment_type).
        """
        session_id = group_data.get("sessionId")
        payload = _without_none(
            {
                "sessionId": int(session_id) if session_id else None,
                "experimentType": group_data.get("experimentType")
                or group_data.get("experiment_type"),
                "blSampleId": _lims_id(group_data.get("blSampleId")),
                "actualSampleBarcode": group_data.get("actualSampleBarcode"),
                "actualContainerBarcode": group_data.get("actualContainerBarcode"),
                "actualContainerSlotInSC": group_data.get("actualContainerSlotInSC"),
                "actualSampleSlotInContainer": group_data.get(
                    "actualSampleSlotInContainer"
                ),
            }
        )
        response = self.client.post("datacollections/group", json=payload)
        return response["dataCollectionGroupId"]

    def _update_data_collection(self, mx_collection: dict) -> tuple[int, int]:
        dc_id, dc_group_id = 0, 0
        if mx_collection.get("collection_id"):
            # The endpoint creates or updates: dataCollectionId selects the update
            try:
                dc_id, _ = self._store_data_collection(mx_collection, None)
                dc_group_id = mx_collection["group_id"]
            except PyISPyBUnsuccessfulResponse:
                self.logger.exception("Error in _update_data_collection")
        else:
            self.logger.error(
                "Error in _update_data_collection: collection-id missing, "
                "the PyISPyB data-collection is not updated."
            )
        return dc_id, dc_group_id

    def _store_data_collection(self, mx_collection: dict, bl_config: dict | None):
        """Store (or update) a data collection from the MXCuBE collect dictionary.

        Returns:
            The data collection id and the detector id (0: not looked up).
        """
        if bl_config:
            bl_config["synchrotronMode"] = bl_config.get(
                "synchrotronMode", mx_collection.get("synchrotronMode", "")
            )
            self.store_beamline_setup(mx_collection["sessionId"], bl_config)

        if not mx_collection.get("group_id"):
            mx_collection["group_id"] = self._store_data_collection_group(mx_collection)

        osc = (mx_collection.get("oscillation_sequence") or [{}])[0]
        fileinfo = mx_collection.get("fileinfo") or {}
        resolution = mx_collection.get("resolution")
        if isinstance(resolution, dict):
            resolution = resolution.get("upper")
        # offset: angle between the starts of two images beyond the range
        offset = osc.get("offset") or 0
        axis_end = None
        if None not in (
            osc.get("start"),
            osc.get("range"),
            osc.get("number_of_images"),
        ):
            axis_end = osc["start"] + (osc["range"] + offset) * osc["number_of_images"]

        payload = {key: mx_collection.get(key) for key in DATA_COLLECTION_KEYS}
        # BeamShape is an enum, not JSON
        payload["beamShape"] = (
            getattr(payload["beamShape"], "value", None) or (payload["beamShape"])
        )
        session_id = mx_collection.get("sessionId")
        payload.update(
            {
                "dataCollectionId": mx_collection.get("collection_id"),
                "dataCollectionGroupId": mx_collection["group_id"],
                "sessionId": int(session_id) if session_id else None,
                "blSampleId": _lims_id(mx_collection.get("blSampleId")),
                # experimentType is on the group: the DC endpoint passes the parsed
                # enum straight to MySQL ("cannot be converted to a MySQL type")
                "centeringMethod": mx_collection.get("centringMethod"),
                "runStatus": mx_collection.get("status"),
                "resolution": resolution,
                "axisStart": osc.get("start"),
                "axisEnd": axis_end,
                "axisRange": osc.get("range"),
                "overlap": -offset,
                "numberOfImages": osc.get("number_of_images"),
                "startImageNumber": osc.get("start_image_number"),
                "numberOfPasses": osc.get("number_of_passes"),
                "exposureTime": osc.get("exposure_time"),
                "imageDirectory": fileinfo.get("directory"),
                "imagePrefix": fileinfo.get("prefix"),
                "fileTemplate": fileinfo.get("template"),
                "dataCollectionNumber": fileinfo.get("run_number"),
                "startTime": mx_collection.get("collection_start_time"),
                "endTime": mx_collection.get("collection_end_time"),
                "phiStart": osc.get("phiStart"),
                "kappaStart": osc.get("kappaStart"),
            }
        )
        response = self.client.post(
            "datacollections/datacollection", json=_without_none(payload)
        )
        return response["dataCollectionId"], 0

    def store_image(self, image_dict: dict) -> int:
        image_id = 0
        if image_dict.get("dataCollectionId"):
            payload = _without_none({key: image_dict.get(key) for key in IMAGE_KEYS})
            try:
                image_id = self.client.post("images/image", json=payload)["imageId"]
            except PyISPyBUnsuccessfulResponse:
                self.logger.exception("Could not store image in PyISPyB")
        else:
            self.logger.error("Error in store_image: data_collection_id missing")
        return image_id

    def store_robot_action(self, robot_action: dict) -> int:
        """Store a robot action (the queue sends sampleId) and return its id."""
        robot_action_id = 0
        if "sampleId" not in robot_action:
            self.logger.error("store_robot_action: sampleId missing, not stored")
            return robot_action_id
        session_id = robot_action.get("sessionId")
        payload = _without_none(
            {
                **robot_action,
                "sampleId": None,
                "startTime": None,
                "endTime": None,
                "blSampleId": _lims_id(robot_action["sampleId"]),
                "startTimestamp": robot_action.get("startTime"),
                "endTimestamp": robot_action.get("endTime"),
                "sessionId": int(session_id) if session_id else None,
            }
        )
        try:
            robot_action_id = self.client.post("events/robot-action", json=payload)[
                "robotActionId"
            ]
        except PyISPyBUnsuccessfulResponse:
            self.logger.exception("Exception in store_robot_action")
        return robot_action_id

    def associate_bl_sample_and_energy_scan(self, entry_dict: dict) -> int:
        if not (
            _lims_id(entry_dict.get("energyScanId"))
            and _lims_id(entry_dict.get("blSampleId"))
        ):
            # Scan not stored or sample not in LIMS
            return -1
        return super().associate_bl_sample_and_energy_scan(entry_dict)

    def store_beamline_setup(self, session_id: int, bl_config: dict) -> int | None:
        """Store the beamline setup (BeamlineConfig fields) of the session."""
        beamline_setup_id = None
        session = self.get_session(session_id)
        if session:
            payload = {
                "synchrotronName": bl_config.get("synchrotron_name") or "SOLEIL",
                "synchrotronMode": bl_config.get("synchrotronMode"),
                "focusingOptic": bl_config.get("focusing_optic"),
                "monochromatorType": bl_config.get("monochromator_type"),
                "beamDivergenceHorizontal": bl_config.get("beam_divergence_horizontal"),
                "beamDivergenceVertical": bl_config.get("beam_divergence_vertical"),
                "polarisation": bl_config.get("polarisation"),
                "minExposureTimePerImage": bl_config.get("minimum_exposure_time"),
                "setupDate": datetime.now().isoformat(),  # noqa: DTZ005
                **{key: bl_config.get(key) for key in BEAMLINE_SETUP_KEYS},
            }
            try:
                setup = self.client.post(
                    "beamline-setups/beamline-setup", json=_without_none(payload)
                )
            except PyISPyBUnsuccessfulResponse:
                self.logger.exception(
                    "Failed to store or update beamline setup in PyISPyB"
                )
            else:
                session["BeamLineSetup"] = setup
                self.update_session(session)
                beamline_setup_id = setup.get("beamLineSetupId")
        return beamline_setup_id

    def store_energy_scan(self, energyscan: dict) -> dict[str, int]:
        try:
            response = self.client.post("events/energyscan", json=energyscan)
        except PyISPyBUnsuccessfulResponse:
            self.logger.exception("Failed to store energy scan in PyISPyB")
            return {"energyScanId": -1}
        return {"energyScanId": response["energyScanId"]}

    def store_xfe_spectrum(self, xfe_spectrum: dict) -> dict[str, int]:
        try:
            response = self.client.post(
                "events/xfe-fluorescence-spectrum", json=xfe_spectrum
            )
        except PyISPyBUnsuccessfulResponse:
            self.logger.exception("Failed to store XFE spectrum in PyISPyB")
            return {"xfeFluorescenceSpectrumId": -1}
        return {"xfeFluorescenceSpectrumId": response["xfeFluorescenceSpectrumId"]}

    def update_bl_sample(self, bl_sample: dict) -> dict:
        # The collect sends an empty dictionary when the sample is not in LIMS
        if bl_sample.get("blSampleId") is None:
            return {}
        return super().update_bl_sample(bl_sample)
