"""PyISPyB (REST) LIMS of the SOLEIL beamlines.

Example yaml configuration:

.. code-block:: yaml

    class: mxcubecore.HardwareObjects.SOLEIL.SOLEILISPyBLims.SOLEILISPyBLims
    configuration:
      beamline_name: PROXIMA2A  # default: the session's beamline_name
      proposal_code: mx
      pyispyb_rest_root: https://<host>/ispyb/api/v1/
      keycloak_url: https://<host>/realms/<realm>/protocol/openid-connect/token
      client_id: <service account>
      client_secret: <secret>
      proxy_address: http://<proxy>:<port>  # optional

The user's password is checked by SOLEILSession (LDAP); py-ispyb is reached
with a Keycloak service account. Login takes the proposal number, with or
without its code, and opens the session running now on this beamline, creating
one when there is none.

With the NO_ISPYB environment variable set, login gives an offline session and
nothing is read from or sent to py-ispyb (development without LIMS).
"""

import logging
import os
from datetime import datetime

from mxcubecore import HardwareRepository as HWR
from mxcubecore.HardwareObjects.abstract.ISPyBAbstractLims import ISPyBAbstractLIMS
from mxcubecore.HardwareObjects.ProposalTypeISPyBLims import ProposalTypeISPyBLims
from mxcubecore.HardwareObjects.SOLEIL.SOLEILPyISPyB import (
    SOLEILPyISPyBDataAdapter,
    SOLEILPyISPyBRestClient,
)
from mxcubecore.model.lims_session import Lims, LimsSessionManager, Session

log = logging.getLogger("HWR")


class SOLEILISPyBLims(ProposalTypeISPyBLims):
    """PyISPyB client; the password is checked by SOLEILSession."""

    def __init__(self, name):
        super().__init__(name)
        self.proposal_code = "mx"
        self.site = None

    @property
    def offline(self) -> bool:
        """True when running without LIMS (NO_ISPYB set)."""
        return bool(os.environ.get("NO_ISPYB"))

    def init(self):
        # Skip ISPyBAbstractLIMS.init(): it builds the SOAP adapter
        super(ISPyBAbstractLIMS, self).init()
        self.beamline_name = (
            self.get_property("beamline_name") or HWR.beamline.session.beamline_name
        )
        self.proposal_code = self.get_property("proposal_code", "mx")
        self.site = self.get_property("site")
        self.base_result_url = self.get_property("base_result_url")
        self.adapter = None if self.offline else self._create_data_adapter()

    def _create_data_adapter(self) -> SOLEILPyISPyBDataAdapter:
        rest_root = self.get_property("pyispyb_rest_root")
        if not rest_root:
            msg = "lims: pyispyb_rest_root is not configured"
            raise ValueError(msg)
        client = SOLEILPyISPyBRestClient(
            rest_root,
            keycloak_url=self.get_property("keycloak_url", ""),
            client_id=self.get_property("client_id"),
            client_secret=self.get_property("client_secret"),
            grant_type=self.get_property("grant_type", "client_credentials"),
        )
        proxy_address = self.get_property("proxy_address")
        if proxy_address:
            client.update_proxies({"http": proxy_address, "https": proxy_address})
        return SOLEILPyISPyBDataAdapter(client, self.beamline_name)

    def is_connected(self) -> bool:
        return not self.offline and self.session_manager.active_session is not None

    def get_lims_name(self) -> list[Lims]:
        return [Lims(name="ISPyB", description="PyISPyB")]

    def _todays_session(self, number: str) -> Session:
        """The session running now, created in ISPyB if there is none."""
        if self.offline:
            log.warning("NO_ISPYB set: offline session for %s", number)
            return Session(
                session_id="0",
                proposal_id="0",
                title=f"Offline session ({self.proposal_code}{number})",
            )
        sessions = self.adapter.get_sessions_by_code_and_number(
            self.proposal_code, number, self.beamline_name
        ).sessions
        for session in sessions:
            if session.is_scheduled_time:
                return session
        log.info("No session now for %s%s, creating one", self.proposal_code, number)
        proposal = self.adapter.find_proposal(self.proposal_code, number)
        session = self.adapter.create_session(proposal)
        session.title = proposal.title
        return session

    def login(self, login_id, password=None, is_local_host=False):  # noqa: ARG002
        """Open the session of the proposal running now.

        Args:
            login_id: Proposal number, with or without its code ("20231234" or
                "mx20231234"). The password is checked by SOLEILSession.
        """
        self.user_name = str(login_id)
        _, number = self._get_proposal_code_and_number_by_proposal_name(self.user_name)
        session = self._todays_session(number)
        start, end = session.start_datetime, session.end_datetime or datetime.now()
        session.start_date = start.strftime("%Y%m%d")
        session.start_time = start.strftime("%H:%M:%S")
        session.end_date = end.strftime("%Y%m%d")
        session.end_time = end.strftime("%H:%M:%S")
        # The proposal number, not its database id: SOLEILSession builds the
        # RAW_DATA path from it
        session.code = self.proposal_code
        session.number = number
        session.proposal_name = f"{self.proposal_code}{number}"
        session.beamline_name = self.beamline_name
        session.title = session.title or session.proposal_name
        session.is_rescheduled = False
        session.is_scheduled_time = True
        session.is_scheduled_beamline = True

        # Queue entries read the LIMS ids from the Session object (data
        # collection group, robot actions, energy scans)
        HWR.beamline.session.session_id = session.session_id
        HWR.beamline.session.proposal_id = session.proposal_id
        HWR.beamline.session.proposal_code = self.proposal_code
        HWR.beamline.session.proposal_number = number

        self.session_manager = LimsSessionManager(
            sessions=[session], active_session=session
        )
        return self.session_manager

    def set_active_session_by_id(self, session_id: str) -> Session:
        for session in self.session_manager.sessions:
            if session.session_id == session_id:
                self.session_manager.active_session = session
                return session
        msg = f"No session with ID {session_id} found"
        raise ValueError(msg)

    def get_samples(self, lims_name=None):  # noqa: ARG002
        if self.offline:
            return []
        session = self.session_manager.active_session
        self.samples = self.adapter.get_samples_by_code_and_number(
            session.code, session.number
        )
        log.debug("%s samples for %s", len(self.samples), session.proposal_name)
        return self.samples

    def store_data_collection(self, mx_collection, bl_config=None):
        if hasattr(bl_config, "_asdict"):
            # BeamlineConfig named tuple; the undulators are objects, not JSON
            bl_config = bl_config._asdict()
            bl_config.pop("undulators", None)
        return self.adapter.store_data_collection(mx_collection, bl_config)
